"""P2 受控 Git 变更工具、风险分级与审批预览单元测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent.tools import ALL_TOOLS
from agent.tools import files as files_mod
from agent.tools.code_nav import (
    git_branch,
    git_commit,
    git_log,
    git_stage,
)
from agent.tools.edits import prepare_approval_preview
from agent.tools.risk import (
    SESSION_APPROVABLE_RISK_LEVELS,
    TOOL_RISK_LEVELS,
    decide_tool_permission,
    supports_session_approval,
)
from agent.tools.subagent import _READONLY_EXPLORE_TOOLS


@pytest.fixture
def git_sandbox(tmp_path, monkeypatch) -> Path:
    ws = tmp_path.resolve()
    monkeypatch.setattr(files_mod, "SANDBOX", ws)
    subprocess.run(["git", "init"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws, check=True)
    hello = ws / "hello.py"
    hello.write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "hello.py"], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-m", "init commit"], cwd=ws, check=True, capture_output=True)
    return ws


def test_git_write_tools_risk_and_subagent_isolation():
    all_names = {t.name for t in ALL_TOOLS}
    subagent_names = {t.name for t in _READONLY_EXPLORE_TOOLS}
    assert "git_write" not in SESSION_APPROVABLE_RISK_LEVELS

    for name in ("git_stage", "git_commit", "git_branch"):
        assert name in all_names
        assert name not in subagent_names
        assert TOOL_RISK_LEVELS[name] == "git_write"
        assert supports_session_approval(name) is False
        assert decide_tool_permission(name, allow_write=False) == "require_approval"
        assert decide_tool_permission(name, allow_write=True) == "require_approval"
        assert decide_tool_permission(name, allow_write=True, execution_mode="readonly") == "deny"


def test_git_stage_commit_branch_security_guards(git_sandbox: Path):
    (git_sandbox / ".env").write_text("SECRET=123\n", encoding="utf-8")

    assert "禁止使用 `.`" in git_stage.invoke({"paths": ["."]})
    assert "非法路径" in git_stage.invoke({"paths": ["-A"]})
    assert "敏感" in git_stage.invoke({"paths": [".env"]})
    assert "超出允许范围" in git_stage.invoke({"paths": ["../outside.py"]})

    assert "不能为空" in git_commit.invoke({"message": "   "})
    assert "没有已暂存" in git_commit.invoke({"message": "empty commit"})

    with pytest.raises(Exception):
        git_branch.invoke({"action": "delete", "name": "main"})
    del_preview = prepare_approval_preview("git_branch", "c_del", {"action": "delete", "name": "main"}, None)
    assert del_preview.error and "仅支持 list、create、switch" in del_preview.error
    assert "非法分支名" in git_branch.invoke({"action": "create", "name": "-D"})
    assert "非法字符" in git_branch.invoke({"action": "create", "name": "feat..bad"})


def test_git_write_workflow_and_approval_previews(git_sandbox: Path):
    hello = git_sandbox / "hello.py"
    hello.write_text("print('v2')\n", encoding="utf-8")

    # 1. git_branch 预览与创建切换
    branch_preview = prepare_approval_preview(
        "git_branch", "c1", {"action": "create", "name": "feat/p2-demo"}, None
    )
    assert branch_preview.error is None
    assert branch_preview.args["action"] == "create"
    assert branch_preview.args["name"] == "feat/p2-demo"
    assert branch_preview.args["current_branch"]

    branch_res = git_branch.invoke({"action": "create", "name": "feat/p2-demo"})
    assert "feat/p2-demo" in branch_res
    assert "feat/p2-demo" in git_branch.invoke({"action": "list"})

    # 2. git_commit 在未暂存前预览应返回明确错误
    empty_commit_preview = prepare_approval_preview(
        "git_commit", "c2", {"message": "feat: update hello"}, None
    )
    assert empty_commit_preview.error and "没有已暂存" in empty_commit_preview.error

    # 3. git_stage 预览与暂存
    stage_preview = prepare_approval_preview(
        "git_stage", "c3", {"paths": ["hello.py"], "unstage": False}, None
    )
    assert stage_preview.error is None
    assert stage_preview.args["branch"] == "feat/p2-demo"
    assert stage_preview.args["paths"] == ["hello.py"]
    assert "hello.py" in stage_preview.args["diff_summary"]

    stage_res = git_stage.invoke({"paths": ["hello.py"]})
    assert "已暂存 1 个路径" in stage_res

    # 4. git_commit 预览含分支、文件列表、diff 与 commit message
    commit_preview = prepare_approval_preview(
        "git_commit", "c4", {"message": "feat: update hello"}, None
    )
    assert commit_preview.error is None
    assert commit_preview.args["branch"] == "feat/p2-demo"
    assert commit_preview.args["message"] == "feat: update hello"
    assert any("hello.py" in line for line in commit_preview.args["staged_files"])
    assert "+print('v2')" in commit_preview.args["diff"]

    commit_res = git_commit.invoke({"message": "feat: update hello"})
    assert "feat: update hello" in commit_res
    assert "feat: update hello" in git_log.invoke({"limit": 3})

    # 5. unstage 预览与取消暂存
    hello.write_text("print('v3')\n", encoding="utf-8")
    git_stage.invoke({"paths": ["hello.py"]})
    unstage_res = git_stage.invoke({"paths": ["hello.py"], "unstage": True})
    assert "已取消暂存 1 个路径" in unstage_res
