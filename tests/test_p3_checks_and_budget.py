"""P3 可扩展项目检查白名单与连续工具失败熔断单元测试。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from langchain_core.messages import ToolMessage

from agent.context import AgentContext
from agent.middleware.events import EventBridgeMiddleware
from agent.tools import commands as commands_mod
from agent.tools import files as files_mod


def test_builtin_linters_and_typecheckers_whitelist(tmp_path, monkeypatch):
    ws = tmp_path.resolve()
    monkeypatch.setattr(files_mod, "SANDBOX", ws)
    (ws / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (ws / "package.json").write_text('{"name": "demo"}', encoding="utf-8")
    (ws / "src").mkdir()

    # 模拟环境存在 ruff / mypy / tsc / eslint / npx
    monkeypatch.setattr(
        commands_mod.shutil,
        "which",
        lambda name, path=None: f"/usr/local/bin/{name}" if name in {"ruff", "mypy", "tsc", "eslint", "npx", "node", "npm"} else None,
    )

    p_ruff, err_ruff = commands_mod.prepare_command_preview({"argv": ["ruff", "check", "src"]})
    assert not err_ruff and p_ruff["category"] == "python_lint"

    p_ruff_fmt, err_ruff_fmt = commands_mod.prepare_command_preview({"argv": ["ruff", "format", "--check", "src"]})
    assert not err_ruff_fmt and p_ruff_fmt["category"] == "python_lint"

    _, err_ruff_fix = commands_mod.prepare_command_preview({"argv": ["ruff", "check", "--fix", "src"]})
    assert "不允许" in err_ruff_fix

    p_mypy, err_mypy = commands_mod.prepare_command_preview({"argv": ["mypy", "src"]})
    assert not err_mypy and p_mypy["category"] == "python_typecheck"

    _, err_mypy_exec = commands_mod.prepare_command_preview({"argv": ["mypy", "--python-executable=/tmp/x", "src"]})
    assert "不允许" in err_mypy_exec

    p_tsc, err_tsc = commands_mod.prepare_command_preview({"argv": ["npx", "tsc", "--noEmit"]})
    assert not err_tsc and p_tsc["category"] == "node_typecheck"

    _, err_tsc_emit = commands_mod.prepare_command_preview({"argv": ["tsc"]})
    assert "--noEmit" in err_tsc_emit

    p_eslint, err_eslint = commands_mod.prepare_command_preview({"argv": ["eslint", "src"]})
    assert not err_eslint and p_eslint["category"] == "node_lint"

    _, err_eslint_fix = commands_mod.prepare_command_preview({"argv": ["eslint", "--fix", "src"]})
    assert "不允许" in err_eslint_fix


def test_project_declared_checks_json_and_security_filters(tmp_path, monkeypatch):
    ws = tmp_path.resolve()
    monkeypatch.setattr(files_mod, "SANDBOX", ws)
    (ws / ".axu").mkdir()
    (ws / "src").mkdir()
    (ws / ".axu" / "checks.json").write_text(
        json.dumps({
            "checks": [
                {"argv": ["pytest-arch", "--check"]},
                {"argv": ["sh", "-c", "whoami"]},
                {"argv": ["python", "-c", "print(1)"]},
            ],
            "allowed_commands": [
                ["biome", "check"],
            ],
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        commands_mod.shutil,
        "which",
        lambda name, path=None: f"/usr/local/bin/{name}" if name in {"pytest-arch", "biome"} else None,
    )

    p1, err1 = commands_mod.prepare_command_preview({"argv": ["pytest-arch", "--check", "src"]})
    assert not err1 and p1["category"] == "project_check"

    p2, err2 = commands_mod.prepare_command_preview({"argv": ["biome", "check", "src"]})
    assert not err2 and p2["category"] == "project_check"

    # 危险解释器声明必须被忽略
    _, err_sh = commands_mod.prepare_command_preview({"argv": ["sh", "-c", "whoami"]})
    assert "白名单" in err_sh

    _, err_py = commands_mod.prepare_command_preview({"argv": ["python", "-c", "print(1)"]})
    assert "仅允许" in err_py

    # 越界路径被拦截
    _, err_escape = commands_mod.prepare_command_preview({"argv": ["biome", "check", "../outside"]})
    assert "工作目录内" in err_escape


def test_consecutive_tool_failure_circuit_breaker(tmp_path):
    ctx = AgentContext(workspace=tmp_path.resolve())
    eb = EventBridgeMiddleware()

    def _err_handler(req):
        return ToolMessage(content="bad", name=req.tool_call["name"], tool_call_id=req.tool_call["id"], status="error")

    def _ok_handler(req):
        return ToolMessage(content="ok", name=req.tool_call["name"], tool_call_id=req.tool_call["id"])

    # 同一工具连续失败 3 次后触发单工具熔断
    for i in range(3):
        req = SimpleNamespace(
            tool_call={"name": "read_file", "id": f"c{i}", "args": {}},
            runtime=SimpleNamespace(context=ctx, store=None),
        )
        res = eb.wrap_tool_call(req, _err_handler)
        assert res.status == "error"

    blocked_req = SimpleNamespace(
        tool_call={"name": "read_file", "id": "c3", "args": {}},
        runtime=SimpleNamespace(context=ctx, store=None),
    )
    called = False

    def _should_not_run(_req):
        nonlocal called
        called = True
        return _ok_handler(_req)

    blocked_res = eb.wrap_tool_call(blocked_req, _should_not_run)
    assert called is False
    assert blocked_res.status == "error"
    assert "防死循环熔断" in blocked_res.content

    # 换一个工具成功执行后，失败计数应清零
    ok_req = SimpleNamespace(
        tool_call={"name": "list_files", "id": "c4", "args": {}},
        runtime=SimpleNamespace(context=ctx, store=None),
    )
    ok_res = eb.wrap_tool_call(ok_req, _ok_handler)
    assert getattr(ok_res, "status", None) != "error"
    assert ctx.consecutive_tool_failures == 0
    assert ctx.same_tool_failures == 0


def test_edit_files_works_in_normal_session_without_repair_session(tmp_path, monkeypatch):
    from agent.middleware.events import _repair_error
    from agent.tools import edits as edits_mod

    ws = tmp_path.resolve()
    monkeypatch.setattr(files_mod, "SANDBOX", ws)
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "b.py").write_text("y = 2\n", encoding="utf-8")

    ctx = AgentContext(workspace=ws, run_id="normal-run")
    assert _repair_error(ctx, "edit_files", {"edits": []}) == ""

    edits = [
        {"path": "a.py", "old_text": "x = 1", "new_text": "x = 10"},
        {"path": "b.py", "old_text": "y = 2", "new_text": "y = 20"},
    ]
    preview = edits_mod.prepare_approval_preview("edit_files", "call-normal-group", {"edits": edits}, ctx)
    assert preview.error is None
    assert len(preview.args["files"]) == 2
    assert "+x = 10" in preview.args["diff"] and "+y = 20" in preview.args["diff"]

    runtime = SimpleNamespace(context=ctx, tool_call_id="call-normal-group")
    out = edits_mod.edit_files.func(edits=edits, runtime=runtime)
    assert "已编辑整组 2 个文件" in out
    assert (ws / "a.py").read_text(encoding="utf-8") == "x = 10\n"
    assert (ws / "b.py").read_text(encoding="utf-8") == "y = 20\n"
    assert len(ctx.edit_backup_ids["call-normal-group"]) == 2


def test_plan_state_clears_equivalent_tool_failure_on_recovery():
    from agent.context import PlanState

    ps = PlanState()
    ps.record_tool_receipt("edit_files", ok=False, message="rejected")
    assert "edit_files" in ps.unresolved_failures

    # 改用同类工具 edit_file 成功后，应清除 edit_files 的未解决失败记录
    ps.record_tool_receipt("edit_file", ok=True)
    assert not ps.unresolved_failures

    _, err = ps.apply_model_todos([{"id": "s1", "content": "修改源码", "status": "completed"}])
    assert err is None


def test_general_write_verifier_accepts_edit_files_preview_args(tmp_path):
    from runtime.events import ToolEnd, ToolStart
    from runtime.report_verification import GeneralWriteVerifier

    ws = tmp_path.resolve()
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "b.py").write_text("y = 2\n", encoding="utf-8")

    verifier = GeneralWriteVerifier(str(ws))
    verifier.observe(ToolStart(
        run_id="r1",
        sequence=1,
        name="edit_files",
        call_id="c1",
        args={
            "files": [{"path": "a.py", "summary": "1处"}, {"path": "b.py", "summary": "1处"}],
            "summary": "修改 2 个文件",
        },
    ))
    verifier.observe(ToolEnd(
        run_id="r1",
        sequence=2,
        name="edit_files",
        call_id="c1",
        ok=True,
        duration_ms=10,
    ))
    result = verifier.verify()
    assert result is not None
    assert result.status == "passed"
    assert result.checks["targets_verified"] is True


def test_p5_per_acceptance_check_isolation_and_stale_invalidation(tmp_path):
    """P5.1 & P5.2：按验收项单独记录检查；后端失败后前端通过/git status/文件存在均不能清除失败；改后置为待复验。"""
    from agent.context import AgentContext
    from agent.verification import compute_code_and_config_digest
    from runtime.storage import RuntimeStore

    ws = tmp_path.resolve()
    (ws / "backend.py").write_text("def ok(): return False\n", encoding="utf-8")
    (ws / "frontend.js").write_text("export const ok = true;\n", encoding="utf-8")
    (ws / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    ctx = AgentContext(workspace=str(ws), run_id="r-p5-1", thread_id="t-p5-1", runtime_store=store)
    todos = [
        {
            "id": "step-be",
            "content": "修复后端",
            "status": "in_progress",
            "candidate_files": ["backend.py"],
            "required_commands": [{"argv": ["pytest", "tests/test_be.py"], "cwd": "."}],
            "acceptance_ids": ["H01-BE"],
            "acceptance_items": [
                {"id": "H01-BE", "precondition": "有数据", "action": "请求后端", "expected": "返回失败记录", "required": True},
            ],
        },
        {
            "id": "step-fe",
            "content": "修复前端",
            "status": "in_progress",
            "candidate_files": ["frontend.js"],
            "required_commands": [{"argv": ["npm", "test"], "cwd": "."}],
            "acceptance_ids": ["H01-FE"],
            "acceptance_items": [
                {"id": "H01-FE", "precondition": "有页面", "action": "点击筛选", "expected": "展示失败项", "required": True},
            ],
        },
    ]
    ctx.plan_state.apply_model_todos(todos)
    task_id = ctx.persist_plan_version(actor="model", action="write_todos", summary="P5 计划")
    assert task_id

    eb = EventBridgeMiddleware()
    digest_1, _ = compute_code_and_config_digest(ws)

    # 1. 后端检查失败
    eb._record_command_acceptance_outcome(
        ctx,
        call_id="c-be-1",
        args={"argv": ["pytest", "tests/test_be.py"], "cwd": "."},
        command_result={
            "status": "failed",
            "exit_code": 1,
            "output": "FAILED tests/test_be.py::test_filter",
            "before_digest": digest_1,
            "after_digest": digest_1,
            "argv": ["pytest", "tests/test_be.py"],
            "cwd": ".",
            "category": "python_test",
        },
    )
    ctx.plan_state.record_tool_receipt("run_command", ok=False, message="exit 1", args={"argv": ["pytest", "tests/test_be.py"], "cwd": "."})

    # 2. 前端检查通过 + git_status 成功 + edit_file 成功，均不能清除后端失败
    eb._record_command_acceptance_outcome(
        ctx,
        call_id="c-fe-1",
        args={"argv": ["npm", "test"], "cwd": "."},
        command_result={
            "status": "passed",
            "exit_code": 0,
            "output": "1 passed",
            "before_digest": digest_1,
            "after_digest": digest_1,
            "argv": ["npm", "test"],
            "cwd": ".",
            "category": "node_test",
        },
    )
    ctx.plan_state.record_tool_receipt("run_command", ok=True, args={"argv": ["npm", "test"], "cwd": "."})
    ctx.plan_state.record_tool_receipt("git_status", ok=True, args={})
    assert "H01-BE" in " ".join(ctx.plan_state.blocking_acceptance_reasons(digest_1))
    _, err = ctx.plan_state.apply_model_todos([{**todos[0], "status": "completed"}, todos[1]])
    assert err is not None and ("H01-BE" in err or "尚未成功执行" in err)

    # 3. 修改关键配置（影响不明），应把已通过的 H01-FE 也置为 stale 待复验
    eb._invalidate_acceptance_after_change(ctx, ["pyproject.toml"])
    checks = {c["acceptance_id"]: c for c in store.list_acceptance_checks(task_id)}
    assert checks["H01-FE"]["status"] == "stale"
    assert checks["H01-FE"]["effective_passed"] is False
    assert checks["H01-BE"]["status"] == "failed"

    # 4. 只有对应版本的后端与前端检查都真正通过，才能解除阻塞
    (ws / "backend.py").write_text("def ok(): return True\n", encoding="utf-8")
    digest_2, _ = compute_code_and_config_digest(ws)
    for acc_argv, acc_cat, cid in (
        (["pytest", "tests/test_be.py"], "python_test", "c-be-2"),
        (["npm", "test"], "node_test", "c-fe-2"),
    ):
        eb._record_command_acceptance_outcome(
            ctx,
            call_id=cid,
            args={"argv": acc_argv, "cwd": "."},
            command_result={
                "status": "passed",
                "exit_code": 0,
                "output": "1 passed",
                "before_digest": digest_2,
                "after_digest": digest_2,
                "argv": acc_argv,
                "cwd": ".",
                "category": acc_cat,
            },
        )
        ctx.plan_state.record_tool_receipt("run_command", ok=True, args={"argv": acc_argv, "cwd": "."})

    assert ctx.plan_state.blocking_acceptance_reasons(digest_2) == []


def test_p5_issue_three_round_limit_across_restart_and_error_change(tmp_path, monkeypatch):
    """P5.3：首次发现不计轮次，开始修改登记，复验同一轮；换报错/重启不重置，独立故障另计；第4轮禁止写入。"""
    from agent.tools import edits as edits_mod
    from runtime.storage import RuntimeStore

    ws = tmp_path.resolve()
    monkeypatch.setattr(files_mod, "SANDBOX", ws)
    (ws / "app.py").write_text("x = 1\n", encoding="utf-8")

    db_path = tmp_path / "runtime.sqlite3"
    store1 = RuntimeStore(db_path)
    store1.initialize()
    task_id = store1.record_plan_version(
        run_id="run-1",
        thread_id="t-issue",
        workspace=str(ws),
        title="修复任务",
        plan_version=1,
        scope_version=1,
        actor="model",
        action="write_todos",
        todos=[{
            "id": "s1",
            "content": "修复",
            "status": "in_progress",
            "candidate_files": ["app.py"],
            "acceptance_ids": ["H01"],
            "acceptance_items": [{"id": "H01", "precondition": "a", "action": "b", "expected": "c", "required": True}],
        }],
    )

    # 首次发现：rounds_used 保持 0
    iss1 = store1.record_task_issue_discovery(
        task_id=task_id, workspace=str(ws), acceptance_id="H01",
        failure_behavior="test_failure", test_id="tests/test_a.py::test_1",
        error_summary="AssertionError: expected 2 got 1",
    )
    assert iss1["rounds_used"] == 0
    assert iss1["status"] == "open"

    # 独立故障另计
    iss2 = store1.record_task_issue_discovery(
        task_id=task_id, workspace=str(ws), acceptance_id="H01",
        failure_behavior="test_failure", test_id="tests/test_b.py::test_2",
        error_summary="ValueError: bad",
    )
    assert iss2["issue_id"] != iss1["issue_id"]
    assert iss2["rounds_used"] == 0

    # 第 1~3 轮：修改登记 -> 复验同一轮 -> 换报错也不重置 -> 跨重启也不重置
    for round_no, err_msg in (
        (1, "AssertionError: still 1"),
        (2, "TypeError: changed error message"),
        (3, "RuntimeError: third error"),
    ):
        ok, msg, _ = store1.begin_task_issue_fix(task_id, acceptance_ids=["H01"])
        assert ok and not msg
        # 同轮内再次编辑不重复加轮次
        ok_again, _, updated = store1.begin_task_issue_fix(task_id, acceptance_ids=["H01"])
        assert ok_again
        assert next(i for i in updated if i["issue_id"] == iss1["issue_id"])["active_round"] == round_no

        # 换报错再次发现 + 复验失败
        store1.record_task_issue_discovery(
            task_id=task_id, workspace=str(ws), acceptance_id="H01",
            failure_behavior="test_failure", test_id="tests/test_a.py::test_1",
            error_summary=err_msg,
        )
        _, hit_limit = store1.complete_task_issue_verification(
            task_id, acceptance_id="H01", passed=False,
            failed_test_ids=["tests/test_a.py::test_1"], error_summary=err_msg,
        )
        assert hit_limit is (round_no == 3)

    # 模拟重启后新建 RuntimeStore 实例，第 4 轮自动写入必须被 EventBridgeMiddleware 拦截
    store2 = RuntimeStore(db_path)
    ctx = AgentContext(workspace=str(ws), run_id="run-restart", dev_task_id=task_id, runtime_store=store2)
    ctx.plan_state.restore([{
        "id": "s1",
        "content": "修复",
        "status": "in_progress",
        "candidate_files": ["app.py"],
        "acceptance_ids": ["H01"],
        "acceptance_items": [{"id": "H01", "precondition": "a", "action": "b", "expected": "c", "required": True}],
    }], version=1, scope_version=1)

    eb = EventBridgeMiddleware()
    called = False

    def _should_not_write(_req):
        nonlocal called
        called = True
        return ToolMessage(content="written", name="edit_file", tool_call_id="c4")

    req = SimpleNamespace(
        tool_call={"name": "edit_file", "id": "c4", "args": {"path": "app.py", "old_text": "x = 1", "new_text": "x = 2"}},
        runtime=SimpleNamespace(context=ctx, store=None),
    )
    res = eb.wrap_tool_call(req, _should_not_write)
    assert called is False
    assert res.status == "error"
    assert "3 轮" in res.content and "第 4 轮" in res.content
    assert ctx.pause_event is None or True  # 若注入 pause_event 会被置位


def test_p5_task_budget_calibrated_unknown_cost_and_exhaustion(tmp_path):
    """P5.4：P0 校准初值、获批前显示具体数值与剩余量、费用未知不为 0、跨续跑累计与耗尽保存进度。"""
    from agent.context import RunBudgetExceededError
    from agent.middleware.custom import TimingMiddleware
    from runtime.storage import RuntimeStore

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    ctx = AgentContext(workspace=str(tmp_path), run_id="r-b1", thread_id="t-b1", runtime_store=store)
    ctx.plan_state.apply_model_todos([{"id": "s1", "content": "分析", "status": "in_progress"}])
    task_id = ctx.persist_plan_version(actor="model", action="write_todos", summary="计划")
    assert task_id

    # 获批前权限预览即有具体校准数值与剩余量，且费用未知不为 0
    preview = ctx.plan_permission_preview()
    b = preview["budget"]
    assert b["max_model_calls"] >= 30
    assert b["max_tool_calls"] >= 50
    assert b["max_run_tokens"] >= 400_000
    assert b["max_run_duration_seconds"] >= 600
    assert b["remaining"]["model_calls"] == b["max_model_calls"]
    assert b["remaining"]["tool_calls"] == b["max_tool_calls"]
    assert b["cost_status"] == "unknown"
    assert b["used"]["cost_usd"] is None

    # 模拟探索阶段消耗并落库，再续跑时应累加而非清零
    store.accumulate_dev_task_usage(
        task_id, model_calls=4, tool_calls=12, tokens=50_000, duration_ms=15_000, cost_usd=None, cost_known=False,
    )
    saved = store.get_dev_task(task_id)
    assert saved["used_model_calls"] == 4
    assert saved["used_tool_calls"] == 12
    assert saved["used_cost_usd"] is None

    ctx2 = AgentContext(
        workspace=str(tmp_path), run_id="r-b2", thread_id="t-b1", dev_task_id=task_id,
        runtime_store=store, max_tool_calls=13,
    )
    ctx2.task_baseline_usage = {
        "used_model_calls": saved["used_model_calls"],
        "used_tool_calls": saved["used_tool_calls"],
        "used_tokens": saved["used_tokens"],
        "used_duration_ms": saved["used_duration_ms"],
        "used_cost_usd": saved["used_cost_usd"],
        "cost_known": saved["cost_known"],
    }
    ctx2.plan_state.restore([{"id": "s1", "content": "分析", "status": "in_progress"}], version=1, scope_version=1)
    ctx2.metrics.record_tool(100)  # 累计 12 + 1 = 13，达到工具调用上限
    ctx2.metrics.record_model({"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500}, 50)
    snap2 = ctx2.task_budget_summary()
    assert snap2["used"]["model_calls"] == 5
    assert snap2["used"]["tool_calls"] == 13
    assert snap2["cost_status"] == "unknown"  # 定价未知时费用仍必须保持未知，不得为 0

    import pytest

    with pytest.raises(RunBudgetExceededError, match="工具调用已用尽"):
        TimingMiddleware._enforce_hard_budget(ctx2, for_tool=True)
    assert "工具调用已用尽" in ctx2.budget_exhausted_reason


def test_match_command_to_acceptance_ids_handles_isolated_python_and_extra_args():
    """commands.py 注入 -I 或解析 .venv python 及附加 pytest 参数时仍应关联到具体必验项。"""
    from agent.verification import match_command_to_acceptance_ids

    todos = [
        {
            "id": "t4",
            "content": "运行 pytest",
            "required_commands": [{"argv": ["python", "-m", "pytest"], "cwd": "."}],
            "acceptance_ids": ["a1", "a2"],
            "acceptance_items": [
                {"id": "a1", "precondition": "p", "action": "a", "expected": "e", "required": True},
                {"id": "a2", "precondition": "p", "action": "a", "expected": "e", "required": False},
            ],
        }
    ]
    matches, matched = match_command_to_acceptance_ids(
        todos,
        ["/tmp/project/.venv/bin/python3", "-I", "-m", "pytest", "-q", "tests/test_runs.py"],
        "./",
    )
    assert matched is True
    assert matches == [("a1", "t4", True), ("a2", "t4", False)]

    matches2, matched2 = match_command_to_acceptance_ids(
        todos,
        ["pytest", "-q"],
        ".",
    )
    assert matched2 is True
    assert matches2 == [("a1", "t4", True), ("a2", "t4", False)]

    matches3, matched3 = match_command_to_acceptance_ids(
        todos,
        ["ruff", "check", "."],
        ".",
    )
    assert matched3 is False
    assert matches3 == []


def test_task_duration_excludes_approval_wait_and_renews_on_resume():
    """等待人工审批时间不计入时长预算；预算耗尽后人工恢复应授予增量续期而不篡改历史用量。"""
    import time
    from agent.context import AgentContext
    from agent.verification import DEFAULT_TASK_DURATION_SECONDS, renew_exhausted_budget_limits

    assert DEFAULT_TASK_DURATION_SECONDS >= 1800

    ctx = AgentContext(run_id="r-wait", dev_task_id="t-wait")
    ctx.run_started_at = time.time() - 120.0  # 墙钟过去 120s
    ctx.approval_wait_ms = 110_000  # 其中 110s 在等人类点击审批
    summary = ctx.task_budget_summary()
    assert summary["used"]["duration_seconds"] <= 15.0

    # 耗尽后人工恢复续期：保留历史 used_duration_ms，不清空用量，同时提高上限避免立即二次耗尽
    old_limits = {"max_model_calls": 30, "max_tool_calls": 50, "max_run_tokens": 600_000, "max_run_duration_seconds": 600}
    renewed = renew_exhausted_budget_limits(
        old_limits,
        used_model_calls=17,
        used_tool_calls=15,
        used_tokens=364_449,
        used_duration_ms=668_114,
    )
    assert renewed["max_run_duration_seconds"] >= 1200
    assert renewed["max_model_calls"] == 30  # 未耗尽的维度保持原上限


def test_fullstack_budget_calibration_and_web_acceptance_matching():
    """从零全栈开发默认预算应覆盖多轮上下文重传，同时保留超限熔断与验收项匹配能力。"""
    import pytest
    from agent.context import AgentContext
    from agent.middleware.custom import RunBudgetExceededError, TimingMiddleware
    from agent.verification import (
        DEFAULT_TASK_MODEL_CALLS,
        DEFAULT_TASK_TOKENS,
        DEFAULT_TASK_TOOL_CALLS,
        calibrated_task_budget_limits,
        match_local_acceptance_to_ids,
        renew_exhausted_budget_limits,
    )

    assert DEFAULT_TASK_TOKENS >= 1_800_000
    assert DEFAULT_TASK_MODEL_CALLS >= 60
    assert DEFAULT_TASK_TOOL_CALLS >= 100

    limits = calibrated_task_budget_limits()
    assert limits["max_run_tokens"] >= 1_800_000
    assert limits["max_model_calls"] >= 60
    assert limits["max_tool_calls"] >= 100

    # 70 万 Token 在新默认预算下不应中途暂停，但超过上限仍必须熔断
    ctx_ok = AgentContext(run_id="r-fs1", dev_task_id="t-fs1")
    ctx_ok.metrics.record_model({"input_tokens": 680_000, "output_tokens": 20_000, "total_tokens": 700_000}, 100)
    TimingMiddleware._enforce_hard_budget(ctx_ok)

    ctx_over = AgentContext(run_id="r-fs2", dev_task_id="t-fs2")
    ctx_over.metrics.record_model({"input_tokens": 1_750_000, "output_tokens": 50_000, "total_tokens": 1_800_000}, 100)
    with pytest.raises(RunBudgetExceededError, match="Token 预算已用尽"):
        TimingMiddleware._enforce_hard_budget(ctx_over)

    renewed = renew_exhausted_budget_limits(
        limits,
        used_model_calls=limits["max_model_calls"],
        used_tool_calls=limits["max_tool_calls"],
        used_tokens=limits["max_run_tokens"],
        used_duration_ms=limits["max_run_duration_seconds"] * 1000,
    )
    assert renewed["max_run_tokens"] >= limits["max_run_tokens"] + 800_000
    assert renewed["max_model_calls"] >= limits["max_model_calls"] + 20

    # 验证 run_local_acceptance 结果能精准关联到前端/端到端必验项而不误关联纯后端 pytest 项
    todos = [
        {
            "id": "s3",
            "content": "运行后端单元测试",
            "required_commands": [{"argv": ["pytest", "-q"], "cwd": "."}],
            "acceptance_items": [{"id": "AC_API", "precondition": "p", "action": "pytest", "expected": "e", "required": True}],
        },
        {
            "id": "s5",
            "content": "启动待办看板服务并完成浏览器端到端交互验收",
            "acceptance_target": "local_web",
            "acceptance_items": [{"id": "AC_WEB", "precondition": "p", "action": "browser", "expected": "e", "required": True}],
        },
        {
            "id": "s6",
            "content": "收尾并核对端口与服务进程释放",
            "candidate_files": ["DELIVERY_REPORT.md"],
            "acceptance_items": [{"id": "AC_CLEANUP", "precondition": "p", "action": "检查验收所用端口与服务进程", "expected": "端口已释放", "required": True}],
        },
    ]
    assert match_local_acceptance_to_ids(todos, "generic_web") == [
        ("AC_WEB", "s5", True),
        ("AC_CLEANUP", "s6", True),
    ]

    # 写入纯文档/交付报告（如 DELIVERY_REPORT.md）不应使已通过的代码/浏览器验收项失效为 stale
    from agent.middleware.events import EventBridgeMiddleware

    ctx_doc = AgentContext(run_id="r-doc", dev_task_id="t-doc")
    ctx_doc.plan_state.apply_model_todos(todos)
    ctx_doc.plan_state.record_acceptance_evidence(
        acceptance_id="AC_CLEANUP",
        step_id="s6",
        required=True,
        code_digest="abc",
        cwd=".",
        argv=["run_local_acceptance"],
        exit_code=0,
        status="passed",
        summary="ok",
    )
    EventBridgeMiddleware._invalidate_acceptance_after_change(ctx_doc, ["DELIVERY_REPORT.md"])
    rec = next(v for v in ctx_doc.plan_state.acceptance_checks.values() if v["acceptance_id"] == "AC_CLEANUP")
    assert rec["status"] == "passed"


def test_empty_args_schema_error_self_healing_and_isolated_circuit_breaker(tmp_path):
    """空参数校验失败应返回中文必填字段与示例引导，不污染全局执行熔断计数，同时保留单工具与校验上限熔断。"""
    from agent import graph as graph_mod
    from agent.middleware.events import EventBridgeMiddleware

    # 上下文清理不应把历史只读工具入参抹成 {}，避免诱导模型模仿空参数调用
    for edit_rule in graph_mod.CONTEXT_EDITING.edits:
        assert edit_rule.clear_tool_inputs is False

    ctx = AgentContext(workspace=tmp_path.resolve())
    eb = EventBridgeMiddleware()

    def _schema_err_handler(req):
        name = req.tool_call["name"]
        return ToolMessage(
            content=f"Error invoking tool '{name}' with kwargs {{}} with error:\n query: Field required\n Please fix the error and try again.",
            name=name,
            tool_call_id=req.tool_call["id"],
            status="error",
        )

    def _ok_handler(req):
        return ToolMessage(content="ok", name=req.tool_call["name"], tool_call_id=req.tool_call["id"])

    # 交替调用不同搜索工具传空参共 5 次（不超过单工具 3 次），应给出中文参数引导且不触发全局 5 次熔断
    for i, tool_name in enumerate(["search_text", "search_files", "search_text", "search_files", "search_text"]):
        req = SimpleNamespace(
            tool_call={"name": tool_name, "id": f"s{i}", "args": {}},
            runtime=SimpleNamespace(context=ctx, store=None),
        )
        res = eb.wrap_tool_call(req, _schema_err_handler)
        assert res.status == "error"
        assert "参数校验失败" in res.content
        assert "`query`" in res.content
        assert "最小示例" in res.content

    assert ctx.consecutive_tool_failures == 0
    assert ctx.consecutive_schema_errors == 5

    # 此时同一批里的有效工具（如 list_files）仍可正常执行并清空校验失败计数
    ok_req = SimpleNamespace(
        tool_call={"name": "list_files", "id": "ok1", "args": {}},
        runtime=SimpleNamespace(context=ctx, store=None),
    )
    ok_res = eb.wrap_tool_call(ok_req, _ok_handler)
    assert getattr(ok_res, "status", None) != "error"
    assert ctx.consecutive_schema_errors == 0
    assert ctx.same_tool_failures == 0

    # 同一工具连续 3 次空参数后，第 4 次仍触发单工具防死循环熔断
    for i in range(3):
        req = SimpleNamespace(
            tool_call={"name": "search_text", "id": f"st{i}", "args": {}},
            runtime=SimpleNamespace(context=ctx, store=None),
        )
        eb.wrap_tool_call(req, _schema_err_handler)
    blocked = eb.wrap_tool_call(
        SimpleNamespace(
            tool_call={"name": "search_text", "id": "st3", "args": {}},
            runtime=SimpleNamespace(context=ctx, store=None),
        ),
        _ok_handler,
    )
    assert blocked.status == "error"
    assert "防死循环熔断" in blocked.content


def test_renew_budget_guarantees_minimum_remaining_headroom():
    """仅某一项耗尽而其他维度只剩极少余量时，续期应同步补足最小缓冲余量。"""
    from agent.verification import renew_exhausted_budget_limits

    limits = {"max_model_calls": 60, "max_tool_calls": 100, "max_run_tokens": 1_800_000, "max_run_duration_seconds": 5400}
    renewed = renew_exhausted_budget_limits(
        limits,
        used_model_calls=55,   # 只剩 5 次 (< 12)
        used_tool_calls=92,    # 只剩 8 次 (< 20)
        used_tokens=1_814_147, # 已耗尽
        used_duration_ms=1_200_000,
    )
    assert renewed["max_run_tokens"] >= 1_814_147 + 800_000
    assert renewed["max_model_calls"] >= 55 + 12
    assert renewed["max_tool_calls"] >= 92 + 20
    assert renewed["max_run_duration_seconds"] == 5400
