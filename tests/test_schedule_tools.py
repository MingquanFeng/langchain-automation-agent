"""阿序自配置定时任务工具单元测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent.config import RUNTIME, TOOL_GROUPS
from agent.context import AgentContext
from agent.middleware.custom import _select_run_tool_profile
from agent.tools import ALL_TOOLS, SCHEDULE_TOOLS, decide_tool_permission, validate_tool_risk_levels
from agent.tools.risk import ALWAYS_PER_CALL_APPROVAL_TOOLS, TOOL_RISK_LEVELS, supports_session_approval
from agent.tools.schedule import (
    delete_scheduled_task,
    list_scheduled_tasks,
    run_scheduled_task,
    save_scheduled_task,
    update_scheduled_task,
)
from runtime import scheduler as scheduler_mod
from runtime import tasks as tasks_mod


@pytest.fixture()
def isolated_task_registry(monkeypatch):
    """隔离内存任务表，并关闭测试模式限制以验证工具逻辑。"""
    monkeypatch.delenv("AUTOMATION_AGENT_TEST_MODE", raising=False)
    monkeypatch.delenv("AXU_DISABLE_SCHEDULER", raising=False)
    monkeypatch.setattr(tasks_mod, "_store", None)
    monkeypatch.setattr(tasks_mod, "_registry", {})
    prev_enabled = RUNTIME.scheduler_enabled
    object.__setattr__(RUNTIME, "scheduler_enabled", True)
    synced_calls: list[str] = []
    monkeypatch.setattr(scheduler_mod, "start_scheduler", lambda: synced_calls.append("sync"))
    monkeypatch.setattr(scheduler_mod, "list_jobs", lambda: [{"id": "早报", "next_run": "2026-12-25 09:00:00+08:00"}])
    try:
        yield synced_calls
    finally:
        object.__setattr__(RUNTIME, "scheduler_enabled", prev_enabled)


def test_schedule_tools_registered_and_risk_matrix():
    validate_tool_risk_levels(ALL_TOOLS)
    names = {t.name for t in SCHEDULE_TOOLS}
    assert names == {
        "list_scheduled_tasks",
        "save_scheduled_task",
        "update_scheduled_task",
        "delete_scheduled_task",
        "run_scheduled_task",
    }
    assert TOOL_GROUPS["schedule"] == names
    assert TOOL_RISK_LEVELS["list_scheduled_tasks"] == "read_only"

    for mode in ("standard", "readonly", "strict", "allow_all"):
        assert decide_tool_permission("list_scheduled_tasks", allow_write=False, execution_mode=mode) == "allow"

    for tool_name in ("save_scheduled_task", "update_scheduled_task", "delete_scheduled_task", "run_scheduled_task"):
        assert TOOL_RISK_LEVELS[tool_name] == "capability_config"
        assert tool_name in ALWAYS_PER_CALL_APPROVAL_TOOLS
        assert supports_session_approval(tool_name) is False
        # 完全允许下无需审批
        assert decide_tool_permission(tool_name, allow_write=False, execution_mode="allow_all") == "allow"
        # standard / strict 下强制逐次审批（即使 allow_write=True）
        assert decide_tool_permission(tool_name, allow_write=True, execution_mode="standard") == "require_approval"
        assert decide_tool_permission(tool_name, allow_write=False, execution_mode="strict") == "require_approval"
        # readonly 下拒绝
        assert decide_tool_permission(tool_name, allow_write=False, execution_mode="readonly") == "deny"


def test_list_save_rename_delete_scheduled_tasks(isolated_task_registry):
    # 参数校验
    assert "不能为空" in save_scheduled_task.invoke({"name": "  ", "cron": "0 9 * * *", "instruction": "hi"})
    assert "不能为空" in save_scheduled_task.invoke({"name": "早报", "cron": "0 9 * * *", "instruction": "  "})
    assert "无效的 5 段 cron" in save_scheduled_task.invoke({"name": "早报", "cron": "bad cron", "instruction": "hi"})

    # 新建
    created = json.loads(
        save_scheduled_task.invoke({
            "name": "早报",
            "cron": "0 9 * * *",
            "instruction": "总结今日待办",
            "allow_write": False,
            "enabled": True,
        })
    )
    assert created["saved"] == "早报"
    assert created["synced"] is True
    assert isolated_task_registry == ["sync"]

    # 查询并合并 next_run
    listed = json.loads(list_scheduled_tasks.invoke({}))
    assert listed["timezone"] == RUNTIME.timezone
    assert len(listed["tasks"]) == 1
    assert listed["tasks"][0]["name"] == "早报"
    assert listed["tasks"][0]["next_run"] == "2026-12-25 09:00:00+08:00"

    # 重命名并开启 allow_write / 暂停
    missing_old = save_scheduled_task.invoke({
        "name": "新早报",
        "old_name": "不存在的任务",
        "cron": "0 10 * * *",
        "instruction": "总结今日待办",
    })
    assert "未找到待重命名的原任务" in missing_old

    renamed = json.loads(
        save_scheduled_task.invoke({
            "name": "新早报",
            "old_name": "早报",
            "cron": "0 10 * * *",
            "instruction": "总结并推送",
            "allow_write": True,
            "enabled": False,
        })
    )
    assert renamed["saved"] == "新早报"
    assert renamed["allow_write"] is True
    assert renamed["enabled"] is False
    assert [t.name for t in tasks_mod.all_tasks()] == ["新早报"]

    # 原地局部修改（只改 cron，保留原 instruction / allow_write / enabled）
    patched = json.loads(update_scheduled_task.invoke({"name": "新早报", "cron": "30 9 * * *"}))
    assert patched["updated"] == "新早报"
    assert patched["cron"] == "30 9 * * *"
    assert patched["allow_write"] is True
    assert patched["enabled"] is False
    assert "未找到" in update_scheduled_task.invoke({"name": "不存在的任务", "cron": "30 9 * * *"})

    # 删除
    assert "已删除" in delete_scheduled_task.invoke({"name": "新早报"})
    assert "未找到" in delete_scheduled_task.invoke({"name": "新早报"})
    assert tasks_mod.all_tasks() == []


def test_run_scheduled_task_and_test_mode_guard(isolated_task_registry, monkeypatch):
    triggered: list[tuple[str, str | None]] = []

    def fake_trigger(name: str, *, workspace: str | None = None):
        if name != "巡检":
            raise KeyError(name)
        triggered.append((name, workspace))
        return {"started": name, "status": "running"}

    monkeypatch.setattr(scheduler_mod, "trigger_task", fake_trigger)
    fake_runtime = SimpleNamespace(context=AgentContext(task_name="t", workspace="/tmp/demo"))

    ok_res = json.loads(run_scheduled_task.func(name="巡检", runtime=fake_runtime))
    assert ok_res == {"started": "巡检", "status": "running"}
    assert triggered == [("巡检", "/tmp/demo")]

    err_res = run_scheduled_task.func(name="不存在", runtime=fake_runtime)
    assert "触发定时任务失败" in err_res

    # 测试模式拒绝一切写/触发操作
    monkeypatch.setenv("AUTOMATION_AGENT_TEST_MODE", "1")
    assert "不允许修改或触发定时任务" in save_scheduled_task.invoke({
        "name": "x", "cron": "0 9 * * *", "instruction": "y"
    })
    assert "不允许修改或触发定时任务" in delete_scheduled_task.invoke({"name": "x"})
    assert "不允许修改或触发定时任务" in run_scheduled_task.func(name="巡检", runtime=fake_runtime)


def test_tool_profile_mounts_schedule_tools_on_hint():
    ctx_std = AgentContext(task_name="t", execution_mode="standard")
    _, std_tools = _select_run_tool_profile("帮我每天早上9点定时汇总待办", ctx_std)
    assert {"list_scheduled_tasks", "save_scheduled_task", "delete_scheduled_task", "run_scheduled_task"} <= std_tools

    _, plain_tools = _select_run_tool_profile("你好", ctx_std)
    assert "save_scheduled_task" not in plain_tools

    ctx_ro = AgentContext(task_name="t", execution_mode="readonly")
    _, ro_tools = _select_run_tool_profile("帮我每天定时汇总待办", ctx_ro)
    assert "list_scheduled_tasks" in ro_tools
    assert "save_scheduled_task" not in ro_tools


def test_scheduled_task_allow_external_read_permission(isolated_task_registry, monkeypatch):
    """定时任务显式开启 allow_external_read 后放行联网只读工具，但不放行命令执行。"""
    import json
    from agent.tools.risk import decide_tool_permission
    from agent.tools.schedule import save_scheduled_task, update_scheduled_task
    from runtime import scheduler as scheduler_mod
    from runtime.tasks import all_tasks

    assert decide_tool_permission("fetch_web_page", allow_write=False, allow_external_read=False) == "require_approval"
    assert decide_tool_permission("fetch_web_page", allow_write=False, allow_external_read=True) == "allow"
    assert decide_tool_permission("web_search", allow_write=False, allow_external_read=True) == "allow"
    assert decide_tool_permission("run_command", allow_write=False, allow_external_read=True) == "require_approval"

    saved = json.loads(save_scheduled_task.invoke({
        "name": "热榜抓取",
        "cron": "0 8 * * *",
        "instruction": "抓取 GitHub Trending",
        "allow_write": False,
        "allow_external_read": True,
    }))
    assert saved["allow_external_read"] is True

    updated = json.loads(update_scheduled_task.invoke({"name": "热榜抓取", "allow_write": True}))
    assert updated["allow_write"] is True
    assert updated["allow_external_read"] is True

    seen = {}

    def fake_run_task(**kwargs):
        seen.update(kwargs)
        return {"output": "ok"}

    monkeypatch.setattr(scheduler_mod, "run_task", fake_run_task)
    task = next(t for t in all_tasks() if t.name == "热榜抓取")
    scheduler_mod._execute(task)
    assert seen["allow_external_read"] is True
    assert seen["allow_write"] is True
