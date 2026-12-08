"""验证会话列表的轻量化元数据缓存与有限检查点扫描范围。"""

from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite import SqliteSaver

import runtime.server as server_mod
from agent.graph import build_agent
from fakes import FakeModel
from runtime.storage import RuntimeStore


def test_sqlite_thread_index_caches_and_limits_scan(tmp_path, monkeypatch):
    store = RuntimeStore(tmp_path / "runs.sqlite3")
    monkeypatch.setattr(server_mod, "get_runtime_store", lambda: store)
    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
    monkeypatch.setattr(server_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server_mod, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda *a, **k: None)

    conn = sqlite3.connect(tmp_path / "memory.sqlite", check_same_thread=False)
    checkpointer = SqliteSaver(conn)
    checkpointer.setup()
    try:
        replies = [AIMessage(content=f"回复 {i}") for i in range(6)]
        agent = build_agent(
            model=FakeModel(messages=iter(replies)),
            checkpointer=checkpointer,
        )
        monkeypatch.setattr(server_mod, "get_agent", lambda: agent)

        for idx in range(5):
            tid = f"t-{idx}"
            agent.invoke(
                {"messages": [("user", f"问题 {idx}")]},
                {"configurable": {"thread_id": tid}},
            )
            store.start_run(
                run_id=f"r-{idx}",
                thread_id=tid,
                task_name=f"任务 {idx}",
                trigger="api",
                instruction=f"问题 {idx}",
                started_at=time.time() + idx,
                workspace=str(tmp_path / ("ws_a" if idx < 4 else "ws_b")),
            )

        get_tuple_calls: list[str] = []
        orig_get_tuple = checkpointer.get_tuple

        def counted_get_tuple(config):
            get_tuple_calls.append(config["configurable"]["thread_id"])
            return orig_get_tuple(config)

        monkeypatch.setattr(checkpointer, "get_tuple", counted_get_tuple)

        # 禁止走全库 list(None) 反序列化
        monkeypatch.setattr(
            checkpointer,
            "list",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应全库扫描 list(None)")),
        )

        with TestClient(server_mod.app) as client:
            # 1. 首次查询 limit=2：只应反序列化前 3 个候选（满足 2 条 + has_more 判定），不会反序列化其余会话
            res1 = client.get("/threads?limit=2&offset=0")
            assert res1.status_code == 200
            data1 = res1.json()
            assert len(data1["threads"]) == 2
            assert data1["has_more"] is True
            assert len(get_tuple_calls) == 3

            # 2. 二次查询同一页：完全命中 thread_index 缓存，0 次 get_tuple 反序列化
            get_tuple_calls.clear()
            res2 = client.get("/threads?limit=2&offset=0")
            assert res2.status_code == 200
            assert res2.json() == data1
            assert get_tuple_calls == []

            # 3. 某会话新增一轮消息产生新 checkpoint_id：仅该会话失效并刷新缓存
            newest_tid = data1["threads"][0]["thread_id"]
            agent.invoke(
                {"messages": [("user", "追加提问")]},
                {"configurable": {"thread_id": newest_tid}},
            )
            get_tuple_calls.clear()
            res3 = client.get("/threads?limit=2&offset=0")
            assert res3.status_code == 200
            assert get_tuple_calls == [newest_tid]
            assert res3.json()["threads"][0]["preview"] == "回复 5"

            # 4. 删除会话时同步清理 thread_index
            del_res = client.delete(f"/threads?thread_id={newest_tid}")
            assert del_res.status_code == 200
            assert store.get_thread_index([newest_tid]) == {}
    finally:
        conn.close()


def test_desktop_lifespan_warms_agent_without_blocking_health_on_error(tmp_path, monkeypatch):
    store = RuntimeStore(tmp_path / "runs.sqlite3")
    monkeypatch.setattr(server_mod, "get_runtime_store", lambda: store)
    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
    monkeypatch.setattr(server_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server_mod, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda *a, **k: None)

    called = False

    def failing_get_agent():
        nonlocal called
        called = True
        raise RuntimeError("missing api key")

    monkeypatch.setattr(server_mod, "get_agent", failing_get_agent)
    monkeypatch.setattr(
        server_mod.app.state,
        "desktop_access",
        server_mod.DesktopAccess("a" * 64, "b" * 64),
        raising=False,
    )
    with TestClient(server_mod.app) as client:
        res = client.get("/health")
        assert res.status_code == 200
        assert res.json()["readiness"] == "b" * 64
    assert called is True
