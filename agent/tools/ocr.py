"""受控本地 OCR 工具（基于 macOS 原生 Vision + PDFKit）。

支持读取扫描图片（PNG/JPG/TIFF/HEIC/WEBP/BMP）与扫描型/加密 PDF，
在 sandbox-exec 隔离下调用系统 /usr/bin/swift 执行本地文字识别，零第三方 Python 依赖。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

from langchain_core.tools import tool

from ..context import TaskCancelledError, check_cancelled, get_current_context
from ..sandbox import SANDBOX_EXEC_BIN, build_macos_sandbox_profile, default_deny_read_paths, is_os_sandbox_supported, sandbox_temp_dir
from . import files as files_mod
from .commands import _terminate_process_group

_SWIFT_BIN = "/usr/bin/swift"
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".tiff", ".tif", ".bmp", ".webp", ".heic"})
_MAX_OCR_FILE_BYTES = 20 * 1024 * 1024
_MAX_PDF_PAGES_PER_CALL = 10
_OCR_TIMEOUT_SECONDS = 45

_SWIFT_OCR_SCRIPT = r"""
import Foundation
import Vision
import PDFKit
import AppKit

func recognizeImage(_ cgImage: CGImage) -> String {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.usesLanguageCorrection = true
    request.recognitionLanguages = ["zh-Hans", "en-US"]
    let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
    do {
        try handler.perform([request])
    } catch {
        return "[OCR 识别失败: \(error.localizedDescription)]"
    }
    let lines = (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
    return lines.joined(separator: "\n")
}

let args = CommandLine.arguments
guard args.count >= 5 else {
    fputs("参数不足\n", stderr)
    exit(2)
}
let filePath = args[1]
let offset = max(0, Int(args[2]) ?? 0)
let limit = max(1, min(10, Int(args[3]) ?? 5))
let password = args[4]
let url = URL(fileURLWithPath: filePath)
let ext = url.pathExtension.lowercased()

if ext == "pdf" {
    guard let doc = PDFDocument(url: url) else {
        fputs("无法打开 PDF 文件。\n", stderr)
        exit(3)
    }
    if doc.isLocked {
        if password.isEmpty || !doc.unlock(withPassword: password) {
            fputs("PDF 已加密，请提供正确的 password 参数后再试。\n", stderr)
            exit(4)
        }
    }
    let total = doc.pageCount
    if offset >= total {
        let out: [String: Any] = ["total_pages": total, "pages": []]
        let data = try JSONSerialization.data(withJSONObject: out)
        print(String(data: data, encoding: .utf8) ?? "{}")
        exit(0)
    }
    let end = min(total, offset + limit)
    var pages: [[String: Any]] = []
    for idx in offset..<end {
        guard let page = doc.page(at: idx) else { continue }
        let bounds = page.bounds(for: .mediaBox)
        let scale: CGFloat = 2.0
        let w = max(1, Int(bounds.width * scale))
        let h = max(1, Int(bounds.height * scale))
        guard let ctx = CGContext(
            data: nil, width: w, height: h, bitsPerComponent: 8, bytesPerRow: 0,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else { continue }
        ctx.setFillColor(NSColor.white.cgColor)
        ctx.fill(CGRect(x: 0, y: 0, width: w, height: h))
        ctx.scaleBy(x: scale, y: scale)
        page.draw(with: .mediaBox, to: ctx)
        if let cg = ctx.makeImage() {
            pages.append(["page": idx + 1, "text": recognizeImage(cg)])
        }
    }
    let out: [String: Any] = ["total_pages": total, "pages": pages]
    let data = try JSONSerialization.data(withJSONObject: out)
    print(String(data: data, encoding: .utf8) ?? "{}")
} else {
    guard let image = NSImage(contentsOf: url),
          let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
        fputs("无法解码图片文件。\n", stderr)
        exit(5)
    }
    let out: [String: Any] = ["total_pages": 1, "pages": [["page": 1, "text": recognizeImage(cg)]]]
    let data = try JSONSerialization.data(withJSONObject: out)
    print(String(data: data, encoding: .utf8) ?? "{}")
}
"""


def is_ocr_supported() -> bool:
    """当前平台是否支持基于 macOS Vision 的本地 OCR。"""
    return sys.platform == "darwin" and Path(_SWIFT_BIN).is_file()


def run_local_ocr(
    target: Path,
    *,
    offset: int = 0,
    limit: int = 5,
    password: str = "",
) -> str:
    """在 sandbox-exec 隔离下调用系统 Swift Vision/PDFKit 识别图片或 PDF。"""
    if not is_ocr_supported():
        return "当前平台不支持原生 OCR（仅 macOS 可用）。"
    if offset < 0:
        return "offset 不能为负数。"
    bounded_limit = max(1, min(limit, _MAX_PDF_PAGES_PER_CALL))

    with sandbox_temp_dir("axu-ocr-") as temp_dir:
        script_path = temp_dir / "ocr.swift"
        script_path.write_text(_SWIFT_OCR_SCRIPT, encoding="utf-8")
        raw_argv = [
            _SWIFT_BIN,
            str(script_path),
            str(target),
            str(offset),
            str(bounded_limit),
            password,
        ]
        if is_os_sandbox_supported():
            # Vision/CoreML 需要系统级 Metal/XPC 缓存目录，保留系统写缓存同时禁网并禁读敏感目录。
            deny_reads = "\n".join(
                f'    (subpath "{str(p).replace(chr(92), chr(92)*2).replace(chr(34), chr(92)+chr(34))}")'
                for p in default_deny_read_paths(files_mod.workspace_root())
            )
            profile = f"(version 1)\n(allow default)\n(deny network*)\n"
            if deny_reads:
                profile += f"(deny file-read*\n{deny_reads}\n)\n"
            sandbox_argv = [SANDBOX_EXEC_BIN, "-p", profile, *raw_argv]
        else:
            sandbox_argv = raw_argv
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": os.environ.get("HOME", ""),
            "TMPDIR": str(temp_dir),
        }
        ctx = get_current_context()
        check_cancelled(ctx)
        try:
            process = subprocess.Popen(
                sandbox_argv,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=os.name == "posix",
            )
        except OSError as exc:
            return f"无法启动 OCR：{type(exc).__name__}: {exc}"

        unregister_abort = (
            ctx.register_abort(lambda: _terminate_process_group(process))
            if ctx is not None
            else (lambda: None)
        )
        deadline = time.monotonic() + _OCR_TIMEOUT_SECONDS
        timed_out = False
        try:
            while process.poll() is None:
                check_cancelled(ctx)
                if time.monotonic() >= deadline:
                    timed_out = True
                    _terminate_process_group(process)
                    break
                time.sleep(0.05)
            check_cancelled(ctx)
            stdout_bytes, stderr_bytes = process.communicate(timeout=2)
        except TaskCancelledError:
            _terminate_process_group(process)
            raise
        except subprocess.TimeoutExpired:
            _terminate_process_group(process)
            stdout_bytes, stderr_bytes = process.communicate(timeout=2)
        finally:
            unregister_abort()
            if process.poll() is None:
                _terminate_process_group(process)

    if timed_out:
        return f"OCR 识别超时（超过 {_OCR_TIMEOUT_SECONDS} 秒），请减小 limit 分页重试。"
    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    stderr_text = stderr_bytes.decode("utf-8", errors="replace")
    if process.returncode != 0:
        err = (stderr_text or stdout_text or "").strip()
        return err or f"OCR 执行失败（退出码 {process.returncode}）。"

    try:
        payload = json.loads(stdout_text.strip() or "{}")
    except json.JSONDecodeError:
        return "OCR 输出解析失败。"

    total_pages = int(payload.get("total_pages") or 0)
    pages = payload.get("pages") or []
    if not pages:
        return f"文档共 {total_pages} 页，当前页码范围无内容（offset={offset}）。"

    chunks: list[str] = []
    for item in pages:
        page_no = item.get("page", "?")
        text = str(item.get("text") or "").strip() or "（本页未识别到文字）"
        chunks.append(f"--- 第 {page_no} 页 ---\n{text}")
    body = "\n\n".join(chunks)
    if len(body.encode("utf-8")) > files_mod.MAX_READ_BYTES:
        body = body.encode("utf-8")[:files_mod.MAX_READ_BYTES].decode("utf-8", errors="ignore") + "\n[输出已截断]"
    header = f"OCR 识别完成（共 {total_pages} 页，本次第 {offset + 1}-{min(total_pages, offset + len(pages))} 页）："
    return f"{header}\n{body}"


@tool(parse_docstring=True)
def ocr_document(
    path: str,
    offset: int = 0,
    limit: int = 5,
    password: str = "",
) -> str:
    """对工作目录内的扫描图片（PNG/JPG/TIFF/HEIC/WEBP/BMP）或扫描型/加密 PDF 执行本地 OCR 文字识别。

    Args:
        path: 相对于当前工作目录的图片或 PDF 文件路径。
        offset: PDF 起始页码（从 0 开始），图片忽略此参数。
        limit: 单次最多识别的 PDF 页数（1-10，默认 5）。
        password: 加密 PDF 的打开密码，未加密时留空。
    """
    target, err = files_mod._resolve_safe(path)
    if target is None:
        return err
    if not target.is_file():
        return f"文件不存在：{path}"
    ext = target.suffix.lower()
    if ext != ".pdf" and ext not in _IMAGE_EXTS:
        return f"ocr_document 仅支持 PDF 或常见图片格式，不支持 {ext or '未知格式'}。"
    try:
        size = target.stat().st_size
    except OSError as exc:
        return f"无法读取文件信息：{exc}"
    if size > _MAX_OCR_FILE_BYTES:
        return f"文件过大（{size} 字节），OCR 上限为 {_MAX_OCR_FILE_BYTES} 字节。"
    return run_local_ocr(target, offset=offset, limit=limit, password=password)


OCR_TOOLS = [ocr_document]
