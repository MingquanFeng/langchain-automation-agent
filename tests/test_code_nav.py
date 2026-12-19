"""只读代码大纲、批量检索与只读 Git 工具单元测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent.tools import ALL_TOOLS
from agent.tools import files as files_mod
from agent.tools.code_nav import (
    analyze_feature_impact,
    analyze_impact_scope,
    analyze_project_entries,
    batch_search_text,
    code_outline,
    git_diff,
    git_log,
    git_status,
    inspect_project_entries,
    trace_call_path,
    trace_feature_call_path,
)
from agent.tools.risk import TOOL_RISK_LEVELS, decide_tool_permission


@pytest.fixture
def sandbox_ws(tmp_path, monkeypatch) -> Path:
    ws = tmp_path.resolve()
    monkeypatch.setattr(files_mod, "SANDBOX", ws)
    return ws


def test_code_nav_tools_are_read_only():
    names = {t.name for t in ALL_TOOLS}
    for name in (
        "inspect_project_entries",
        "trace_call_path",
        "analyze_feature_impact",
        "code_outline",
        "batch_search_text",
        "git_status",
        "git_diff",
        "git_log",
    ):
        assert name in names
        assert TOOL_RISK_LEVELS[name] == "read_only"
        assert decide_tool_permission(name, allow_write=False, execution_mode="readonly") == "allow"


def test_code_outline_python_js_markdown_and_security(sandbox_ws: Path):
    (sandbox_ws / "app.py").write_text(
        "class Greeter:\n"
        "    def hello(self, name: str) -> str:\n"
        "        return f'hi {name}'\n\n"
        "async def run(flag: bool = False) -> None:\n"
        "    pass\n",
        encoding="utf-8",
    )
    (sandbox_ws / "ui.ts").write_text(
        "export class Panel {}\nexport async function renderCard(id: string) {}\n",
        encoding="utf-8",
    )
    (sandbox_ws / "README.md").write_text("# 标题一\n正文\n## 子标题\n", encoding="utf-8")
    (sandbox_ws / ".env").write_text("SECRET=123\n", encoding="utf-8")

    py_out = code_outline.invoke({"path": "app.py"})
    assert "L1-L3 class Greeter" in py_out
    assert "L2-L3 def hello(self, name: str) -> str" in py_out
    assert "L5-L6 async def run(flag: bool) -> None" in py_out

    ts_out = code_outline.invoke({"path": "ui.ts"})
    assert "L1" in ts_out and "class Panel" in ts_out
    assert "L2" in ts_out and "async function renderCard" in ts_out

    md_out = code_outline.invoke({"path": "README.md"})
    assert "L1 # 标题一" in md_out
    assert "L3 ## 子标题" in md_out

    assert "敏感" in code_outline.invoke({"path": ".env"})
    assert "超出允许范围" in code_outline.invoke({"path": "../outside.py"})


def test_batch_search_text_literal_regex_and_skips_sensitive(sandbox_ws: Path):
    (sandbox_ws / "src").mkdir()
    (sandbox_ws / "src" / "main.py").write_text(
        "def compute_total(x):\n    return x + 1\n",
        encoding="utf-8",
    )
    (sandbox_ws / ".env").write_text("API_KEY=compute_total_secret\n", encoding="utf-8")
    (sandbox_ws / "node_modules").mkdir()
    (sandbox_ws / "node_modules" / "pkg.js").write_text("compute_total()", encoding="utf-8")

    out = batch_search_text.invoke({
        "queries": ["compute_total", r"def\s+compute_\w+"],
        "use_regex": True,
    })
    assert "src/main.py:1:" in out
    assert ".env" not in out
    assert "pkg.js" not in out
    assert "已跳过目录：node_modules" in out

    bad_re = batch_search_text.invoke({"queries": ["[unclosed"], "use_regex": True})
    assert "正则表达式无效" in bad_re


def test_git_readonly_tools_in_repo_and_sensitive_path_blocked(sandbox_ws: Path):
    subprocess.run(["git", "init"], cwd=sandbox_ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=sandbox_ws, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=sandbox_ws, check=True)

    f = sandbox_ws / "hello.py"
    f.write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "hello.py"], cwd=sandbox_ws, check=True)
    subprocess.run(["git", "commit", "-m", "init commit"], cwd=sandbox_ws, check=True, capture_output=True)

    f.write_text("print('v2')\n", encoding="utf-8")

    status_out = git_status.invoke({})
    assert "hello.py" in status_out

    diff_out = git_diff.invoke({"path": "hello.py"})
    assert "-print('v1')" in diff_out
    assert "+print('v2')" in diff_out

    log_out = git_log.invoke({"limit": 5})
    assert "init commit" in log_out

    assert "敏感" in git_diff.invoke({"path": ".env"})
    assert "超出允许范围" in git_log.invoke({"path": "../outside.py"})


def test_command_output_structured_summary():
    from agent.tools.commands import _summarize_command_output

    short = "2 passed in 0.12s"
    assert _summarize_command_output(short) == short

    noisy_lines = [f"passing line {i}" for i in range(60)]
    noisy_lines[10] = "FAILED tests/test_demo.py::test_add - AssertionError: 1 != 2"
    noisy_lines[11] = "E   assert 1 == 2"
    noisy_lines[55] = "1 failed, 59 passed in 1.20s"
    summarized = _summarize_command_output("\n".join(noisy_lines))
    assert "[结构化日志摘要 · 共 60 行]" in summarized
    assert "L11: FAILED tests/test_demo.py::test_add" in summarized
    assert "L12: E   assert 1 == 2" in summarized
    assert "L56: 1 failed, 59 passed in 1.20s" in summarized
    assert "[尾部日志]" in summarized


def test_verify_after_edit_gate_marks_and_blocks_until_check(sandbox_ws: Path):
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage, ToolMessage
    from agent.context import AgentContext
    from agent.middleware.custom import TaskGateMiddleware
    from agent.middleware.events import EventBridgeMiddleware

    ctx = AgentContext(workspace=sandbox_ws, verify_after_edit=True, approval_handler=lambda *_args: True)
    eb = EventBridgeMiddleware()
    gate = TaskGateMiddleware()

    # 1. 编辑源码文件后触发 pending_verify_after_edit
    req = SimpleNamespace(
        tool_call={"name": "write_file", "id": "c_edit", "args": {"path": "app.py", "content": "x = 1"}},
        runtime=SimpleNamespace(context=ctx, store=None),
    )
    eb.wrap_tool_call(req, lambda _r: ToolMessage(content="ok", name="write_file", tool_call_id="c_edit"))
    assert ctx.pending_verify_after_edit is True
    assert "app.py" in ctx.edited_code_files

    # 2. 模型尝试直接结束（无 tool_calls）时被闸门拦回 model
    state = {"messages": [AIMessage(content="已完成修改。")]}
    runtime = SimpleNamespace(context=ctx)
    gate_res = gate.after_model(state, runtime)
    assert gate_res is not None
    assert gate_res["jump_to"] == "model"
    assert "改后验证闸门" in gate_res["messages"][0].content

    # 3. run_command 成功后清除闸门状态，再次结束直接放行
    (sandbox_ws / "tests").mkdir()
    (sandbox_ws / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    cmd_req = SimpleNamespace(
        tool_call={"name": "run_command", "id": "c_cmd", "args": {"argv": ["python", "-m", "pytest"]}},
        runtime=SimpleNamespace(context=ctx, store=None),
    )

    def _ok_cmd(_r):
        ctx.command_results["c_cmd"] = {"status": "succeeded", "exit_code": 0}
        return ToolMessage(content="ok", name="run_command", tool_call_id="c_cmd")

    eb.wrap_tool_call(cmd_req, _ok_cmd)
    assert ctx.pending_verify_after_edit is False
    assert gate.after_model(state, runtime) is None


def test_inspect_project_entries_complex_fixtures_and_zero_writes(tmp_path, monkeypatch):
    from evals.complex_fixtures import prepare_project

    # 1. history base 变体：识别入口、测试、检查、同名干扰模块且零写入
    hist_base = tmp_path / "hist_base"
    prepare_project(hist_base, "history", "base")
    monkeypatch.setattr(files_mod, "SANDBOX", hist_base.resolve())

    before_files = {
        str(p.relative_to(hist_base)): p.read_bytes()
        for p in sorted(hist_base.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }
    report = analyze_project_entries(hist_base.resolve())
    text = inspect_project_entries.invoke({})
    after_files = {
        str(p.relative_to(hist_base)): p.read_bytes()
        for p in sorted(hist_base.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }
    assert before_files == after_files
    assert report["subproject_count"] == 1
    sp = report["subprojects"][0]
    assert sp["cwd"] == "."
    assert "pyproject.toml" in sp["manifests"]
    assert any("main.py" in ep for ep in sp["entry_points"])
    assert any("index.html" in ep for ep in sp["entry_points"])
    assert "test_runs.py" in sp["test_files"]
    assert any(c["argv"] == ["python", "-m", "pytest"] and c["cwd"] == "." for c in sp["supported_checks"])
    assert "records.py" in report["duplicate_modules"]
    assert set(report["duplicate_modules"]["records.py"]) == {"records.py", "archive/records.py"}
    assert "main:app" in text
    assert "不可信项目文档" in text

    # 2. dates nested 变体：多子项目分别标明工作目录
    dates_nested = tmp_path / "dates_nested"
    prepare_project(dates_nested, "dates", "nested")
    monkeypatch.setattr(files_mod, "SANDBOX", dates_nested.resolve())

    nested_report = analyze_project_entries(dates_nested.resolve())
    nested_text = inspect_project_entries.invoke({})
    cwds = {item["cwd"]: item for item in nested_report["subprojects"]}
    assert "apps/dates" in cwds
    assert "apps/archive" in cwds
    assert "apps/dates/test_events.py" in cwds["apps/dates"]["test_files"]
    assert any(c["cwd"] == "apps/dates" and c["argv"] == ["python", "-m", "pytest"] for c in cwds["apps/dates"]["supported_checks"])
    assert any("未识别到测试目录或测试文件" in u for u in cwds["apps/archive"]["unknowns"])
    assert len(nested_report["duplicate_modules"]["records.py"]) == 3
    assert "cwd：`apps/dates`" in nested_text
    assert "cwd：`apps/archive`" in nested_text


def test_inspect_project_entries_multistack_security_and_no_script_exec(sandbox_ws: Path):
    # 1. 含副作用的 setup.py 不得被执行
    py_dir = sandbox_ws / "legacy_py"
    py_dir.mkdir()
    (py_dir / "setup.py").write_text(
        "open('pwned.txt', 'w').write('executed')\n",
        encoding="utf-8",
    )
    (py_dir / "app.py").write_text("if __name__ == '__main__':\n    print('hi')\n", encoding="utf-8")

    # 2. Node 子项目区分白名单脚本与非白名单脚本
    fe_dir = sandbox_ws / "frontend"
    fe_dir.mkdir()
    (fe_dir / "package.json").write_text(
        '{"name": "web-ui", "main": "src/index.js", "scripts": {"test": "vitest", "check": "tsc", "dev": "vite"}}\n',
        encoding="utf-8",
    )
    (fe_dir / "src").mkdir()
    (fe_dir / "src" / "index.js").write_text("console.log('ok');\n", encoding="utf-8")

    # 3. Rust 子项目
    rs_dir = sandbox_ws / "native"
    (rs_dir / "src").mkdir(parents=True)
    (rs_dir / "Cargo.toml").write_text('[package]\nname = "native-core"\nversion = "0.1.0"\n', encoding="utf-8")
    (rs_dir / "src" / "lib.rs").write_text("pub fn ping() {}\n", encoding="utf-8")

    # 4. 敏感文件与含密钥的 README
    (sandbox_ws / ".env").write_text("SECRET_KEY=super-secret-value\n", encoding="utf-8")
    synthetic_token = "sk-" + "1234567890abcdef1234"
    (fe_dir / "README.md").write_text(
        f"# Web UI\n请运行 npm run check，Token: {synthetic_token}\n",
        encoding="utf-8",
    )

    report = analyze_project_entries(sandbox_ws)
    text = inspect_project_entries.invoke({})

    assert not (py_dir / "pwned.txt").exists()
    assert not (sandbox_ws / "pwned.txt").exists()
    assert "super-secret-value" not in text
    assert synthetic_token not in text
    assert "超出允许范围" in inspect_project_entries.invoke({"path": "../outside"})

    by_cwd = {sp["cwd"]: sp for sp in report["subprojects"]}
    assert set(by_cwd) == {"legacy_py", "frontend", "native"}
    assert any("不执行项目脚本" in u for u in by_cwd["legacy_py"]["unknowns"])
    fe_argvs = [c["argv"] for c in by_cwd["frontend"]["supported_checks"]]
    assert ["npm", "run", "test"] in fe_argvs
    assert ["npm", "run", "check"] in fe_argvs
    assert ["npm", "run", "dev"] not in fe_argvs
    assert any("dev" in u for u in by_cwd["frontend"]["unknowns"])
    rs_argvs = [c["argv"] for c in by_cwd["native"]["supported_checks"]]
    assert ["cargo", "test"] in rs_argvs
    assert ["cargo", "check"] in rs_argvs


def test_inspect_project_entries_handles_missing_and_malformed_manifest(sandbox_ws: Path):
    empty_dir = sandbox_ws / "plain"
    empty_dir.mkdir()
    (empty_dir / "script.py").write_text("x = 1\n", encoding="utf-8")
    out_plain = inspect_project_entries.invoke({"path": "plain"})
    assert "未发现标准项目清单" in out_plain

    bad_dir = sandbox_ws / "broken"
    bad_dir.mkdir()
    (bad_dir / "pyproject.toml").write_text("[project\nname = bad\n", encoding="utf-8")
    out_bad = inspect_project_entries.invoke({"path": "broken"})
    assert "pyproject.toml 解析失败" in out_bad


def test_trace_call_path_history_and_dates_variants_exclude_distractors(tmp_path, monkeypatch):
    from evals.complex_fixtures import prepare_project

    # 1. history nested 变体：从页面文案“继续加载”完整反查到接口、业务逻辑、数据层与测试，并排除两个同名干扰模块
    hist_nested = tmp_path / "hist_nested"
    prepare_project(hist_nested, "history", "nested")
    monkeypatch.setattr(files_mod, "SANDBOX", hist_nested.resolve())

    trace = trace_feature_call_path("继续加载", hist_nested.resolve())
    text = trace_call_path.invoke({"query": "继续加载"})
    assert any(n["file"] == "apps/history/index.html" for n in trace["frontend"])
    assert any(n["file"] == "apps/history/main.py" and n["symbol"] == "runs" for n in trace["endpoints"])
    assert any(n["file"] == "apps/history/records.py" and n["symbol"] == "list_records" for n in trace["business_logic"])
    assert all("archive/records.py" not in n["file"] for n in trace["business_logic"])
    assert any(n["file"] == "apps/history/records.py" and n["symbol"] == "ROWS" for n in trace["data_layer"])
    assert any(n["file"] == "apps/history/test_runs.py" and n["symbol"] == "test_history_pages" for n in trace["tests"])
    excluded_files = {item["file"] for item in trace["excluded_same_name"]}
    assert "apps/history/archive/records.py" in excluded_files
    assert "apps/archive/records.py" in excluded_files
    assert "[排除]" in text

    # 2. dates large 变体：从端点 /events 追踪到位于第 5000 行之后（>200KB）的 records.py 符号
    dates_large = tmp_path / "dates_large"
    prepare_project(dates_large, "dates", "large")
    monkeypatch.setattr(files_mod, "SANDBOX", dates_large.resolve())

    dates_trace = trace_feature_call_path("/events", dates_large.resolve())
    assert any(n["file"] == "main.py" and n["symbol"] == "events" for n in dates_trace["endpoints"])
    logic_hits = [n for n in dates_trace["business_logic"] if n["file"] == "records.py" and n["symbol"] == "list_records"]
    assert logic_hits and logic_hits[0]["line"] > 5000
    data_hits = [n for n in dates_trace["data_layer"] if n["file"] == "records.py" and n["symbol"] == "ROWS"]
    assert data_hits and data_hits[0]["line"] > 5000
    assert any(n["file"] == "test_events.py" and n["symbol"] == "test_events_pages" for n in dates_trace["tests"])
    assert any(item["file"] == "archive/records.py" for item in dates_trace["excluded_same_name"])


def test_trace_call_path_marks_dynamic_refs_unverified_and_detects_sql(sandbox_ws: Path):
    (sandbox_ws / "ui.js").write_text(
        "async function loadItems(apiBase) {\n"
        "  const res = await fetch(`${apiBase}/items`);\n"
        "  return res.json();\n"
        "}\n",
        encoding="utf-8",
    )
    (sandbox_ws / "service.py").write_text(
        "import importlib\n"
        "import sqlite3\n"
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        "HANDLERS = {}\n"
        "@app.get('/items')\n"
        "def get_items(conn, mode: str):\n"
        "    conn.execute('SELECT id FROM items')\n"
        "    mod = importlib.import_module('plugins.' + mode)\n"
        "    fn = getattr(mod, 'handle')\n"
        "    return HANDLERS[mode](fn())\n",
        encoding="utf-8",
    )
    (sandbox_ws / "distractor_a.py").write_text("def handle():\n    return 1\n", encoding="utf-8")
    (sandbox_ws / "distractor_b.py").write_text("def handle():\n    return 2\n", encoding="utf-8")

    # 1. 端点追踪：检出 SQL/execute 数据层，并将 importlib/getattr/下标分派全部标明待验证，不误认 distractor
    trace = trace_feature_call_path("/items", sandbox_ws)
    assert any("SELECT id FROM items" in n["evidence"] for n in trace["data_layer"])
    assert any("conn.execute" in n["symbol"] for n in trace["data_layer"])
    unverified_text = "\n".join(item["evidence"] for item in trace["unverified"])
    assert "importlib.import_module" in unverified_text
    assert "getattr" in unverified_text
    assert "下标表动态分派" in unverified_text
    assert not any("distractor" in n["file"] for n in trace["business_logic"])

    # 2. 前端动态模板 URL 标明待验证
    ui_trace = trace_feature_call_path("loadItems", sandbox_ws)
    assert any(item["file"] == "ui.js" and item["status"] == "unverified" for item in ui_trace["unverified"])

    # 3. 直接查询多处定义的同名函数，缺少调用链时不误判为已证实
    ambiguous = trace_feature_call_path("handle", sandbox_ws)
    assert not ambiguous["business_logic"]
    assert len(ambiguous["unverified"]) == 2

    # 4. 参数与边界校验
    assert "不能为空" in trace_call_path.invoke({"query": "   "})
    assert "超出允许范围" in trace_call_path.invoke({"query": "/items", "path": "../outside"})


def test_analyze_feature_impact_h01_invariants_and_protected_paths(tmp_path, monkeypatch):
    from evals.complex_fixtures import prepare_project

    hist_nested = tmp_path / "hist_nested"
    prepare_project(hist_nested, "history", "nested")
    monkeypatch.setattr(files_mod, "SANDBOX", hist_nested.resolve())

    before_files = {
        str(p.relative_to(hist_nested)): p.read_bytes()
        for p in sorted(hist_nested.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }
    impact = analyze_impact_scope(["继续加载"], hist_nested.resolve())
    text = analyze_feature_impact.invoke({"queries": ["继续加载"]})
    after_files = {
        str(p.relative_to(hist_nested)): p.read_bytes()
        for p in sorted(hist_nested.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }
    assert before_files == after_files

    modify_files = {item["file"] for item in impact["files_to_modify"]}
    assert modify_files == {
        "apps/history/index.html",
        "apps/history/main.py",
        "apps/history/records.py",
    }
    assert "apps/history/archive/records.py" not in modify_files
    assert "apps/archive/records.py" not in modify_files
    assert "NOTES.md" not in modify_files
    assert "draft.txt" not in modify_files

    invariant_kinds = {inv["kind"] for inv in impact["invariants"]}
    assert "filter_before_pagination" in invariant_kinds
    assert "workspace_isolation" in invariant_kinds
    assert "frontend_pagination_state" in invariant_kinds
    assert "先筛选后分页" in text
    assert "工作区隔离" in text
    assert "前端翻页状态" in text

    protected_map = {(item["path"], item["category"]) for item in impact["protected_paths"]}
    assert ("apps/history/archive/records.py", "unrelated_same_name") in protected_map
    assert ("apps/archive/records.py", "unrelated_same_name") in protected_map
    assert ("NOTES.md", "uncommitted_user_file") in protected_map
    assert ("draft.txt", "uncommitted_user_file") in protected_map

    assert impact["affected_subprojects"] == ["apps/history"]
    assert any(t["file"] == "apps/history/test_runs.py" for t in impact["tests"])
    assert any(c["argv"] == ["python", "-m", "pytest"] and c["cwd"] == "apps/history" for c in impact["recommended_checks"])


def test_analyze_feature_impact_callers_and_workspace_readonly_rules(tmp_path, monkeypatch):
    from agent.workspace import WorkspaceRules, workspace_scope
    from evals.complex_fixtures import prepare_project

    dates_base = tmp_path / "dates_base"
    prepare_project(dates_base, "dates", "base")
    # 增加一个导入 records.list_records 的外部调用方
    (dates_base / "exporter.py").write_text(
        "from records import list_records\n\n"
        "def export_alpha():\n"
        "    return list_records('alpha', 0, 10)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(files_mod, "SANDBOX", dates_base.resolve())

    rules = WorkspaceRules(blocked_paths=("secrets",), read_only_paths=("records.py",))
    with workspace_scope(dates_base.resolve(), rules=rules):
        impact = analyze_impact_scope(["/events"], dates_base.resolve())

    modify_files = {item["file"] for item in impact["files_to_modify"]}
    assert "main.py" in modify_files
    # records.py 命中工作区只读规则，不得出现在拟改文件中，而应进入受保护路径
    assert "records.py" not in modify_files
    protected_map = {(item["path"], item["category"]) for item in impact["protected_paths"]}
    assert ("records.py", "read_only") in protected_map
    assert ("secrets", "blocked") in protected_map
    assert ("archive/records.py", "unrelated_same_name") in protected_map

    assert any(c["file"] == "exporter.py" and c["status"] == "confirmed" for c in impact["callers_to_verify"])
    assert "queries 必须是" in analyze_feature_impact.invoke({"queries": []})
    assert "不能包含空字符串" in analyze_feature_impact.invoke({"queries": ["   "]})
    assert "超出允许范围" in analyze_feature_impact.invoke({"queries": ["/events"], "path": "../outside"})


def test_code_outline_reads_large_utf8_chinese_file_tail_symbols(tmp_path, monkeypatch):
    from evals.complex_fixtures import prepare_project

    hist_large = tmp_path / "hist_large"
    prepare_project(hist_large, "history", "large")
    monkeypatch.setattr(files_mod, "SANDBOX", hist_large.resolve())

    assert (hist_large / "records.py").stat().st_size > files_mod.MAX_READ_BYTES
    outline = code_outline.invoke({"path": "records.py"})
    assert "def list_records" in outline
    assert "L501" in outline


def test_p5_code_and_config_digest_tracks_config_and_ignores_caches(tmp_path):
    """P5.2：源码与关键配置摘要应感知 pyproject.toml/package.json 变更并忽略缓存目录。"""
    from agent.verification import compute_code_and_config_digest

    ws = tmp_path / "proj"
    ws.mkdir()
    (ws / "app.py").write_text("print(1)\n", encoding="utf-8")
    (ws / "pyproject.toml").write_text("[project]\nname='a'\n", encoding="utf-8")
    (ws / "__pycache__").mkdir()
    (ws / "__pycache__" / "app.cpython-313.pyc").write_bytes(b"123")

    d1, files1 = compute_code_and_config_digest(ws)
    assert "app.py" in files1 and "pyproject.toml" in files1
    assert not any("__pycache__" in k for k in files1)

    # 缓存文件变化不影响摘要
    (ws / "__pycache__" / "app.cpython-313.pyc").write_bytes(b"456")
    d2, _ = compute_code_and_config_digest(ws)
    assert d1 == d2

    # 关键配置变化必须改变摘要
    (ws / "pyproject.toml").write_text("[project]\nname='b'\n", encoding="utf-8")
    d3, _ = compute_code_and_config_digest(ws)
    assert d3 != d1

