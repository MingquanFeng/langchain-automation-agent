"""工具智能发现（search_tools）多字段排序、过滤与 MCP 提示单元测试。"""

from __future__ import annotations

from types import SimpleNamespace

from agent import config as config_mod
from agent import mcp as mcp_mod
from agent.context import AgentContext
from agent.tools import capabilities as cap_mod
from agent.tools.capabilities import _fuse_rankings_rrf, search_tools


def _run_search(query: str, ctx: AgentContext) -> str:
    """以最小 runtime 包装直接调用 search_tools 工具函数。"""
    return search_tools.func(query=query, runtime=SimpleNamespace(context=ctx))


def test_search_tools_empty_query_returns_guidance():
    ctx = AgentContext(task_name="disc-empty")
    out = _run_search("   ", ctx)
    assert "请提供至少一个搜索关键词" in out
    assert not ctx.unlocked_tools


def test_search_tools_synonym_ranking_and_risk_labels():
    ctx = AgentContext(task_name="disc-ocr")
    out = _run_search("提取扫描图片文字", ctx)
    lines = [ln for ln in out.splitlines() if ln.startswith("- ")]
    assert lines
    assert lines[0].startswith("- ocr_document [read_only]:")
    assert "ocr_document" in ctx.unlocked_tools


def test_search_tools_respects_top_k_and_exact_match_priority():
    ctx = AgentContext(task_name="disc-exact")
    out = _run_search("read_file", ctx)
    lines = [ln for ln in out.splitlines() if ln.startswith("- ")]
    assert 1 <= len(lines) <= 8
    assert lines[0].startswith("- read_file [read_only]:")


def test_search_tools_filters_disabled_tool_groups(monkeypatch):
    monkeypatch.setattr(config_mod, "disabled_tool_names", lambda: frozenset({"generate_chart"}))
    ctx = AgentContext(task_name="disc-disabled")
    out = _run_search("generate_chart", ctx)
    assert "generate_chart" not in ctx.unlocked_tools
    assert "- generate_chart " not in out


def test_search_tools_readonly_excludes_write_tools():
    ctx = AgentContext(task_name="disc-ro", execution_mode="readonly")
    out = _run_search("excel", ctx)
    assert "read_xlsx [read_only]" in out
    assert "write_xlsx" not in out
    assert "write_xlsx" not in ctx.unlocked_tools

    notify_out = _run_search("通知", ctx)
    assert "notify" not in notify_out
    assert "notify" not in ctx.unlocked_tools


def test_search_tools_hints_enabled_mcp_cached_tools_only(monkeypatch):
    fake_servers = [
        SimpleNamespace(
            name="jira_live",
            enabled=True,
            cached_tools=({"name": "search_issues", "description": "Search Jira issues by JQL"},),
        ),
        SimpleNamespace(
            name="jira_off",
            enabled=False,
            cached_tools=({"name": "search_issues", "description": "Disabled Jira server"},),
        ),
    ]
    monkeypatch.setattr(mcp_mod, "list_mcp_servers", lambda: fake_servers)

    ctx = AgentContext(task_name="disc-mcp", execution_mode="standard")
    out = _run_search("jira jql", ctx)
    assert "jira_live/search_issues" in out
    assert "jira_off/search_issues" not in out
    assert "call_mcp_tool" in ctx.unlocked_tools

    ro_ctx = AgentContext(task_name="disc-mcp-ro", execution_mode="readonly")
    ro_out = _run_search("jira jql", ro_ctx)
    assert "jira_live/search_issues" not in ro_out
    assert "call_mcp_tool" not in ro_ctx.unlocked_tools


def test_rrf_fusion_boosts_overlapping_candidates():
    a = {"name": "tool_a"}
    b = {"name": "tool_b"}
    c = {"name": "tool_c"}
    fused = _fuse_rankings_rrf([a, b], [b, c])
    assert [item["name"] for item in fused] == ["tool_b", "tool_a", "tool_c"]


def test_search_tools_embedding_disabled_makes_no_request(monkeypatch):
    monkeypatch.delenv("TOOL_EMBEDDING_MODEL", raising=False)
    called = False

    def _boom(*_args, **_kwargs):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(cap_mod, "_request_embeddings", _boom)
    ctx = AgentContext(task_name="disc-no-emb")
    out = _run_search("ocr", ctx)
    assert "ocr_document" in out
    assert not called


def test_search_tools_hybrid_vector_cache_and_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(config_mod, "DATA_DIR", tmp_path)
    monkeypatch.setenv("TOOL_EMBEDDING_MODEL", "fake-embed")
    monkeypatch.setenv("TOOL_EMBEDDING_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("TOOL_EMBEDDING_API_KEY", "sk-never-cached")

    call_sizes: list[int] = []

    def _fake_embeddings(texts: list[str], **_kwargs):
        call_sizes.append(len(texts))
        out = []
        for txt in texts:
            if "ocr_document" in txt or "把照片里的汉字抠出来" in txt:
                out.append([1.0, 0.0])
            else:
                out.append([0.0, 1.0])
        return out

    monkeypatch.setattr(cap_mod, "_request_embeddings", _fake_embeddings)

    ctx1 = AgentContext(task_name="disc-vec-1")
    out1 = _run_search("把照片里的汉字抠出来", ctx1)
    assert "ocr_document [read_only]" in out1
    assert "ocr_document" in ctx1.unlocked_tools
    assert len(call_sizes) == 2
    assert call_sizes[0] > 1 and call_sizes[1] == 1

    cache_file = tmp_path / "tool_embeddings_cache.json"
    assert cache_file.is_file()
    assert "sk-never-cached" not in cache_file.read_text(encoding="utf-8")

    # 第二次调用应直接命中磁盘缓存，仅对 query 请求一次向量
    call_sizes.clear()
    ctx2 = AgentContext(task_name="disc-vec-2")
    out2 = _run_search("把照片里的汉字抠出来", ctx2)
    assert "ocr_document [read_only]" in out2
    assert call_sizes == [1]

    # 接口异常时静默降级为纯 BM25，不抛错
    monkeypatch.setattr(cap_mod, "_request_embeddings", lambda *_a, **_kw: None)
    ctx3 = AgentContext(task_name="disc-vec-fallback")
    out3 = _run_search("excel", ctx3)
    assert "read_xlsx [read_only]" in out3


def test_tool_discovery_offline_eval_baseline():
    from evals.run_tool_discovery_eval import run_eval

    report = run_eval()
    assert report["total_cases"] >= 30
    assert report["hit_at_3"] >= 0.90, f"missed={report['missed_or_low_rank']}"
    assert report["hit_at_8"] >= 0.95
    assert report["avg_unlocked_schema_chars"] < 5000


def test_search_tools_top_5_and_read_intent_demotes_write_tools():
    ctx = AgentContext(task_name="disc-read-intent")
    out = _run_search("提取扫描图片文字", ctx)
    lines = [ln for ln in out.splitlines() if ln.startswith("- ")]
    assert 1 <= len(lines) <= 5
    assert lines[0].startswith("- ocr_document [read_only]:")
    assert all("[workspace_write]" not in ln for ln in lines)

    write_ctx = AgentContext(task_name="disc-write-intent")
    write_out = _run_search("生成 Excel 汇总表", write_ctx)
    assert "write_xlsx [workspace_write]" in write_out


def test_workspaces_check_endpoint(tmp_path):
    from fastapi.testclient import TestClient
    from runtime import server as server_mod

    existing = tmp_path / "alive"
    existing.mkdir()
    missing = tmp_path / "gone"

    client = TestClient(server_mod.app)
    resp = client.post("/workspaces/check", json={"paths": [str(existing), str(missing), str(existing)]})
    assert resp.status_code == 200
    data = resp.json()["exists"]
    assert data == {str(existing): True, str(missing): False}


def test_search_tools_records_discovery_log():
    ctx = AgentContext(task_name="disc-log")
    _run_search("ocr", ctx)
    assert len(ctx.tool_discovery_log) == 1
    entry = ctx.tool_discovery_log[0]
    assert entry["query"] == "ocr"
    assert "ocr_document" in entry["matched"]
    assert "ocr_document" in entry["unlocked"]

    for i in range(25):
        _run_search(f"not_found_{i}", ctx)
    assert len(ctx.tool_discovery_log) == 20


def test_runtime_embedding_settings_and_check_endpoint(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import agent.config as cfg_mod
    import runtime.server as server_mod
    from agent.tools import capabilities as cap_mod

    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "APP_HOME", tmp_path)
    monkeypatch.setattr(server_mod, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda *a, **k: None)
    for k in ("TOOL_EMBEDDING_MODEL", "TOOL_EMBEDDING_BASE_URL", "TOOL_EMBEDDING_API_KEY"):
        monkeypatch.delenv(k, raising=False)

    monkeypatch.setattr(cap_mod, "_request_embeddings", lambda texts, **_kw: [[0.1, 0.2, 0.3] for _ in texts])

    with TestClient(server_mod.app) as client:
        monkeypatch.setattr(server_mod.app.state, "desktop_access", None, raising=False)
        r = client.put("/settings/runtime", json={
            "tool_embedding_model": "bge-m3",
            "tool_embedding_base_url": "http://127.0.0.1:11434/v1",
            "tool_embedding_api_key": "sk-secret-embed",
        })
        assert r.status_code == 200
        data = r.json()
        assert data["tool_embedding_model"] == "bge-m3"
        assert data["tool_embedding_base_url"] == "http://127.0.0.1:11434/v1"
        assert data["tool_embedding_api_key_set"] is True
        assert "sk-secret-embed" not in str(data)

        bad_url = client.put("/settings/runtime", json={"tool_embedding_base_url": "ftp://invalid"})
        assert bad_url.status_code == 422

        chk = client.post("/settings/embedding/check", json={"tool_embedding_model": "bge-m3"})
        assert chk.status_code == 200
        assert chk.json() == {"ok": True, "dim": 3, "model": "bge-m3", "error": ""}
