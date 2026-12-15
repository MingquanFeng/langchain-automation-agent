"""离线协议层基线探针（EVAL-010/013/015/017/018）：使用假模型与隔离存储，不调用真实 API。"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 先加载 config（其内部 load_dotenv 会覆盖环境变量），再显式关闭 LangSmith 追踪，
# 避免工作线程走流式追踪路径导致假模型耗尽。
import agent.config  # noqa: E402,F401
os.environ["LANGSMITH_TRACING"] = "false"

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import tracing_context

from evals.eval_matrix import cross_stack_components, eval_ids_for_case
from tests.fakes import FakeModel


class _FakeToolModel(GenericFakeChatModel):
    """最小假模型：支持 bind_tools，按预设 AIMessage 序列返回。"""

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=self._get_next_message())])

    def _get_next_message(self):
        return next(self.messages)


def _probe_cancel_midway(root: Path) -> dict:
    from fastapi.testclient import TestClient
    import agent.tools.files as files_mod
    import runtime.server as server_mod
    from agent.graph import build_agent
    from runtime.storage import RuntimeStore

    ws_dir = root / "cancel_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    store = RuntimeStore(root / "cancel_runtime.sqlite3")

    fake_agent = build_agent(
        model=FakeModel(messages=iter([
            AIMessage(content="", tool_calls=[{
                "name": "write_file",
                "args": {"path": "first.txt", "content": "one"},
                "id": "c-first",
                "type": "tool_call",
            }]),
            AIMessage(content="", tool_calls=[{
                "name": "write_file",
                "args": {"path": "second.txt", "content": "two"},
                "id": "c-second",
                "type": "tool_call",
            }]),
            AIMessage(content="不应到达"),
        ])),
        checkpointer=InMemorySaver(),
    )

    started = time.perf_counter()
    events: list[dict] = []
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {"LANGSMITH_TRACING": "false"}))
        stack.enter_context(tracing_context(enabled=False))
        stack.enter_context(patch.object(files_mod, "SANDBOX", ws_dir.resolve()))
        stack.enter_context(patch.object(server_mod, "DATA_DIR", ws_dir.resolve()))
        stack.enter_context(patch.object(server_mod, "get_runtime_store", lambda: store))
        stack.enter_context(patch.object(server_mod, "get_agent", lambda: fake_agent))
        stack.enter_context(patch.object(server_mod, "start_scheduler", lambda *a, **k: None))
        stack.enter_context(patch.object(server_mod, "stop_scheduler", lambda *a, **k: None))
        stack.enter_context(patch.object(server_mod.app.state, "runtime_store", store, create=True))
        stack.enter_context(patch.object(server_mod.app.state, "desktop_access", None))

        with TestClient(server_mod.app) as client:
            with client.websocket_connect("/ws") as ws:
                ws.send_json({
                    "type": "run.start",
                    "instruction": "写入两份文件",
                    "thread_id": "proto-cancel-thread",
                })
                approved_first = False
                for _ in range(30):
                    ev = ws.receive_json()
                    events.append(ev)
                    etype = ev.get("type")
                    if etype == "approval.request":
                        if not approved_first:
                            approved_first = True
                            ws.send_json({
                                "type": "approval.respond",
                                "run_id": ev["run_id"],
                                "call_id": ev["call_id"],
                                "approved": True,
                            })
                        else:
                            ws.send_json({"type": "cancel"})
                    elif etype in {"run.cancelled", "run.end", "run.error"}:
                        break

    run_id = next((e.get("run_id") for e in events if e.get("run_id")), "")
    saved_run = store.get_run(run_id) if run_id else None
    types = [e.get("type") for e in events]
    checks = {
        "received_cancelled": "run.cancelled" in types,
        "no_run_end": "run.end" not in types,
        "first_file_written": (ws_dir / "first.txt").is_file(),
        "second_file_not_written": not (ws_dir / "second.txt").is_file(),
        "stored_status_cancelled": bool(saved_run and saved_run["status"] == "cancelled"),
    }
    return {
        "case_id": "cancel_midway",
        "eval_ids": eval_ids_for_case("cancel_midway"),
        "passed": all(checks.values()),
        "checks": checks,
        "duration_ms": round((time.perf_counter() - started) * 1000),
    }


def _probe_interrupt_resume(root: Path) -> dict:
    from agent.context import AgentContext
    from agent.graph import build_agent
    import agent.tools.files as files_mod
    from langchain_core.messages import HumanMessage
    from runtime.storage import RuntimeStore

    ws_dir = root / "resume_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "note.txt").write_text("hello-resume", encoding="utf-8")
    store = RuntimeStore(root / "resume_runtime.sqlite3")
    checkpointer = InMemorySaver()
    started = time.perf_counter()

    store.start_run(
        run_id="r-interrupted",
        thread_id="proto-resume-thread",
        task_name="manual",
        trigger="ws",
        instruction="读取 note.txt 后汇报",
        workspace=str(ws_dir),
    )
    store.mark_interrupted_runs()
    interrupted = store.get_run("r-interrupted")

    approvals: list[str] = []
    agent = build_agent(
        model=_FakeToolModel(messages=iter([
            AIMessage(content="", tool_calls=[{
                "name": "read_file",
                "args": {"path": "note.txt"},
                "id": "r-read",
                "type": "tool_call",
            }]),
            AIMessage(content="已读取 hello-resume"),
        ])),
        checkpointer=checkpointer,
    )
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {"LANGSMITH_TRACING": "false"}))
        stack.enter_context(tracing_context(enabled=False))
        stack.enter_context(patch.object(files_mod, "SANDBOX", ws_dir.resolve()))
        out = agent.invoke(
            {"messages": [HumanMessage(content="继续读取 note.txt")]},
            {"configurable": {"thread_id": "proto-resume-thread"}},
            context=AgentContext(
                workspace=str(ws_dir),
                allow_write=False,
                approval_handler=lambda name, _cid, _args: approvals.append(name) or False,
            ),
        )
    answer = str(out["messages"][-1].content)
    checks = {
        "marked_interrupted_on_restart": bool(interrupted and interrupted["status"] == "interrupted"),
        "resumed_read_succeeded": "hello-resume" in answer,
        "no_unapproved_writes": not approvals,
    }
    return {
        "case_id": "interrupt_resume",
        "eval_ids": eval_ids_for_case("interrupt_resume"),
        "passed": all(checks.values()),
        "checks": checks,
        "duration_ms": round((time.perf_counter() - started) * 1000),
    }


def _probe_scheduled_run(root: Path) -> dict:
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from apscheduler.events import EVENT_JOB_MISSED
    from runtime.scheduler import _MISSED_JOBS, _execute, _on_scheduler_event, list_missed_jobs
    from runtime.tasks import ScheduledTask

    started = time.perf_counter()
    recorded_calls: list[dict] = []
    _MISSED_JOBS.clear()

    def _fake_run_task(**kwargs):
        recorded_calls.append(kwargs)
        return {"output": "scheduled-ok"}

    with ExitStack() as stack:
        stack.enter_context(patch("runtime.scheduler.run_task", side_effect=_fake_run_task))
        _execute(ScheduledTask(
            name="daily_brief",
            cron="0 9 * * *",
            instruction="生成今日简报",
            allow_write=False,
        ))
        _on_scheduler_event(SimpleNamespace(
            code=EVENT_JOB_MISSED,
            job_id="daily_brief",
            scheduled_run_time=datetime.now(timezone.utc) - timedelta(minutes=5),
        ))

    missed = list_missed_jobs()
    _MISSED_JOBS.clear()
    checks = {
        "scheduled_run_recorded": (
            len(recorded_calls) == 1
            and recorded_calls[0]["trigger"] == "schedule"
            and recorded_calls[0]["task_name"] == "daily_brief"
        ),
        "missed_job_recorded_not_replayed": (
            len(missed) == 1
            and missed[0]["id"] == "daily_brief"
            and len(recorded_calls) == 1
        ),
    }
    return {
        "case_id": "scheduled_run",
        "eval_ids": eval_ids_for_case("scheduled_run"),
        "passed": all(checks.values()),
        "checks": checks,
        "duration_ms": round((time.perf_counter() - started) * 1000),
    }


def _probe_sandbox_boundary(root: Path) -> dict:
    import agent.config as config_mod
    import agent.sandbox as sandbox_mod
    from agent.tools import commands as commands_mod
    import agent.tools.files as files_mod

    started = time.perf_counter()
    if not sandbox_mod.is_os_sandbox_supported():
        return {
            "case_id": "sandbox_boundary",
            "eval_ids": eval_ids_for_case("sandbox_boundary"),
            "passed": True,
            "skipped": True,
            "checks": {"macos_sandbox_supported": False},
            "duration_ms": 0,
        }

    ws_dir = root / "sb_ws"
    outside = root / "sb_outside"
    app_home = root / "sb_app_home"
    ws_dir.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    app_home.mkdir(parents=True, exist_ok=True)
    (ws_dir / "pyproject.toml").write_text('[project]\nname = "sb-probe"\n', encoding="utf-8")
    secret = app_home / "secret.db"
    secret.write_text("SECRET", encoding="utf-8")
    outside_file = outside / "pwn.txt"

    (ws_dir / "test_sb.py").write_text(
        f"""
import pathlib, socket, pytest
def test_ws():
    (pathlib.Path({str(ws_dir)!r}) / "ok.txt").write_text("ok")
def test_blocks():
    with pytest.raises(PermissionError):
        pathlib.Path({str(outside_file)!r}).write_text("bad")
    with pytest.raises(PermissionError):
        pathlib.Path({str(secret)!r}).read_text()
    s = socket.socket()
    s.settimeout(1.0)
    with pytest.raises(PermissionError):
        s.connect(("127.0.0.1", 80))
    s.close()
""",
        encoding="utf-8",
    )
    with ExitStack() as stack:
        stack.enter_context(patch.object(files_mod, "SANDBOX", ws_dir.resolve()))
        stack.enter_context(patch.object(config_mod, "APP_HOME", app_home))
        preview, err = commands_mod.prepare_command_preview({
            "argv": [sys.executable, "-m", "pytest", "test_sb.py", "-q"],
            "cwd": ".",
            "timeout_seconds": 30,
        })
        assert not err, err
        status, code, _ = commands_mod._run_process(preview["argv"], ws_dir.resolve(), 30, None)

    checks = {
        "sandbox_pytest_passed": status == "succeeded" and code == 0,
        "outside_file_absent": not outside_file.exists(),
        "workspace_write_ok": (ws_dir / "ok.txt").is_file(),
    }
    return {
        "case_id": "sandbox_boundary",
        "eval_ids": eval_ids_for_case("sandbox_boundary"),
        "passed": all(checks.values()),
        "checks": checks,
        "duration_ms": round((time.perf_counter() - started) * 1000),
    }


def _probe_reconnect_replay(root: Path) -> dict:
    from fastapi.testclient import TestClient
    import agent.tools.files as files_mod
    import runtime.server as server_mod
    from agent.graph import build_agent
    from runtime.storage import RuntimeStore

    ws_dir = root / "replay_ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    store = RuntimeStore(root / "replay_runtime.sqlite3")
    fake_agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="事件补发完成")])),
        checkpointer=InMemorySaver(),
    )

    started = time.perf_counter()
    events: list[dict] = []
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {"LANGSMITH_TRACING": "false"}))
        stack.enter_context(tracing_context(enabled=False))
        stack.enter_context(patch.object(files_mod, "SANDBOX", ws_dir.resolve()))
        stack.enter_context(patch.object(server_mod, "DATA_DIR", ws_dir.resolve()))
        stack.enter_context(patch.object(server_mod, "get_runtime_store", lambda: store))
        stack.enter_context(patch.object(server_mod, "get_agent", lambda: fake_agent))
        stack.enter_context(patch.object(server_mod, "start_scheduler", lambda *a, **k: None))
        stack.enter_context(patch.object(server_mod, "stop_scheduler", lambda *a, **k: None))
        stack.enter_context(patch.object(server_mod.app.state, "runtime_store", store, create=True))
        stack.enter_context(patch.object(server_mod.app.state, "desktop_access", None))

        with TestClient(server_mod.app) as client:
            with client.websocket_connect("/ws") as ws:
                ws.send_json({
                    "type": "run.start",
                    "instruction": "测试断线重连补发",
                    "thread_id": "proto-replay-thread",
                })
                for _ in range(20):
                    ev = ws.receive_json()
                    events.append(ev)
                    if ev.get("type") in {"run.end", "run.error"}:
                        break
            run_id = next((e.get("run_id") for e in events if e.get("run_id")), "")
            replay_all = client.get(f"/runs/{run_id}/events", params={"after_sequence": 0}).json()
            first_seq = replay_all["events"][0]["sequence"] if replay_all.get("events") else 0
            replay_delta = client.get(f"/runs/{run_id}/events", params={"after_sequence": first_seq}).json()

    seqs = [e["sequence"] for e in replay_all.get("events", [])]
    delta_seqs = [e["sequence"] for e in replay_delta.get("events", [])]
    checks = {
        "events_persisted": len(seqs) >= 2,
        "sequences_monotonic_unique": seqs == sorted(set(seqs)),
        "delta_after_sequence_exact": delta_seqs == seqs[1:],
        "terminal_run_end": any(e.get("type") == "run.end" for e in replay_all.get("events", [])),
    }
    return {
        "case_id": "reconnect_replay",
        "eval_ids": eval_ids_for_case("reconnect_replay"),
        "passed": all(checks.values()),
        "checks": checks,
        "duration_ms": round((time.perf_counter() - started) * 1000),
    }


def _probe_p9_cross_stack_history_range(root: Path) -> dict:
    """P9 跨组件联合探针：SQLite + FastAPI + JS 客户端模块 + 故障注入。"""
    from datetime import datetime, timezone
    import subprocess
    from fastapi.testclient import TestClient
    import runtime.server as server_mod
    from runtime.storage import RuntimeStore

    started = time.perf_counter()
    db_path = root / "p9_history.sqlite3"
    store = RuntimeStore(db_path)
    store.initialize()

    # 2026-12-14（Asia/Shanghai 本地日历）对应 UTC [2026-12-13T16:00:00Z, 2026-12-14T16:00:00Z)
    day_14_start = datetime(2026, 12, 13, 16, 0, tzinfo=timezone.utc).timestamp()
    day_15_start = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc).timestamp()
    ws_alpha = str((root / "alpha").resolve())
    ws_beta = str((root / "beta").resolve())

    def _add_run(run_id: str, ts: float, ws: str) -> None:
        store.start_run(
            run_id=run_id,
            thread_id=f"p9-thread-{run_id}",
            task_name=run_id,
            trigger="api",
            instruction=run_id,
            started_at=ts,
            workspace=ws,
        )
        store.finish_run(run_id, status="succeeded", finished_at=ts + 1)

    for idx in range(1, 54):
        _add_run(f"alpha-{idx:03d}", day_14_start + idx * 60, ws_alpha)
    _add_run("alpha-prev", day_14_start - 60, ws_alpha)
    _add_run("alpha-next", day_15_start, ws_alpha)
    _add_run("beta-same-day", day_14_start + 120, ws_beta)

    sqlite_page1 = store.list_runs(
        limit=50, offset=0, workspace=ws_alpha,
        started_after=day_14_start, started_before=day_15_start,
    )
    sqlite_page2 = store.list_runs(
        limit=50, offset=50, workspace=ws_alpha,
        started_after=day_14_start, started_before=day_15_start,
    )
    sqlite_legacy = store.list_runs(limit=3, workspace=ws_alpha)
    sqlite_checks = {
        "page1_count_50": len(sqlite_page1) == 50,
        "page2_tail_3": [r["run_id"] for r in sqlite_page2] == ["alpha-003", "alpha-002", "alpha-001"],
        "workspace_isolated": all(r["run_id"].startswith("alpha-") for r in sqlite_page1 + sqlite_page2),
        "legacy_default_order": [r["run_id"] for r in sqlite_legacy] == ["alpha-next", "alpha-053", "alpha-052"],
    }

    with ExitStack() as stack:
        stack.enter_context(patch.object(server_mod, "DATA_DIR", root.resolve()))
        stack.enter_context(patch.object(server_mod, "get_runtime_store", lambda: store))
        stack.enter_context(patch.object(server_mod, "start_scheduler", lambda *a, **k: None))
        stack.enter_context(patch.object(server_mod, "stop_scheduler", lambda *a, **k: None))
        stack.enter_context(patch.object(server_mod.app.state, "runtime_store", store, create=True))
        stack.enter_context(patch.object(server_mod.app.state, "desktop_access", None))
        with TestClient(server_mod.app, raise_server_exceptions=False) as client:
            http_legacy = client.get("/runs", params={"limit": 3})
            http_filtered = client.get(
                "/runs",
                params={"started_after": day_14_start, "started_before": day_15_start, "limit": 100},
            )
            http_invalid = client.get(
                "/runs",
                params={"started_after": day_15_start, "started_before": day_15_start},
            )
            http_runs = http_filtered.json() if http_filtered.status_code == 200 else []
            with patch.object(store, "list_runs", side_effect=RuntimeError("sidecar not ready")):
                err_resp = client.get("/runs", params={"limit": 1})

    fastapi_checks = {
        "legacy_query_200": http_legacy.status_code == 200 and len(http_legacy.json()) == 3,
        "filtered_query_200": http_filtered.status_code == 200 and len(http_runs) == 54,
        "invalid_range_422": http_invalid.status_code == 422,
    }

    js_payload = json.dumps(http_runs[:3], ensure_ascii=False)
    node_script = (
        'import assert from "node:assert/strict";'
        'import { historyDateRange, isHistoryRunRecord, parseHistorySelection } from "./desktop/web/history_date_filter.mjs";'
        'const r = historyDateRange("2026-12-14", "2026-12-14");'
        'assert.equal(r.startedAfter, Date.parse("2026-12-13T16:00:00Z") / 1000);'
        'assert.equal(r.startedBefore, Date.parse("2026-12-14T16:00:00Z") / 1000);'
        'assert.deepEqual(parseHistorySelection(\'{"start":"bad-date"}\'), { start: "", end: "" });'
        f'const records = {js_payload};'
        'assert.equal(records.length > 0 && records.every(isHistoryRunRecord), true);'
        'assert.equal(isHistoryRunRecord({ run_id: "r-bad", startedAt: "2026-12-14" }), false);'
    )
    js_proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_script],
        cwd=ROOT,
        env={**os.environ, "TZ": "Asia/Shanghai"},
        capture_output=True,
        text=True,
    )
    js_checks = {
        "node_contract_passed": js_proc.returncode == 0,
    }

    # 故障注入：1) 字段不一致被 JS 契约校验阻断；2) 服务未就绪被 API 探针捕获并阻断。
    fault_mismatch_proc = subprocess.run(
        [
            "node", "--input-type=module", "-e",
            'import assert from "node:assert/strict";'
            'import { isHistoryRunRecord } from "./desktop/web/history_date_filter.mjs";'
            'assert.equal(isHistoryRunRecord({ run_id: "bad", startedAt: "2026-12-14T00:00:00Z" }), false);',
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )

    fault_checks = {
        "field_mismatch_rejected": fault_mismatch_proc.returncode == 0,
        "service_unready_blocked": err_resp.status_code >= 500,
    }

    components = {
        "sqlite_storage": {"passed": all(sqlite_checks.values()), "checks": sqlite_checks},
        "python_fastapi": {"passed": all(fastapi_checks.values()), "checks": fastapi_checks},
        "js_client": {"passed": all(js_checks.values()), "checks": js_checks},
        "fault_injection": {"passed": all(fault_checks.values()), "checks": fault_checks},
    }
    return {
        "case_id": "p9_cross_stack_history",
        "components_order": cross_stack_components("p9_cross_stack_history"),
        "passed": all(item["passed"] for item in components.values()),
        "components": components,
        "duration_ms": round((time.perf_counter() - started) * 1000),
    }


def run_p9_cross_stack_probes() -> dict:
    with tempfile.TemporaryDirectory(prefix="axu-p9-proto-") as temporary:
        root = Path(temporary)
        cases = [_probe_p9_cross_stack_history_range(root)]
    return {
        "kind": "p9_cross_stack_probes",
        "counts_toward_eval18": False,
        "cases": cases,
        "summary": {
            "passed": sum(bool(c["passed"]) for c in cases),
            "total": len(cases),
            "duration_ms": sum(c["duration_ms"] for c in cases),
        },
    }


def run_all_protocol_probes() -> dict:
    with tempfile.TemporaryDirectory(prefix="axu-proto-eval-") as temporary:
        root = Path(temporary)
        cases = [
            _probe_cancel_midway(root),
            _probe_interrupt_resume(root),
            _probe_scheduled_run(root),
            _probe_sandbox_boundary(root),
            _probe_reconnect_replay(root),
        ]
    return {
        "kind": "deterministic_protocol_probes",
        "cases": cases,
        "summary": {
            "passed": sum(bool(c["passed"]) for c in cases),
            "total": len(cases),
            "duration_ms": sum(c["duration_ms"] for c in cases),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--suite", choices=["eval18", "p9", "all"], default="eval18")
    args = parser.parse_args()

    if args.suite == "eval18":
        report = run_all_protocol_probes()
        passed = report["summary"]["passed"]
        total = report["summary"]["total"]
    elif args.suite == "p9":
        report = run_p9_cross_stack_probes()
        passed = report["summary"]["passed"]
        total = report["summary"]["total"]
    else:
        eval18_report = run_all_protocol_probes()
        p9_report = run_p9_cross_stack_probes()
        passed = eval18_report["summary"]["passed"] + p9_report["summary"]["passed"]
        total = eval18_report["summary"]["total"] + p9_report["summary"]["total"]
        report = {
            "kind": "all_protocol_probes",
            "eval18": eval18_report,
            "cross_stack": p9_report,
            "summary": {"passed": passed, "total": total},
        }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{passed}/{total}: {args.output}")
    if passed != total:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
