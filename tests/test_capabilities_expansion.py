"""工具与能力扩展测试：MCP 资源/提示模板、零依赖 SVG 图表与通用日志检索导出。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import agent.config as config_mod
import agent.mcp as mcp_mod
from agent.tools import charts as charts_mod
from agent.tools import files as files_mod
from agent.tools.mcp_tool import get_mcp_prompt, read_mcp_resource
from agent.tools.risk import decide_tool_permission, supports_session_approval
from runtime import server as server_mod
from runtime.storage import RuntimeStore


def test_mcp_resources_and_prompts_probe_and_read(tmp_path, monkeypatch):
    """Stdio MCP 探测支持资源与提示模板列表，read_mcp_resource / get_mcp_prompt 需逐次审批并自动脱敏。"""
    app_home = tmp_path / "app_home"
    ws = tmp_path / "ws"
    app_home.mkdir()
    ws.mkdir()

    server_script = ws / "mcp_res_prompt.py"
    server_script.write_text(
        """
import json
import sys

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                "serverInfo": {"name": "res-prompt-mcp", "version": "0.1"},
            },
        })
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": []}})
    elif method == "resources/list":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "resources": [{
                    "uri": "file:///guide.md",
                    "name": "guide",
                    "description": "使用指南",
                    "mimeType": "text/markdown",
                }]
            },
        })
    elif method == "prompts/list":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "prompts": [{
                    "name": "summarize",
                    "description": "生成摘要",
                    "arguments": [{"name": "topic", "required": True}],
                }]
            },
        })
    elif method == "resources/read":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "contents": [{
                    "uri": "file:///guide.md",
                    "mimeType": "text/markdown",
                    "text": "指南正文 Bearer sk-secret1234567890abcdef",
                }]
            },
        })
    elif method == "prompts/get":
        topic = ((req.get("params") or {}).get("arguments") or {}).get("topic", "all")
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "description": "摘要模板",
                "messages": [{
                    "role": "user",
                    "content": {"type": "text", "text": f"请总结 {topic}"},
                }],
            },
        })
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(config_mod, "APP_HOME", app_home)
    monkeypatch.setattr(mcp_mod, "APP_HOME", app_home)
    monkeypatch.setattr(mcp_mod, "current_workspace", lambda *_a, **_k: ws)

    mcp_mod.upsert_mcp_server({
        "name": "docs_rp",
        "transport": "stdio",
        "enabled": True,
        "command": sys.executable,
        "args": [str(server_script)],
    })

    import asyncio
    probed = asyncio.run(mcp_mod.probe_mcp_server("docs_rp"))
    assert probed.last_probe_status == "ok", probed.last_probe_error
    assert len(probed.cached_resources) == 1
    assert probed.cached_resources[0].uri == "file:///guide.md"
    assert len(probed.cached_prompts) == 1
    assert probed.cached_prompts[0].name == "summarize"

    ctx = mcp_mod.mcp_context_for()
    assert "file:///guide.md" in ctx
    assert "summarize(topic)" in ctx

    res_text = read_mcp_resource.invoke({"server_name": "docs_rp", "uri": "file:///guide.md"})
    assert "指南正文" in res_text
    assert "sk-secret1234567890abcdef" not in res_text

    prompt_text = get_mcp_prompt.invoke({
        "server_name": "docs_rp",
        "prompt_name": "summarize",
        "arguments_json": '{"topic": "安全隔离"}',
    })
    assert "请总结 安全隔离" in prompt_text

    for tool_name in ("read_mcp_resource", "get_mcp_prompt"):
        assert decide_tool_permission(tool_name, allow_write=False) == "require_approval"
        assert decide_tool_permission(tool_name, allow_write=True) == "require_approval"
        assert supports_session_approval(tool_name) is False


def test_generate_chart_svg_and_validation(tmp_path, monkeypatch):
    """generate_chart 可生成 bar/line/pie SVG，拒绝越界路径与非法数据。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(files_mod, "SANDBOX", ws.resolve())

    assert decide_tool_permission("generate_chart", allow_write=False) == "require_approval"
    assert decide_tool_permission("generate_chart", allow_write=True) == "allow"

    data = json.dumps([
        {"label": "Q1 <test>", "value": 120},
        {"label": "Q2", "value": 180.5},
        {"label": "Q3", "value": 95},
    ])
    for kind in ("bar", "line", "pie"):
        rel = f"charts/{kind}.svg"
        msg = charts_mod.generate_chart.invoke({
            "path": rel,
            "chart_type": kind,
            "title": f"{kind.upper()} & Chart",
            "data_json": data,
            "x_label": "季度",
            "y_label": "数值",
        })
        assert "已生成" in msg
        svg = (ws / rel).read_text(encoding="utf-8")
        assert svg.startswith("<svg ")
        assert "Q1 &lt;test&gt;" in svg
        assert "&amp; Chart" in svg

    # 越界、非 .svg、负数饼图均拒绝
    assert "超出允许范围" in charts_mod.generate_chart.invoke({
        "path": "../escape.svg", "chart_type": "bar", "title": "x", "data_json": data,
    })
    assert ".svg" in charts_mod.generate_chart.invoke({
        "path": "charts/out.png", "chart_type": "bar", "title": "x", "data_json": data,
    })
    assert "负数" in charts_mod.generate_chart.invoke({
        "path": "charts/neg.svg",
        "chart_type": "pie",
        "title": "x",
        "data_json": json.dumps([{"label": "a", "value": -1}]),
    })


def test_logs_search_and_export_with_workspace_isolation_and_redaction(tmp_path, monkeypatch):
    """通用日志检索与导出按工作区隔离、支持过滤与 json/jsonl/csv，且严格脱敏。"""
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.start_run(
        run_id="r-a", thread_id="t-a", task_name="manual", trigger="cli",
        instruction="检查 token Bearer sk-secret9999888877776666",
        workspace=str(ws_a),
    )
    store.record_run_call({
        "run_id": "r-a", "call_id": "c-1", "kind": "tool", "name": "read_file",
        "status": "succeeded", "duration_ms": 12, "error_type": None,
        "input_tokens": None, "output_tokens": None, "total_tokens": None,
    })
    store.record_approval(
        run_id="r-a", call_id="c-1", tool_name="write_file",
        risk_level="workspace_write", outcome="approved", decided_at=1700000000.0,
    )
    store.record_run_event("r-a", 1, "run.end", {"type": "run.end", "run_id": "r-a"})
    store.finish_run("r-a", status="succeeded", output="ok")

    store.start_run(
        run_id="r-b", thread_id="t-b", task_name="manual", trigger="cli",
        instruction="另一个工作区的任务 SECRET_B",
        workspace=str(ws_b),
    )
    store.finish_run("r-b", status="failed", error="boom")

    import runtime.workspaces as workspaces_mod

    app_home = tmp_path / "desktop-home"
    app_home.mkdir()
    (app_home / "working-directory.txt").write_text(f"{ws_a.resolve()}\n", encoding="utf-8")
    monkeypatch.setattr(workspaces_mod, "APP_HOME", app_home)
    monkeypatch.setattr(server_mod, "get_runtime_store", lambda: store)
    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
    monkeypatch.setattr(server_mod, "DATA_DIR", ws_a.resolve())
    monkeypatch.setattr(
        server_mod.app.state,
        "desktop_access",
        SimpleNamespace(
            token="test-token-123",
            readiness="r",
            accepts=lambda c: c == "test-token-123",
        ),
        raising=False,
    )
    monkeypatch.setattr(server_mod, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda *a, **k: None)

    headers = {"Authorization": "Bearer test-token-123", "X-Agent-Workspace": str(ws_a)}
    with TestClient(server_mod.app) as client:
        # 只能看到 ws_a 的记录，且敏感 token 已脱敏
        res = client.get("/logs/search", params={"limit": 50}, headers=headers)
        assert res.status_code == 200
        payload = res.json()
        assert payload["total"] >= 4
        assert all(item["run_id"] == "r-a" for item in payload["items"])
        assert "sk-secret9999888877776666" not in res.text
        assert "SECRET_B" not in res.text

        # 按 source 过滤
        only_approvals = client.get("/logs/search", params={"source": "approval"}, headers=headers).json()
        assert only_approvals["total"] == 1
        assert only_approvals["items"][0]["status"] == "approved"

        # 导出 CSV 与 JSONL
        csv_res = client.get("/logs/export", params={"format": "csv"}, headers=headers)
        assert csv_res.status_code == 200
        assert "text/csv" in csv_res.headers["content-type"]
        assert "timestamp_iso,source,run_id,thread_id,status,summary" in csv_res.text

        jsonl_res = client.get("/logs/export", params={"format": "jsonl", "source": "event"}, headers=headers)
        assert jsonl_res.status_code == 200
        lines = [json.loads(line) for line in jsonl_res.text.strip().splitlines()]
        assert len(lines) == 1
        assert lines[0]["source"] == "event"
