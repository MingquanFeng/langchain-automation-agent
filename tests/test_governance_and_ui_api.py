"""治理能力、硬预算、核验扩展与统一 API 错误码回归测试。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.store.memory import InMemoryStore
import pytest

from agent.context import AgentContext, RunBudgetExceededError
from agent.memory import (
    clear_memory_records,
    list_memory_records,
    relevant_memory_context,
    save_memory_record,
    set_memory_disabled,
)
from agent.middleware.custom import ContextInjectionMiddleware, TimingMiddleware
from runtime.report_verification import GeneralWriteVerifier
from runtime.storage import RuntimeStore


def test_memory_fts_search_disable_and_clear(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    store = InMemoryStore()
    r1 = save_memory_record(
        store, scope="project", memory_kind="fact",
        content="本项目使用 DeepSeek Flash 模型进行基线评测", source="settings",
    )
    r2 = save_memory_record(
        store, scope="project", memory_kind="preference",
        content="所有回复使用简体中文", source="settings",
    )

    found = list_memory_records(store, scope="project", query="DeepSeek")
    assert [item["id"] for item in found["items"]] == [r1["id"]]

    disabled = set_memory_disabled(
        store, scope="project", memory_id=r2["id"], disabled=True, expected_revision=r2["revision"],
    )
    assert disabled["disabled"] is True

    ctx_text = relevant_memory_context(store, "请汇报当前状态")
    assert "简体中文" not in ctx_text

    enabled_only = list_memory_records(store, scope="project", include_disabled=False)
    assert [item["id"] for item in enabled_only["items"]] == [r1["id"]]

    deleted = clear_memory_records(store, scope="project")
    assert deleted == 2
    assert list_memory_records(store, scope="project")["items"] == []


def test_hard_token_budget_stops_before_exceeding():
    ctx = AgentContext(task_name="budget", max_run_tokens=100)
    ctx.metrics.record_model({"input_tokens": 60, "output_tokens": 45, "total_tokens": 105}, 10)
    mw = TimingMiddleware()
    req = SimpleNamespace(runtime=SimpleNamespace(context=ctx))
    with pytest.raises(RunBudgetExceededError, match="Token 硬预算上限"):
        mw.wrap_model_call(req, lambda _r: None)


def test_context_debug_snapshot_populated_and_persisted(tmp_path):
    ctx = AgentContext(task_name="debug", workspace=str(tmp_path))
    mw = ContextInjectionMiddleware()
    req = SimpleNamespace(
        runtime=SimpleNamespace(context=ctx, store=None),
        system_message=None,
        messages=[HumanMessage(content="你好")],
        tools=[],
        override=lambda **kw: SimpleNamespace(**kw),
    )
    mw.wrap_model_call(req, lambda r: SimpleNamespace(result=[AIMessage(content="ok")]))
    assert ctx.context_debug["raw_messages_count"] == 1
    assert ctx.context_debug["compacted"] is False
    assert ctx.context_debug["budget_tokens"] > 0

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    store.start_run(
        run_id="run-dbg-1", thread_id="t-dbg", task_name="debug",
        trigger="api", instruction="你好", workspace=str(tmp_path),
    )
    assert store.finish_run("run-dbg-1", status="succeeded", output="ok", context_debug=ctx.context_debug)
    assert store.get_run_context_debug("run-dbg-1", workspace=str(tmp_path)) == ctx.context_debug


def test_general_verifier_validates_csv_json_and_svg(tmp_path):
    (tmp_path / "out.csv").write_text("name,score\na,1\n", encoding="utf-8")
    (tmp_path / "bad.csv").write_text("\n\n", encoding="utf-8")
    (tmp_path / "chart.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
    (tmp_path / "data.json").write_text('{"ok": true}', encoding="utf-8")

    verifier = GeneralWriteVerifier(str(tmp_path), "生成结果")
    assert verifier._verify_op("write_file", {"path": "out.csv"})[0] is True
    assert verifier._verify_op("write_file", {"path": "bad.csv"})[0] is False
    assert verifier._verify_op("generate_chart", {"path": "chart.svg"})[0] is True
    assert verifier._verify_op("write_file", {"path": "data.json"})[0] is True


def test_unified_error_codes_and_media_preview_and_interrupted_runs(tmp_path, monkeypatch):
    from runtime import server as server_mod

    monkeypatch.setattr(server_mod, "DATA_DIR", tmp_path)
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)

    (tmp_path / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    client = TestClient(server_mod.app)

    not_found = client.get("/runs/non-existent")
    assert not_found.status_code == 404
    body = not_found.json()
    assert body["error"]["code"] == "NOT_FOUND"
    assert body["detail"] == body["error"]["message"]

    preview = client.get("/artifacts/preview", params={"path": "pic.png"})
    assert preview.status_code == 200
    pdata = preview.json()
    assert pdata["kind"] == "image"
    assert pdata["mime_type"] == "image/png"
    assert pdata["data_url"].startswith("data:image/png;base64,")

    interrupted = client.get("/runs/interrupted")
    assert interrupted.status_code == 200
    assert interrupted.json() == {"items": []}
