"""工具风险登记与权限决策的单元测试。"""

from dataclasses import dataclass

import pytest
from langchain.agents.middleware import ToolRetryMiddleware

from agent.graph import RETRY
from agent.tools import ALL_TOOLS, TOOL_RISK_LEVELS
from agent.tools.risk import decide_tool_permission, validate_tool_risk_levels


def test_every_registered_tool_has_a_risk_level():
    """正式工具集合与风险表应一一对应。"""
    validate_tool_risk_levels(ALL_TOOLS)
    assert {tool.name for tool in ALL_TOOLS} == set(TOOL_RISK_LEVELS)


def test_automatic_retry_is_limited_to_registered_read_only_tools():
    """新增或改级别的工具不能意外继承会重放副作用的自动重试。"""
    retry = next(item for item in RETRY if isinstance(item, ToolRetryMiddleware))
    for name, level in TOOL_RISK_LEVELS.items():
        assert retry._should_retry_tool(name) is (level == "read_only"), name
    assert not retry._should_retry_tool("write_todos")
    assert not retry._should_retry_tool("unregistered_tool")


@pytest.mark.parametrize(
    "tool_name",
    [
        "directory_tree", "search_files", "search_text", "list_files", "read_file",
        "read_json", "read_csv", "list_file_backups", "list_memories",
    ],
)
def test_read_only_tools_are_allowed_without_write_permission(tool_name):
    assert decide_tool_permission(tool_name, allow_write=False) == "allow"


def test_todo_state_tool_is_allowed_without_write_permission():
    """内部待办状态不是文件写入或外部副作用，不应触发默认拒绝。"""
    assert decide_tool_permission("write_todos", allow_write=False) == "allow"


@pytest.mark.parametrize(
    "tool_name",
    [
        "write_file", "append_file", "save_json", "edit_file", "edit_files", "restore_file_backup",
        "save_memory", "delete_memory", "notify", "notify_summary",
    ],
)
def test_side_effect_tools_require_approval_by_default(tool_name):
    assert decide_tool_permission(tool_name, allow_write=False) == "require_approval"


def test_command_tool_requires_approval_even_with_legacy_write_permission():
    """高风险命令不得被旧 allow_write=True 绕过。"""
    assert decide_tool_permission("run_command", allow_write=False) == "require_approval"
    assert decide_tool_permission("run_command", allow_write=True) == "require_approval"
    assert decide_tool_permission("install_python_dependency", allow_write=False) == "require_approval"
    assert decide_tool_permission("install_python_dependency", allow_write=True) == "require_approval"


@pytest.mark.parametrize("tool_name", ["deepwiki_structure", "deepwiki_question", "github_source"])
@pytest.mark.parametrize("allow_write", [False, True])
def test_external_mcp_calls_always_require_one_time_approval(tool_name, allow_write):
    """旧整轮写权限也不能批准向第三方发送仓库名或问题。"""
    assert decide_tool_permission(tool_name, allow_write=allow_write) == "require_approval"


@pytest.mark.parametrize("tool_name", ["write_file", "notify"])
def test_legacy_write_permission_remains_an_explicit_override(tool_name):
    assert decide_tool_permission(tool_name, allow_write=True) == "allow"


@pytest.mark.parametrize("tool_name", ["unregistered_tool", None])
@pytest.mark.parametrize("allow_write", [False, True])
def test_unregistered_tools_are_denied_even_with_legacy_override(tool_name, allow_write):
    assert decide_tool_permission(tool_name, allow_write=allow_write) == "deny"


@dataclass
class _NamedTool:
    name: str


def test_validation_rejects_missing_risk_entry():
    with pytest.raises(RuntimeError, match="缺少风险等级"):
        validate_tool_risk_levels([_NamedTool("new_tool")], {})


def test_validation_rejects_stale_risk_entry():
    with pytest.raises(RuntimeError, match="风险表中有未注册工具"):
        validate_tool_risk_levels([], {"removed_tool": "read_only"})


def test_validation_rejects_duplicate_tool_names():
    with pytest.raises(RuntimeError, match="重复名称"):
        validate_tool_risk_levels([_NamedTool("tool"), _NamedTool("tool")], {"tool": "read_only"})


def test_validation_rejects_unknown_risk_level():
    with pytest.raises(RuntimeError, match="未知风险等级"):
        validate_tool_risk_levels([_NamedTool("tool")], {"tool": "dangerous"})


def test_allow_all_bypasses_approval_and_plan_auth_enforces_non_allow_all() -> None:
    """用户显式切换到 allow_all（完全允许）时不弹出审批；非 allow_all 模式绑定计划授权时仍须逐次核对。"""
    assert decide_tool_permission("write_file", allow_write=False, execution_mode="allow_all", has_active_plan=True) == "allow"
    assert decide_tool_permission("run_command", allow_write=False, execution_mode="allow_all", has_active_plan=True) == "allow"
    assert decide_tool_permission("stop_local_preview", allow_write=False, execution_mode="allow_all", has_plan_authorization=True) == "allow"
    assert decide_tool_permission("read_file", allow_write=False, execution_mode="allow_all", has_active_plan=True) == "allow"
    assert decide_tool_permission("write_file", allow_write=True, execution_mode="standard", has_plan_authorization=True) == "require_approval"
