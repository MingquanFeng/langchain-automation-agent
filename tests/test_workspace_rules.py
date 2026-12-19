"""验证细粒度工作区规则的持久化、工具拦截、上下文注入与 HTTP 接口。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

from agent import workspace as ws_mod
from agent.context import AgentContext
from agent.graph import build_agent
from agent.tools import edits as edits_mod
from agent.tools import files as files_mod
from agent.tools.edits import edit_file
from agent.tools.files import (
    copy_file,
    create_directory,
    delete_file,
    directory_tree,
    file_info,
    list_files,
    move_file,
    read_file,
    search_files,
    search_text,
    write_file,
)
from agent.workspace import (
    WorkspaceRules,
    load_workspace_rules,
    normalize_workspace_rules,
    save_workspace_rules,
    workspace_scope,
)
from fakes import FakeModel
from runtime import server as server_mod


def test_normalize_and_persist_workspace_rules(tmp_path, monkeypatch):
    app_home = tmp_path / "app_home"
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    monkeypatch.setattr(ws_mod, "APP_HOME", app_home)

    with pytest.raises(ValueError):
        normalize_workspace_rules(blocked_paths=["."])
    with pytest.raises(ValueError):
        normalize_workspace_rules(blocked_paths=["../outside"])
    with pytest.raises(ValueError):
        normalize_workspace_rules(read_only_paths=["/abs/path"])
    with pytest.raises(ValueError):
        normalize_workspace_rules(instructions="x" * 1201)

    saved = save_workspace_rules(
        ws_a,
        normalize_workspace_rules(
            blocked_paths=["secrets/", "secrets", "private/keys\\"],
            read_only_paths=["docs/frozen/"],
            instructions="  仅修改 src/  ",
        ),
    )
    assert saved.blocked_paths == ("secrets", "private/keys")
    assert saved.read_only_paths == ("docs/frozen",)
    assert saved.instructions == "仅修改 src/"

    assert load_workspace_rules(ws_a) == saved
    assert load_workspace_rules(ws_b) == WorkspaceRules()


def test_workspace_rules_enforce_blocked_and_read_only_paths(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    (workspace / "secrets").mkdir(parents=True)
    (workspace / "secrets" / "token.txt").write_text("SECRET_TOKEN", encoding="utf-8")
    (workspace / "frozen").mkdir(parents=True)
    (workspace / "frozen" / "spec.md").write_text("frozen content", encoding="utf-8")
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")

    monkeypatch.setattr(files_mod, "SANDBOX", workspace)
    monkeypatch.setattr(edits_mod, "BACKUP_DIR", tmp_path / "backups")

    rules = WorkspaceRules(
        blocked_paths=("secrets",),
        read_only_paths=("frozen",),
        instructions="不要修改 frozen 目录。",
    )
    with workspace_scope(workspace, rules=rules):
        listed = list_files.invoke({})
        assert "frozen/spec.md" in listed
        assert "secrets/token.txt" not in listed

        tree = directory_tree.invoke({})
        assert "frozen/" in tree
        assert "token.txt" not in tree

        assert "没有找到" in search_files.invoke({"query": "token"})
        assert "没有在匹配" in search_text.invoke({"query": "SECRET_TOKEN"})

        # blocked_paths: 读写改删建均禁止
        assert "根据工作区规则" in read_file.invoke({"path": "secrets/token.txt"})
        assert "根据工作区规则" in file_info.invoke({"path": "secrets"})
        assert "根据工作区规则" in write_file.invoke({"path": "secrets/new.txt", "content": "x"})
        assert "根据工作区规则" in create_directory.invoke({"path": "secrets/sub"})
        assert "根据工作区规则" in copy_file.invoke({"source": "secrets/token.txt", "destination": "src/leak.txt"})
        assert "根据工作区规则" in edit_file.invoke({
            "path": "secrets/token.txt",
            "old_text": "SECRET_TOKEN",
            "new_text": "X",
        })

        # read_only_paths: 允许读取/元信息/作为复制源，禁止写入/编辑/移动/删除/建目录
        assert "frozen content" in read_file.invoke({"path": "frozen/spec.md"})
        assert '"type": "directory"' in file_info.invoke({"path": "frozen"})
        assert "已复制 frozen/spec.md 到 src/spec_copy.md" in copy_file.invoke({
            "source": "frozen/spec.md",
            "destination": "src/spec_copy.md",
        })
        assert "只读" in write_file.invoke({"path": "frozen/spec.md", "content": "x"})
        assert "只读" in create_directory.invoke({"path": "frozen/sub"})
        assert "只读" in copy_file.invoke({"source": "src/app.py", "destination": "frozen/app.py"})
        assert "只读" in move_file.invoke({"source": "frozen/spec.md", "destination": "src/moved.md"})
        assert "只读" in delete_file.invoke({"path": "frozen/spec.md"})
        assert "只读" in edit_file.invoke({
            "path": "frozen/spec.md",
            "old_text": "frozen content",
            "new_text": "changed",
        })
        assert (workspace / "frozen" / "spec.md").read_text(encoding="utf-8") == "frozen content"


def test_workspace_rules_inject_context_and_http_api(tmp_path, monkeypatch):
    app_home = tmp_path / "app_home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(ws_mod, "APP_HOME", app_home)
    monkeypatch.setattr(server_mod, "DATA_DIR", workspace)

    # HTTP GET/PUT 接口在独立模式下可读写当前工作区规则，并拒绝非法路径
    with TestClient(server_mod.app) as client:
        resp = client.get("/workspaces/rules")
        assert resp.status_code == 200
        assert resp.json() == {"blocked_paths": [], "read_only_paths": [], "instructions": ""}

        bad = client.put("/workspaces/rules", json={"blocked_paths": ["../escape"]})
        assert bad.status_code == 400

        ok = client.put(
            "/workspaces/rules",
            json={
                "blocked_paths": ["secrets"],
                "read_only_paths": ["docs"],
                "instructions": "请遵守项目规则。",
            },
        )
        assert ok.status_code == 200
        assert ok.json() == {
            "blocked_paths": ["secrets"],
            "read_only_paths": ["docs"],
            "instructions": "请遵守项目规则。",
        }

    # 模型调用时会把当前工作区规则注入系统上下文
    seen_prompts: list[str] = []

    class InspectModel(FakeModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            seen_prompts.append("\n".join(str(m.content) for m in messages))
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    agent = build_agent(
        model=InspectModel(messages=iter([AIMessage(content="收到")])),
        checkpointer=InMemorySaver(),
    )
    agent.invoke(
        {"messages": [HumanMessage(content="你好")]},
        {"configurable": {"thread_id": "t-ws-rules-ctx"}},
        context=AgentContext(task_name="test", trigger="lab", allow_write=False, workspace=str(workspace)),
    )
    assert seen_prompts
    assert "[工作区规则]" in seen_prompts[0]
    assert "禁止访问路径：secrets" in seen_prompts[0]
    assert "只读路径：docs" in seen_prompts[0]
    assert "项目说明：请遵守项目规则。" in seen_prompts[0]


def test_p32_isolated_copy_preserves_dirty_tree_filters_sensitive_and_inherits_rules(tmp_path):
    """P3.2：隔离副本从实际工作树复制（含未提交/未跟踪文件），继承规则、排除密钥/数据/缓存/外部链接并保留原目录与暂存区摘要。"""
    import os
    import subprocess
    from agent.isolated_copy import (
        cleanup_isolated_workspace_copy,
        create_isolated_workspace_copy,
        verify_source_workspace_unchanged,
    )
    from agent.context import TaskPlanAuthorization
    from agent.workspace import WorkspaceRules

    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")

    src = tmp_path / "repo"
    src.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=src, env=env, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    (src / "app.py").write_text("x = 1\n", encoding="utf-8")
    (src / "staged.py").write_text("s = 1\n", encoding="utf-8")
    (src / ".env.example").write_text("LLM_API_KEY=example\n", encoding="utf-8")
    (src / "docs").mkdir()
    (src / "docs" / "spec.md").write_text("readonly doc\n", encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")

    # 制造未提交修改、已暂存修改、未跟踪文件
    (src / "app.py").write_text("x = 2  # uncommitted\n", encoding="utf-8")
    (src / "staged.py").write_text("s = 2  # staged\n", encoding="utf-8")
    git("add", "staged.py")
    (src / "untracked.py").write_text("u = 3\n", encoding="utf-8")

    # 制造应排除的敏感文件、真实业务库、缓存目录、禁止路径与外部符号链接
    (src / ".env").write_text("API_KEY=real-secret\n", encoding="utf-8")
    (src / "private.key").write_text("PRIVATE KEY", encoding="utf-8")
    (src / "prod.sqlite3").write_bytes(b"SQLite format 3\x00")
    for suffix in ("-wal", "-shm", "-journal"):
        (src / f"prod.sqlite3{suffix}").write_bytes(b"private")
    (src / "__pycache__").mkdir()
    (src / "__pycache__" / "app.cpython-313.pyc").write_bytes(b"\x00\x01")
    (src / "blocked_dir").mkdir()
    (src / "blocked_dir" / "secret.txt").write_text("blocked", encoding="utf-8")
    (src / "ext_link.txt").symlink_to(outside)

    rules = WorkspaceRules(blocked_paths=("blocked_dir",), read_only_paths=("docs",))
    copy_base = tmp_path / "copies"
    copy = create_isolated_workspace_copy(
        src,
        task_id="task-p32",
        authorization_id="auth-p32",
        rules=rules,
        copy_base_dir=copy_base,
    )
    try:
        copy_root = Path(copy.copy_root)
        # 1. 包含实际工作树的未提交修改、暂存修改、未跟踪文件与 .env.example
        assert (copy_root / "app.py").read_text(encoding="utf-8") == "x = 2  # uncommitted\n"
        assert (copy_root / "staged.py").read_text(encoding="utf-8") == "s = 2  # staged\n"
        assert (copy_root / "untracked.py").read_text(encoding="utf-8") == "u = 3\n"
        assert (copy_root / ".env.example").is_file()
        assert (copy_root / "docs" / "spec.md").is_file()

        # 2. 排除禁止路径、密钥、业务库、缓存、.git 与外部符号链接
        assert not (copy_root / ".git").exists()
        assert not (copy_root / ".env").exists()
        assert not (copy_root / "private.key").exists()
        assert not (copy_root / "prod.sqlite3").exists()
        assert not (copy_root / "__pycache__").exists()
        assert not (copy_root / "blocked_dir").exists()
        assert not (copy_root / "ext_link.txt").exists()
        assert "blocked_dir" in copy.excluded["blocked_rules"]
        assert ".env" in copy.excluded["secrets"]
        assert "prod.sqlite3" in copy.excluded["business_data"]
        for suffix in ("-wal", "-shm", "-journal"):
            assert not (copy_root / f"prod.sqlite3{suffix}").exists()
            assert f"prod.sqlite3{suffix}" in copy.excluded["business_data"]
        assert "__pycache__" in copy.excluded["caches"]
        assert "ext_link.txt" in copy.excluded["symlinks"]

        # 3. 保留原目录与暂存区摘要
        assert copy.git_baseline["is_git_repo"] is True
        assert "staged.py" in copy.git_baseline["staged_files"]
        assert copy.git_baseline["staged_digest"]
        assert "app.py" in copy.git_baseline["unstaged_files"]
        assert "untracked.py" in copy.git_baseline["untracked_files"]

        # 4. 通过 Agent 在隔离副本内执行：允许修改授权文件 app.py，拦截写入只读路径 docs/spec.md，且原目录与暂存区不变
        todos = [{
            "id": "s1",
            "content": "修改 app.py",
            "status": "in_progress",
            "candidate_files": ["app.py", "docs/spec.md"],
        }]
        auth = TaskPlanAuthorization.from_plan(
            task_id="task-p32",
            workspace=str(src),
            plan_version=1,
            scope_version=1,
            todos=todos,
            budget={},
        )
        ctx = AgentContext(
            task_name="p32-exec",
            trigger="api",
            allow_write=False,
            workspace=str(src),
        )
        ctx.plan_state.restore(todos, version=1, scope_version=1)
        ctx.plan_authorization = auth
        ctx.isolated_copy = copy

        agent = build_agent(
            model=FakeModel(messages=iter([
                AIMessage(content="", tool_calls=[
                    {"name": "write_file", "args": {"path": "app.py", "content": "x = 99\n"}, "id": "c-app", "type": "tool_call"},
                    {"name": "write_file", "args": {"path": "docs/spec.md", "content": "hack"}, "id": "c-ro", "type": "tool_call"},
                ]),
                AIMessage(content="已完成副本修改"),
            ])),
            checkpointer=InMemorySaver(),
        )
        agent.invoke(
            {"messages": [HumanMessage(content="修改副本")]},
            {"configurable": {"thread_id": "t-p32-exec"}},
            context=ctx,
        )

        # 副本内 app.py 已修改；继承的只读规则拦截了 docs/spec.md 写入
        assert (copy_root / "app.py").read_text(encoding="utf-8") == "x = 99\n"
        assert (copy_root / "docs" / "spec.md").read_text(encoding="utf-8") == "readonly doc\n"
        # 原工作树与暂存区完全不变
        unchanged, diffs = verify_source_workspace_unchanged(copy)
        assert unchanged is True, diffs
        assert (src / "app.py").read_text(encoding="utf-8") == "x = 2  # uncommitted\n"
    finally:
        assert cleanup_isolated_workspace_copy(copy) is True
        assert not Path(copy.copy_root).exists()
