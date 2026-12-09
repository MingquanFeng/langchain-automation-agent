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
            seen_prompts.append(str(messages[0].content))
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
