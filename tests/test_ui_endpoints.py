"""成果多格式预览与工作区文件导入接口测试。"""

from __future__ import annotations

import base64
import zipfile

import pytest
from fastapi.testclient import TestClient

from runtime import server as server_mod


@pytest.fixture
def isolated_ui_ws(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(server_mod, "DATA_DIR", ws)
    server_mod.app.state.desktop_access = None
    return ws


def test_artifact_preview_supports_markdown_csv_and_docx_and_blocks_sensitive(isolated_ui_ws):
    ws = isolated_ui_ws
    (ws / "report.md").write_text("# 标题\n正文", encoding="utf-8")
    (ws / "data.csv").write_text("name,score\nA,10\n", encoding="utf-8")
    (ws / ".env").write_text("LLM_API_KEY=secret", encoding="utf-8")
    docx_path = ws / "spec.docx"
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Hello Docx</w:t></w:r></w:p></w:body></w:document>",
        )

    with TestClient(server_mod.app) as client:
        md = client.get("/artifacts/preview", params={"path": "report.md"})
        assert md.status_code == 200
        assert md.json()["kind"] == "markdown"
        assert "标题" in md.json()["content"]

        csv_res = client.get("/artifacts/preview", params={"path": "data.csv"})
        assert csv_res.status_code == 200
        assert csv_res.json()["kind"] == "csv"
        assert "score" in csv_res.json()["content"]

        docx_res = client.get("/artifacts/preview", params={"path": "spec.docx"})
        assert docx_res.status_code == 200
        assert docx_res.json()["kind"] == "docx"
        assert "Hello Docx" in docx_res.json()["content"]

        assert client.get("/artifacts/preview", params={"path": ".env"}).status_code == 403
        assert client.get("/artifacts/preview", params={"path": "../etc/passwd"}).status_code == 400


def test_workspace_upload_validates_filename_and_conflicts(isolated_ui_ws):
    ws = isolated_ui_ws
    payload_b64 = base64.b64encode(b"col1,col2\n1,2\n").decode("ascii")

    with TestClient(server_mod.app) as client:
        ok = client.post(
            "/workspace/upload",
            json={"filename": "notes.csv", "content_base64": payload_b64, "overwrite": False},
        )
        assert ok.status_code == 200
        assert ok.json()["relative_path"] == "notes.csv"
        assert (ws / "notes.csv").read_text(encoding="utf-8") == "col1,col2\n1,2\n"

        conflict = client.post(
            "/workspace/upload",
            json={"filename": "notes.csv", "content_base64": payload_b64, "overwrite": False},
        )
        assert conflict.status_code == 409

        assert client.post(
            "/workspace/upload",
            json={"filename": ".env", "content_base64": payload_b64},
        ).status_code == 400
        assert client.post(
            "/workspace/upload",
            json={"filename": "../escape.txt", "content_base64": payload_b64},
        ).status_code == 400
