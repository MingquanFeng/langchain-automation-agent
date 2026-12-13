from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from langgraph.store.memory import InMemoryStore

from agent import config
from agent.knowledge import (
    _knowledge_db_path,
    ensure_knowledge_index,
    relevant_knowledge_context,
    search_knowledge_index,
)
from agent.memory import (
    MemoryValidationError,
    list_memory_records,
    relevant_memory_context,
    save_memory_record,
)
from agent.tools.files import search_knowledge
from agent.tools.risk import TOOL_RISK_LEVELS
from agent.workspace import WorkspaceRules, save_workspace_rules, workspace_scope
from runtime.server import app


def test_desktop_knowledge_index_stays_in_app_home_after_workspace_switch(tmp_path: Path, monkeypatch) -> None:
    """桌面工作区会变化，索引路径始终归应用支持目录所有。"""
    home = tmp_path / "app_home"
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.setattr(config, "APP_HOME", home)
    monkeypatch.setattr(config, "DATA_DIR", first)
    first_index = _knowledge_db_path(first)
    monkeypatch.setattr(config, "DATA_DIR", second)
    second_index = _knowledge_db_path(second)
    assert first_index.parent == second_index.parent == home / "data" / "knowledge_index"
    assert first_index != second_index
    assert not (first / "knowledge_index").exists()
    assert not (second / "knowledge_index").exists()


def test_knowledge_index_incremental_search_and_security(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "app_data")
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "docs").mkdir()
    (ws / "docs" / "architecture.md").write_text(
        "# 系统架构\n\n本项目使用 FastAPI 与 LangGraph 构建单 Agent 运行时。\n",
        encoding="utf-8",
    )
    (ws / "docs" / "secret_dir").mkdir()
    (ws / "docs" / "secret_dir" / "internal.md").write_text(
        "# 机密\n\n绝密内容 secret_alpha_token_should_not_index\n",
        encoding="utf-8",
    )
    (ws / ".env").write_text(f"API_KEY={'sk-' + 'test1234567890abcdef'}\n", encoding="utf-8")
    (ws / "private.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (ws / ".git").mkdir()
    (ws / ".git" / "notes.md").write_text("git internal notes\n", encoding="utf-8")

    save_workspace_rules(ws, WorkspaceRules(blocked_paths=("docs/secret_dir",)))
    with workspace_scope(ws):
        ensure_knowledge_index(ws)
        hits = search_knowledge_index(ws, "FastAPI 运行时", limit=5)
        assert hits
        assert hits[0]["rel_path"] == "docs/architecture.md"
        assert not search_knowledge_index(ws, "secret_alpha_token_should_not_index", limit=5)
        assert not search_knowledge_index(ws, "1234567890abcdef", limit=5)
        assert not search_knowledge_index(ws, "git internal notes", limit=5)

        # 增量更新与删除
        (ws / "docs" / "architecture.md").write_text(
            "# 系统架构\n\n已迁移至 SQLite FTS5 知识索引。\n",
            encoding="utf-8",
        )
        updated_hits = search_knowledge_index(ws, "FTS5 知识索引", limit=5)
        assert updated_hits and updated_hits[0]["rel_path"] == "docs/architecture.md"

        (ws / "docs" / "architecture.md").unlink()
        assert not search_knowledge_index(ws, "FTS5 知识索引", limit=5)


def test_knowledge_context_and_read_only_tool(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "app_data")
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "guide.md").write_text(
        "# 部署指南\n\nWindows 安装包通过 build-windows.yml 在 GitHub Actions 构建。\n",
        encoding="utf-8",
    )
    from agent.tools import files as files_mod

    monkeypatch.setattr(files_mod, "SANDBOX", ws.resolve())
    with workspace_scope(ws):
        ctx_text = relevant_knowledge_context(ws, "Windows 安装包怎么构建")
        assert "[工作区知识索引" in ctx_text
        assert "guide.md" in ctx_text
        assert relevant_knowledge_context(str(ws), "Windows 安装包怎么构建") == ctx_text
        assert search_knowledge_index(str(ws), "GitHub Actions", limit=3)

        tool_out = search_knowledge.invoke({"query": "GitHub Actions", "limit": 3})
        assert "guide.md" in tool_out
    assert TOOL_RISK_LEVELS["search_knowledge"] == "read_only"


def test_task_experience_governance_and_secret_guard(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "app_data")
    ws = tmp_path / "workspace"
    ws.mkdir()
    store = InMemoryStore()

    with workspace_scope(ws):
        try:
            save_memory_record(
                store,
                scope="project",
                memory_kind="experience",
                content=f"不要存 {'sk-' + '1234567890abcdefghij'}",
                source="agent",
            )
            raise AssertionError("应该拦截敏感凭据")
        except MemoryValidationError as exc:
            assert "敏感凭据" in str(exc)

        exp = save_memory_record(
            store,
            scope="project",
            memory_kind="experience",
            content="运行 pytest 前需优先使用 .venv/bin/python 避免缺依赖",
            source="agent",
            expiration_policy="90_days",
        )
        assert exp["memory_type"] == "experience"
        assert exp["expiration_policy"] == "90_days"

        save_memory_record(
            store,
            scope="project",
            memory_kind="fact",
            content="项目入口在 runtime/server.py",
            source="settings",
        )

        only_exp = list_memory_records(store, scope="project", memory_type="experience")
        assert len(only_exp["items"]) == 1
        assert only_exp["items"][0]["id"] == exp["id"]

        injected = relevant_memory_context(store, "如何运行 pytest")
        assert "project [经验]" in injected
        assert ".venv/bin/python" in injected


def test_routes_knowledge_and_experience(tmp_path: Path, monkeypatch) -> None:
    from runtime import routes_memories

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "app_data")
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "README.md").write_text("# 项目说明\n\n支持知识索引检索。\n", encoding="utf-8")
    monkeypatch.setattr("agent.workspace.current_workspace", lambda _data_dir=None: ws)
    store = InMemoryStore()
    monkeypatch.setattr(routes_memories, "_agent_memory_store", lambda: store)

    client = TestClient(app)
    res_search = client.get("/knowledge/search", params={"query": "知识索引"})
    assert res_search.status_code == 200
    assert res_search.json()["items"][0]["rel_path"] == "README.md"

    res_create = client.post(
        "/memories",
        json={
            "scope": "project",
            "memory_type": "experience",
            "content": "构建桌面应用前先跑 npm run check",
            "expiration_policy": "90_days",
        },
    )
    assert res_create.status_code == 201
    assert res_create.json()["memory_type"] == "experience"

    res_list = client.get("/memories", params={"scope": "project", "memory_type": "experience"})
    assert res_list.status_code == 200
    assert len(res_list.json()["items"]) == 1
