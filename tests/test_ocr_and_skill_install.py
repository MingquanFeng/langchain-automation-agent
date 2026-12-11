"""本地原生 OCR（Vision/PDFKit）与外部 Skill 受控安装测试。"""

from __future__ import annotations

from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import subprocess
import threading

import pytest
from fastapi.testclient import TestClient

import agent.skills as skills_mod
from agent.tools import files as files_mod
from agent.tools.ocr import is_ocr_supported, ocr_document
from agent.tools.risk import decide_tool_permission
from runtime import server as server_mod


@pytest.mark.skipif(not is_ocr_supported(), reason="需要 macOS Swift + Vision 环境")
def test_ocr_document_reads_image_and_encrypted_pdf_and_blocks_outside(tmp_path, monkeypatch):
    """ocr_document 可识别工作区内扫描图片与加密 PDF，并拒绝工作区外路径。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(files_mod, "SANDBOX", ws.resolve())

    assert decide_tool_permission("ocr_document", allow_write=False) == "allow"

    img_path = ws / "scan.png"
    pdf_path = ws / "locked.pdf"

    # 使用系统 Swift + AppKit + PDFKit 生成测试图片与加密 PDF（零第三方依赖）
    gen_swift = f"""
import AppKit
import PDFKit

let size = NSSize(width: 480, height: 120)
let image = NSImage(size: size)
image.lockFocus()
NSColor.white.setFill()
NSRect(origin: .zero, size: size).fill()
let attrs: [NSAttributedString.Key: Any] = [
    .font: NSFont.systemFont(ofSize: 36, weight: .bold),
    .foregroundColor: NSColor.black,
]
"AXU OCR 2026".draw(at: NSPoint(x: 30, y: 40), withAttributes: attrs)
image.unlockFocus()

if let tiff = image.tiffRepresentation,
   let rep = NSBitmapImageRep(data: tiff),
   let png = rep.representation(using: .png, properties: [:]) {{
    try png.write(to: URL(fileURLWithPath: {json.dumps(str(img_path))}))
}}

if let pdfPage = PDFPage(image: image) {{
    let doc = PDFDocument()
    doc.insert(pdfPage, at: 0)
    doc.write(to: URL(fileURLWithPath: {json.dumps(str(pdf_path))}), withOptions: [
        PDFDocumentWriteOption.userPasswordOption: "secret123",
        PDFDocumentWriteOption.ownerPasswordOption: "secret123",
    ])
}}
"""
    proc = subprocess.run(["/usr/bin/swift", "-e", gen_swift], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr

    img_res = ocr_document.invoke({"path": "scan.png"})
    assert "OCR 识别完成" in img_res
    assert "AXU" in img_res and "2026" in img_res

    locked_err = ocr_document.invoke({"path": "locked.pdf"})
    assert "已加密" in locked_err

    unlocked_res = ocr_document.invoke({"path": "locked.pdf", "password": "secret123"})
    assert "OCR 识别完成" in unlocked_res
    assert "AXU" in unlocked_res and "2026" in unlocked_res

    outside_err = ocr_document.invoke({"path": "../outside.png"})
    assert "超出允许范围" in outside_err


def test_ocr_tesseract_fallback_on_non_macos(tmp_path, monkeypatch):
    """非 macOS 平台检测 tesseract 与 pdftoppm 回退，缺失时给出清晰提示。"""
    from agent.tools import ocr as ocr_mod

    ws = tmp_path / "ws"
    ws.mkdir()
    img = ws / "scan.png"
    img.write_bytes(b"png-bytes")
    pdf = ws / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(files_mod, "SANDBOX", ws.resolve())
    monkeypatch.setattr(ocr_mod.sys, "platform", "linux")

    # 1. 无 tesseract 时明确提示安装
    monkeypatch.setattr(ocr_mod.shutil, "which", lambda _name: None)
    assert ocr_mod.ocr_backend() == "none"
    assert ocr_mod.is_ocr_supported() is False
    assert "Tesseract OCR" in ocr_document.invoke({"path": "scan.png"})

    # 2. 有 tesseract 但无 pdftoppm：图片成功，PDF 提示需 poppler-utils
    monkeypatch.setattr(
        ocr_mod.shutil,
        "which",
        lambda name: "/usr/bin/tesseract" if name == "tesseract" else None,
    )
    assert ocr_mod.ocr_backend() == "tesseract"
    assert ocr_mod.is_ocr_supported() is True

    calls: list[list[str]] = []

    def fake_run(argv, *, env):
        calls.append(list(argv))
        if "--list-langs" in argv:
            return 0, "List of available languages in \"/usr/share/tessdata/\" (2):\nchi_sim\neng\n", "", False
        if "pdftoppm" in argv[0]:
            if "-upw" not in argv:
                return 1, "", "Command Line Error: Incorrect password", False
            prefix = ocr_mod.Path(argv[-1])
            (prefix.parent / f"{prefix.name}-1.png").write_bytes(b"page1")
            return 0, "", "", False
        return 0, "识别结果 2026", "", False

    monkeypatch.setattr(ocr_mod, "_run_interruptible", fake_run)
    img_out = ocr_document.invoke({"path": "scan.png"})
    assert "OCR 识别完成" in img_out
    assert "识别结果 2026" in img_out
    assert any("-l" in c and "chi_sim+eng" in c for c in calls)
    assert "poppler-utils" in ocr_document.invoke({"path": "doc.pdf"})

    # 3. 同时有 tesseract 与 pdftoppm：加密 PDF 密码校验与分页识别
    monkeypatch.setattr(
        ocr_mod.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"tesseract", "pdftoppm"} else None,
    )
    assert "已加密" in ocr_document.invoke({"path": "doc.pdf"})
    pdf_out = ocr_document.invoke({"path": "doc.pdf", "password": "pw123"})
    assert "OCR 识别完成" in pdf_out
    assert "识别结果 2026" in pdf_out


def test_install_external_skill_validation_and_default_disabled(tmp_path, monkeypatch):
    """外部 Skill 安装仅允许受控 URL，安装后默认停用，显式启用后生效。"""
    app_home = tmp_path / "app_home"
    ws = tmp_path / "ws"
    app_home.mkdir()
    ws.mkdir()

    monkeypatch.setattr(skills_mod, "APP_HOME", app_home)
    monkeypatch.setattr(server_mod, "DATA_DIR", ws)
    server_mod.app.state.desktop_access = None

    sample_skill = (
        "---\n"
        "name: 外部代码审查\n"
        "description: 来自受控来源的审查清单\n"
        "triggers: 审查, review\n"
        "---\n"
        "# 审查清单\n"
        "1. 核对边界条件。\n"
    ).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/good/SKILL.md":
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.end_headers()
                self.wfile.write(sample_skill)
            elif self.path == "/huge/SKILL.md":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"x" * (skills_mod.MAX_SKILL_BYTES + 10))
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with TestClient(server_mod.app) as client:
            # 拒绝非 HTTPS 外网与内嵌凭据
            bad_scheme = client.post("/skills/install", json={
                "id": "ext_bad", "source": "workspace", "url": "http://example.com/SKILL.md",
            })
            assert bad_scheme.status_code == 400

            bad_auth = client.post("/skills/install", json={
                "id": "ext_auth", "source": "workspace", "url": "https://user:pass@example.com/SKILL.md",
            })
            assert bad_auth.status_code == 400

            # 拒绝超限体积
            too_big = client.post("/skills/install", json={
                "id": "ext_big", "source": "workspace", "url": f"http://127.0.0.1:{port}/huge/SKILL.md",
            })
            assert too_big.status_code == 400

            # 合法安装：默认停用
            ok = client.post("/skills/install", json={
                "id": "ext_review", "source": "workspace", "url": f"http://127.0.0.1:{port}/good/SKILL.md",
            })
            assert ok.status_code == 200
            body = ok.json()
            assert body["id"] == "ext_review"
            assert body["enabled"] is False
            assert (ws / ".axu" / "skills" / "ext_review" / "SKILL.md").is_file()

            # 停用时不注入上下文
            assert skills_mod.skill_context_for("帮我做代码审查", workspace=ws) == ""

            # 显式启用后生效
            assert client.put("/skills/workspace/ext_review", json={"enabled": True}).status_code == 200
            assert "核对边界条件" in skills_mod.skill_context_for("帮我做代码审查", workspace=ws)
    finally:
        server.shutdown()
        server.server_close()
