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


def test_p7_dev_task_report_screenshot_and_sync_endpoints(isolated_ui_ws, tmp_path, monkeypatch):
    from agent.task_delivery import archive_acceptance_screenshots, build_and_archive_task_report
    from agent.verification import compute_code_and_config_digest
    from runtime.storage import RuntimeStore

    ws = isolated_ui_ws
    (ws / "mod.py").write_text("X = 1\n", encoding="utf-8")
    copy_root = tmp_path / "copy"
    copy_root.mkdir()
    (copy_root / "mod.py").write_text("X = 2\n", encoding="utf-8")
    shot_dir = copy_root / ".axu-env"
    shot_dir.mkdir(parents=True)
    shot_file = shot_dir / "ok.png"
    shot_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x01" * 16)

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    monkeypatch.setattr(server_mod, "get_runtime_store", lambda: store)
    server_mod.app.state.runtime_store = store

    ws_str = str(ws.resolve())
    store.start_run(run_id="r1", thread_id="t1", task_name="报告测试", trigger="api", instruction="改 X", started_at=1.0, workspace=ws_str)
    task_id = store.record_plan_version(
        run_id="r1", thread_id="t1", workspace=ws_str, title="报告测试",
        plan_version=1, scope_version=1, actor="model", action="write_todos",
        todos=[{"id": "s1", "content": "改 mod.py", "status": "completed", "candidate_files": ["mod.py"],
                "acceptance_items": [{"id": "A1", "precondition": "X=1", "action": "读取", "expected": "X=2", "required": True}]}],
        authorized_scope_version=1,
        authorized_scope={"write_paths": ["mod.py"], "required_commands": [], "acceptance_targets": []},
    )
    import hashlib
    old_sha = hashlib.sha256(b"X = 1\n").hexdigest()
    new_sha = hashlib.sha256(b"X = 2\n").hexdigest()
    store.record_plan_authorization(
        authorization_id="auth-1", task_id=task_id, run_id="r1", thread_id="t1",
        workspace=ws_str, scope_version=1, plan_version=1, write_paths=["mod.py"],
        commands=[], acceptance_targets=[], budget={}, copy_root=str(copy_root.resolve()),
        source_baseline={"file_hashes": {"mod.py": old_sha}},
    )
    store.record_dev_file_change(
        task_id=task_id, run_id="r1", call_id="c1", tool_name="edit_file",
        path="mod.py", kind="modified", before_sha256=old_sha, after_sha256=new_sha,
        baseline_sha256=old_sha, classification="expected", step_ids=["s1"], acceptance_ids=["A1"], diff="-1\n+2",
    )
    digest, _ = compute_code_and_config_digest(copy_root)
    store.record_acceptance_check(
        task_id=task_id, run_id="r1", acceptance_id="A1", step_id="s1", required=True,
        code_digest=digest, cwd=".", argv=["pytest"], exit_code=0, status="passed", summary="ok",
    )
    shots = archive_acceptance_screenshots(
        store, task_id=task_id, run_id="r1", workspace=ws_str,
        acceptance_report={"phase": "verify", "web_result": {"checks": {"ok": {"passed": True}}, "screenshots": {"ok": str(shot_file)}}},
        acceptance_id="A1",
    )
    build_and_archive_task_report(store, task_id=task_id, workspace=ws_str)

    with TestClient(server_mod.app) as client:
        tasks_resp = client.get("/dev-tasks")
        assert tasks_resp.status_code == 200
        assert tasks_resp.json()["items"][0]["task_id"] == task_id

        rep_resp = client.get(f"/dev-tasks/{task_id}/report")
        assert rep_resp.status_code == 200
        assert rep_resp.json()["sync_state"] == "acceptance_passed"

        shot_resp = client.get(f"/dev-tasks/{task_id}/screenshots/{shots[0]['shot_id']}")
        assert shot_resp.status_code == 200
        assert shot_resp.content.startswith(b"\x89PNG")

        sync_resp = client.post(f"/dev-tasks/{task_id}/sync")
        assert sync_resp.status_code == 200
        assert sync_resp.json()["ok"] is True
        assert sync_resp.json()["sync_state"] == "delivered"
        assert (ws / "mod.py").read_text(encoding="utf-8") == "X = 2\n"
