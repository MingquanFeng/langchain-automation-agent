"""受控本地 OCR 工具（macOS 原生 Vision + PDFKit，非 macOS 回退 Tesseract）。

支持读取扫描图片（PNG/JPG/TIFF/HEIC/WEBP/BMP）与扫描型/加密 PDF：
- macOS：在 sandbox-exec 隔离下调用系统 /usr/bin/swift 执行 Vision/PDFKit 本地识别；
- Linux / Windows：检测系统 tesseract（图片）与 pdftoppm（扫描/加密 PDF），
  在 Linux 下自动复用 bwrap 沙箱，零新增 Python 第三方依赖。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from langchain_core.tools import tool

from ..context import TaskCancelledError, check_cancelled, get_current_context
from ..sandbox import (
    SANDBOX_EXEC_BIN,
    build_linux_bwrap_args,
    default_deny_read_paths,
    is_os_sandbox_supported,
    sandbox_backend,
    sandbox_temp_dir,
)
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


def ocr_backend() -> str:
    """返回当前平台可用的本地 OCR 后端：macos-vision / tesseract / none。"""
    if sys.platform == "darwin" and Path(_SWIFT_BIN).is_file():
        return "macos-vision"
    if shutil.which("tesseract"):
        return "tesseract"
    return "none"


def is_ocr_supported() -> bool:
    """当前平台是否支持本地 OCR（macOS Vision 或系统 Tesseract）。"""
    return ocr_backend() != "none"


def _minimal_ocr_env(temp_dir: Path) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.environ.get("HOME", ""),
        "TMPDIR": str(temp_dir),
    }
    if os.name == "nt":
        for key in ("SYSTEMROOT", "TEMP", "TMP"):
            val = os.environ.get(key)
            if val:
                env[key] = val
    return env


def _wrap_sandbox_argv(raw_argv: list[str], *, workspace: Path, temp_dir: Path) -> list[str]:
    if not is_os_sandbox_supported():
        return raw_argv
    backend = sandbox_backend()
    if backend == "macos-sandbox-exec":
        # Vision/CoreML 需要系统级 Metal/XPC 缓存目录，保留系统写缓存同时禁网并禁读敏感目录。
        deny_reads = "\n".join(
            f'    (subpath "{str(p).replace(chr(92), chr(92)*2).replace(chr(34), chr(92)+chr(34))}")'
            for p in default_deny_read_paths(workspace)
        )
        profile = "(version 1)\n(allow default)\n(deny network*)\n"
        if deny_reads:
            profile += f"(deny file-read*\n{deny_reads}\n)\n"
        return [SANDBOX_EXEC_BIN, "-p", profile, *raw_argv]
    if backend == "linux-bwrap":
        return build_linux_bwrap_args(
            raw_argv,
            workspace=workspace,
            temp_dir=temp_dir,
            allow_network=False,
        )
    return raw_argv


def _run_interruptible(argv: list[str], *, env: dict[str, str]) -> tuple[int, str, str, bool]:
    """在支持运行级取消与超时的受控子进程中执行 OCR 相关命令。"""
    ctx = get_current_context()
    check_cancelled(ctx)
    process = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name == "posix",
    )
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

    return (
        int(process.returncode if process.returncode is not None else -1),
        stdout_bytes.decode("utf-8", errors="replace"),
        stderr_bytes.decode("utf-8", errors="replace"),
        timed_out,
    )


def _format_ocr_pages(pages: list[dict[str, object]], *, total_pages: int, offset: int) -> str:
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


def _tesseract_lang_args(tesseract_bin: str, *, env: dict[str, str]) -> list[str]:
    try:
        rc, out, _err, timed_out = _run_interruptible([tesseract_bin, "--list-langs"], env=env)
    except OSError:
        return []
    if timed_out or rc != 0:
        return []
    langs = {line.strip() for line in out.splitlines() if line.strip() and not line.startswith("List of available")}
    if "chi_sim" in langs and "eng" in langs:
        return ["-l", "chi_sim+eng"]
    if "chi_sim" in langs:
        return ["-l", "chi_sim"]
    if "eng" in langs:
        return ["-l", "eng"]
    return []


def _run_tesseract_ocr(
    target: Path,
    *,
    offset: int,
    limit: int,
    password: str,
) -> str:
    tesseract_bin = shutil.which("tesseract")
    if not tesseract_bin:
        return "当前平台未检测到原生 OCR 或 tesseract；请安装 Tesseract OCR 后重试。"
    bounded_limit = max(1, min(limit, _MAX_PDF_PAGES_PER_CALL))
    workspace = files_mod.workspace_root()

    with sandbox_temp_dir("axu-ocr-") as temp_dir:
        env = _minimal_ocr_env(temp_dir)
        lang_args = _tesseract_lang_args(tesseract_bin, env=env)

        if target.suffix.lower() != ".pdf":
            raw_argv = [tesseract_bin, str(target), "stdout", *lang_args]
            try:
                rc, stdout_text, stderr_text, timed_out = _run_interruptible(
                    _wrap_sandbox_argv(raw_argv, workspace=workspace, temp_dir=temp_dir),
                    env=env,
                )
            except OSError as exc:
                return f"无法启动 OCR：{type(exc).__name__}: {exc}"
            if timed_out:
                return f"OCR 识别超时（超过 {_OCR_TIMEOUT_SECONDS} 秒），请减小 limit 分页重试。"
            if rc != 0:
                return (stderr_text or stdout_text or "").strip() or f"OCR 执行失败（退出码 {rc}）。"
            return _format_ocr_pages([{"page": 1, "text": stdout_text}], total_pages=1, offset=0)

        pdftoppm_bin = shutil.which("pdftoppm")
        if not pdftoppm_bin:
            return "非 macOS 平台识别扫描 PDF 需要安装 poppler-utils (pdftoppm) 与 tesseract。"

        prefix = temp_dir / "page"
        render_argv = [
            pdftoppm_bin,
            "-png",
            "-r", "150",
            "-f", str(offset + 1),
            "-l", str(offset + bounded_limit),
        ]
        if password:
            render_argv.extend(["-upw", password])
        render_argv.extend([str(target), str(prefix)])

        try:
            rc, stdout_text, stderr_text, timed_out = _run_interruptible(
                _wrap_sandbox_argv(render_argv, workspace=workspace, temp_dir=temp_dir),
                env=env,
            )
        except OSError as exc:
            return f"无法启动 PDF 渲染：{type(exc).__name__}: {exc}"
        if timed_out:
            return f"OCR 识别超时（超过 {_OCR_TIMEOUT_SECONDS} 秒），请减小 limit 分页重试。"
        if rc != 0:
            err = (stderr_text or stdout_text or "").strip()
            if "password" in err.lower() or "incorrect" in err.lower():
                return "PDF 已加密，请提供正确的 password 参数后再试。"
            return err or f"PDF 渲染失败（退出码 {rc}）。"

        rendered = sorted(temp_dir.glob("page-*.png"))
        if not rendered:
            return f"文档当前页码范围无内容（offset={offset}）。"

        pages: list[dict[str, object]] = []
        for idx, png_path in enumerate(rendered):
            raw_argv = [tesseract_bin, str(png_path), "stdout", *lang_args]
            try:
                rc, stdout_text, stderr_text, timed_out = _run_interruptible(
                    _wrap_sandbox_argv(raw_argv, workspace=workspace, temp_dir=temp_dir),
                    env=env,
                )
            except OSError as exc:
                return f"无法启动 OCR：{type(exc).__name__}: {exc}"
            if timed_out:
                return f"OCR 识别超时（超过 {_OCR_TIMEOUT_SECONDS} 秒），请减小 limit 分页重试。"
            if rc != 0:
                return (stderr_text or stdout_text or "").strip() or f"OCR 执行失败（退出码 {rc}）。"
            pages.append({"page": offset + idx + 1, "text": stdout_text})

        return _format_ocr_pages(pages, total_pages=offset + len(pages), offset=offset)


def run_local_ocr(
    target: Path,
    *,
    offset: int = 0,
    limit: int = 5,
    password: str = "",
) -> str:
    """在受控沙箱隔离下调用本地 OCR 识别图片或 PDF。"""
    if not is_ocr_supported():
        return "当前平台未检测到原生 OCR 或 tesseract；请安装 Tesseract OCR 后重试。"
    if offset < 0:
        return "offset 不能为负数。"
    if not (sys.platform == "darwin" and Path(_SWIFT_BIN).is_file()):
        return _run_tesseract_ocr(target, offset=offset, limit=limit, password=password)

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
        sandbox_argv = _wrap_sandbox_argv(
            raw_argv,
            workspace=files_mod.workspace_root(),
            temp_dir=temp_dir,
        )
        try:
            rc, stdout_text, stderr_text, timed_out = _run_interruptible(
                sandbox_argv,
                env=_minimal_ocr_env(temp_dir),
            )
        except OSError as exc:
            return f"无法启动 OCR：{type(exc).__name__}: {exc}"

    if timed_out:
        return f"OCR 识别超时（超过 {_OCR_TIMEOUT_SECONDS} 秒），请减小 limit 分页重试。"
    if rc != 0:
        err = (stderr_text or stdout_text or "").strip()
        return err or f"OCR 执行失败（退出码 {rc}）。"

    try:
        payload = json.loads(stdout_text.strip() or "{}")
    except json.JSONDecodeError:
        return "OCR 输出解析失败。"

    total_pages = int(payload.get("total_pages") or 0)
    pages = payload.get("pages") or []
    return _format_ocr_pages(pages, total_pages=total_pages, offset=offset)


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
