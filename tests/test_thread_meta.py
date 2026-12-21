"""Phase 8.3：会话自定义元数据（重命名、置顶）与 FTS5 搜索测试。"""

from __future__ import annotations

import base64
import time

from fastapi.testclient import TestClient

import runtime.server as server_mod
from runtime.storage import RuntimeStore


def test_thread_meta_crud_and_search(tmp_path):
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()

    # 记录两个会话的运行记录与索引（start_run 自动写入 thread_workspaces）
    now = time.time()
    store.start_run(
        run_id="r-1", thread_id="t-1", task_name="报告生成",
        trigger="api", instruction="请生成季度财务分析报告", started_at=now - 20, workspace=str(tmp_path),
    )
    store.finish_run("r-1", status="succeeded", output="已生成季度财务分析与现金流结论")
    store.start_run(
        run_id="r-2", thread_id="t-2", task_name="Bug排查",
        trigger="api", instruction="排查登录超时异常", started_at=now - 10, workspace=str(tmp_path),
    )
    store.finish_run("r-2", status="succeeded", output="原因是 Redis 连接池耗尽")
    store.upsert_thread_index([
        {
            "thread_id": "t-1", "checkpoint_id": "cp-1",
            "title": "财务报告", "preview": "已生成季度财务分析与现金流结论",
            "message_count": 2, "has_user_message": True,
        },
        {
            "thread_id": "t-2", "checkpoint_id": "cp-2",
            "title": "登录超时", "preview": "原因是 Redis 连接池耗尽",
            "message_count": 2, "has_user_message": True,
        },
    ])

    # 重命名与置顶
    updated = store.update_thread_meta("t-1", title="Q4 财务汇总", pinned=True)
    assert updated["title"] == "Q4 财务汇总"
    assert updated["pinned"] is True

    meta = store.get_thread_meta(["t-1", "t-2"])
    assert meta["t-1"]["title"] == "Q4 财务汇总"
    assert meta["t-1"]["pinned"] is True
    assert "t-2" not in meta

    # 搜索 instruction、最终回复与自定义标题
    by_instruction = store.search_threads("登录超时", workspace=str(tmp_path))
    assert [item["thread_id"] for item in by_instruction] == ["t-2"]

    by_output = store.search_threads("Redis", workspace=str(tmp_path))
    assert [item["thread_id"] for item in by_output] == ["t-2"]

    by_title = store.search_threads("Q4", workspace=str(tmp_path))
    assert [item["thread_id"] for item in by_title] == ["t-1"]
    assert by_title[0]["pinned"] is True

    # 删除会话后同步清理元数据
    store.delete_runs_for_thread("t-1")
    assert store.get_thread_meta(["t-1"]) == {}
    assert store.search_threads("Q4", workspace=str(tmp_path)) == []


def test_thread_meta_http_routes_and_upload_axu_uploads(tmp_path, monkeypatch):
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver

    import runtime.workspaces as ws_mod
    from agent.graph import build_agent
    from fakes import FakeModel

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    store.start_run(
        run_id="r-http", thread_id="t-http", task_name="HTTP测试",
        trigger="api", instruction="检查订单接口性能", workspace=str(tmp_path),
    )
    store.finish_run("r-http", status="succeeded", output="平均延迟降低到 42ms")

    import runtime.routes_history as rh_mod
    monkeypatch.setattr(rh_mod, "current_workspace", lambda *a, **k: tmp_path)
    agent = build_agent(model=FakeModel(messages=iter([AIMessage(content="ok")])), checkpointer=InMemorySaver())
    monkeypatch.setattr(server_mod, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)
    with TestClient(server_mod.app) as client:
        monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
        monkeypatch.setattr(server_mod.app.state, "desktop_access", None, raising=False)
        patch_resp = client.patch("/threads/t-http", json={"title": "订单性能复盘", "pinned": True})
        assert patch_resp.status_code == 200
        assert patch_resp.json()["title"] == "订单性能复盘"
        assert patch_resp.json()["pinned"] is True

        search_resp = client.get("/threads/search", params={"q": "42ms"})
        assert search_resp.status_code == 200
        ids = [item["thread_id"] for item in search_resp.json()["threads"]]
        assert "t-http" in ids

        # 验证 /workspace/upload 支持 .axu/uploads/ 图片上传
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 32
        up_resp = client.post("/workspace/upload", json={
            "filename": "shot.png",
            "content_base64": base64.b64encode(png_bytes).decode("ascii"),
            "overwrite": True,
            "subdirectory": ".axu/uploads",
        })
        assert up_resp.status_code == 200
        assert up_resp.json()["relative_path"] == ".axu/uploads/shot.png"
        assert (tmp_path / ".axu" / "uploads" / "shot.png").read_bytes() == png_bytes

        # 超过 5 MB 的图片在 .axu/uploads 下应被拒绝
        big_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * (5 * 1024 * 1024 + 1)
        big_resp = client.post("/workspace/upload", json={
            "filename": "big.png",
            "content_base64": base64.b64encode(big_bytes).decode("ascii"),
            "overwrite": True,
            "subdirectory": ".axu/uploads",
        })
        assert big_resp.status_code == 413
