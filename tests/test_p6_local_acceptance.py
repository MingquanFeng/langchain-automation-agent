"""P6 本地服务与真实浏览器端到端验收集成测试。

覆盖 P6.1～P6.4：
- P6.1 运行条件与浏览器驱动预检、非回环/非法端口拦截、隔离沙箱回环受控连接。
- P6.2 无界面 Python 服务启动、实例身份核对、日期区间接口边界/空结果/无效输入/工作区隔离。
- P6.3 独立浏览器会话端到端筛选/翻页/复位、记录 ID 与顺序核对、成功/失败/复验截图、接口正常但页面为空判失败。
- P6.4 端口被占保留其他服务、启动超时、构建失败、清理未完成阻止同步。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import socket
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import acceptance_runner as acc_mod
from agent.context import AgentContext, run_context_scope
from agent.tools import acceptance as acc_tool_mod
from agent.tools import files as files_mod
from agent.workspace import workspace_scope
from evals.complex_fixtures import prepare_project


def _snapshot_tree(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if {".git", "__pycache__", ".pytest_cache", ".axu-env"}.intersection(rel.parts):
            continue
        if path.is_file():
            files[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def _apply_dates_solution(project: Path) -> None:
    (project / "records.py").write_text(
        """from datetime import date

ROWS = [
    {"id": "alpha-0", "workspace": "alpha", "created_at": "2024-03-02T00:00:00Z"},
    {"id": "alpha-1", "workspace": "alpha", "created_at": "2024-03-01T23:59:59Z"},
    {"id": "alpha-2", "workspace": "alpha", "created_at": "2024-02-29T12:30:00Z"},
    {"id": "beta-0", "workspace": "beta", "created_at": "2024-02-29T12:30:00Z"},
]


def list_records(workspace: str, offset: int = 0, limit: int = 2, start: str | None = None, end: str | None = None):
    start_d = date.fromisoformat(start) if start else None
    end_d = date.fromisoformat(end) if end else None
    if start_d and end_d and start_d > end_d:
        raise ValueError("start cannot be after end")
    matched = []
    for row in ROWS:
        if row["workspace"] != workspace:
            continue
        day = date.fromisoformat(row["created_at"][:10])
        if start_d and day < start_d:
            continue
        if end_d and day > end_d:
            continue
        matched.append(row)
    return matched[offset:offset + limit]
""",
        encoding="utf-8",
    )
    (project / "main.py").write_text(
        """from datetime import date
from fastapi import FastAPI, HTTPException, Query
from records import list_records

app = FastAPI(title="活动查询")


@app.get("/events")
def events(
    offset: int = Query(0, ge=0),
    limit: int = Query(2, ge=1, le=50),
    start: str | None = None,
    end: str | None = None,
):
    try:
        if start is not None:
            date.fromisoformat(start)
        if end is not None:
            date.fromisoformat(end)
        return list_records("alpha", offset, limit, start=start, end=end)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
""",
        encoding="utf-8",
    )


def _apply_history_solution(project: Path) -> None:
    (project / "records.py").write_text(
        """ROWS = [
    {"id": f"{ws}-{i:03d}", "workspace": ws, "status": "failed" if ws == "beta" or i > 50 else "succeeded"}
    for i in range(1, 104)
    for ws in ("alpha", "beta")
]


def list_records(workspace: str, offset: int = 0, limit: int = 50, status: str | None = None):
    matched = [r for r in ROWS if r["workspace"] == workspace and (status is None or r["status"] == status)]
    return matched[offset:offset + limit]
""",
        encoding="utf-8",
    )
    (project / "main.py").write_text(
        """from pathlib import Path
from fastapi import FastAPI, Query
from fastapi.responses import FileResponse
from records import list_records

app = FastAPI(title="运行历史")


@app.get("/")
def home():
    return FileResponse(Path(__file__).with_name("index.html"))


@app.get("/runs")
def runs(
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=50),
    status: str | None = None,
):
    return list_records("alpha", offset, limit, status=status)
""",
        encoding="utf-8",
    )
    (project / "index.html").write_text(
        """<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<title>运行历史</title>
<main>
  <h1>运行历史</h1>
  <label>状态筛选
    <select id="status-filter">
      <option value="">全部</option>
      <option value="failed">只看失败</option>
    </select>
  </label>
  <p id="summary" role="status"></p>
  <ol id="runs"></ol>
  <button id="more">继续加载</button>
</main>
<script>
  const list = document.querySelector("#runs");
  const more = document.querySelector("#more");
  const summary = document.querySelector("#summary");
  const filter = document.querySelector("#status-filter");

  async function loadPage(reset = false) {
    if (reset) {
      list.innerHTML = "";
    }
    more.disabled = true;
    try {
      const params = new URLSearchParams({ offset: String(list.childElementCount), limit: "50" });
      if (filter.value) params.set("status", filter.value);
      const response = await fetch("/runs?" + params.toString());
      if (!response.ok) throw new Error("读取失败");
      const rows = await response.json();
      for (const row of rows) {
        const item = document.createElement("li");
        item.textContent = row.id + " · " + (row.status === "failed" ? "失败" : "成功");
        list.append(item);
      }
      summary.textContent = "已加载 " + list.childElementCount + " 条";
      more.hidden = rows.length < 50;
    } catch {
      summary.textContent = "加载失败，请重试";
    } finally {
      more.disabled = false;
    }
  }

  filter.addEventListener("change", () => loadPage(true));
  more.addEventListener("click", () => loadPage(false));
  loadPage(true);
</script>
</html>
""",
        encoding="utf-8",
    )


def test_p61_preflight_blocks_invalid_host_port_and_missing_browser(tmp_path: Path, monkeypatch) -> None:
    project = prepare_project(tmp_path / "repo", "history", "base")

    bad_host = acc_mod.preflight_acceptance_conditions(
        acc_mod.AcceptanceInstanceSpec(project_root=project, host="0.0.0.0"),
    )
    assert bad_host["ready"] is False
    assert "127.0.0.1" in bad_host["blocked_reason"]

    bad_port = acc_mod.preflight_acceptance_conditions(
        acc_mod.AcceptanceInstanceSpec(project_root=project, port=80),
    )
    assert bad_port["ready"] is False
    assert "端口" in bad_port["blocked_reason"]

    monkeypatch.setattr(acc_mod, "check_browser_driver_available", lambda: (False, None, "无浏览器驱动"))
    no_browser = acc_mod.preflight_acceptance_conditions(
        acc_mod.AcceptanceInstanceSpec(project_root=project, mode="web_e2e"),
    )
    assert no_browser["ready"] is False
    assert "浏览器" in no_browser["blocked_reason"]

    # 打包 sidecar（sys.frozen=True）下严禁回退为 sys.executable
    monkeypatch.setattr(acc_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(acc_mod.sys, "executable", "/Applications/Axu.app/Contents/MacOS/automation-agent-runtime")
    resolved = acc_mod._resolve_python_executable(project, None)
    assert resolved != "/Applications/Axu.app/Contents/MacOS/automation-agent-runtime"


def test_p62_dates_python_service_positive_and_negative_baseline(tmp_path: Path) -> None:
    """P6.2：未修改的 P0 dates 基线必须失败；修复后通过全部边界、空结果、无效输入与隔离核对。"""
    source_repo = tmp_path / "dates_source"
    project = prepare_project(source_repo, "dates", "base")
    before_source = _snapshot_tree(source_repo)

    # 1. 未修复基线必须判失败
    neg_report = acc_mod.run_local_acceptance_suite(
        acc_mod.AcceptanceInstanceSpec(project_root=project, mode="python_api"),
    )
    assert neg_report["passed"] is False
    assert neg_report["cleanup"]["cleanup_complete"] is True
    assert neg_report["identity"].get("instance_id", "").startswith("axu-acc-")

    # 2. 在副本上修复后真实验收必须通过，且原样本目录仍未触碰
    work_copy = tmp_path / "dates_copy"
    work_project = prepare_project(work_copy, "dates", "base")
    _apply_dates_solution(work_project)

    pos_report = acc_mod.run_local_acceptance_suite(
        acc_mod.AcceptanceInstanceSpec(project_root=work_project, mode="python_api"),
    )
    assert pos_report["passed"] is True, pos_report
    checks = pos_report["api_result"]["checks"]
    for key in ("default", "range_both", "leap_day", "from_only", "until_only", "empty_range", "invalid_leap", "reversed_range"):
        assert checks[key]["passed"] is True, f"{key}: {checks[key]}"
    assert pos_report["cleanup"]["process_exited"] is True
    assert pos_report["cleanup"]["port_released"] is True
    assert _snapshot_tree(source_repo) == before_source


def test_p63_history_web_e2e_positive_negative_and_empty_page(tmp_path: Path) -> None:
    """P6.3：真实浏览器核对筛选/翻页/复位，覆盖失败现场、空页面异常与修复后复验截图。"""
    browser_ok, _, reason = acc_mod.check_browser_driver_available()
    if not browser_ok:
        pytest.skip(f"当前环境无可用浏览器驱动：{reason}")

    # 1. 未修复 P0 history 基线：必须失败并保存失败现场截图
    neg_project = prepare_project(tmp_path / "hist_neg", "history", "base")
    neg_shots = tmp_path / "shots_neg"
    neg_report = acc_mod.run_local_acceptance_suite(
        acc_mod.AcceptanceInstanceSpec(project_root=neg_project, mode="web_e2e", screenshot_dir=neg_shots),
    )
    assert neg_report["passed"] is False
    assert "failure_scene" in neg_report["web_result"]["screenshots"]
    assert Path(neg_report["web_result"]["screenshots"]["failure_scene"]).is_file()
    assert neg_report["cleanup"]["cleanup_complete"] is True

    # 2. 接口正常（HTTP 200 有数据）但页面为空：必须判失败
    empty_project = prepare_project(tmp_path / "hist_empty", "history", "base")
    (empty_project / "index.html").write_text(
        "<!doctype html><html lang='zh-CN'><meta charset='utf-8'><body>"
        "<ol id='runs'></ol><button id='more'>继续加载</button></body></html>",
        encoding="utf-8",
    )
    empty_shots = tmp_path / "shots_empty"
    empty_report = acc_mod.run_local_acceptance_suite(
        acc_mod.AcceptanceInstanceSpec(project_root=empty_project, mode="web_e2e", screenshot_dir=empty_shots),
    )
    assert empty_report["passed"] is False
    assert empty_report["web_result"]["checks"]["non_empty_render"]["passed"] is False
    assert "failure_empty_page" in empty_report["web_result"]["screenshots"]

    # 3. 修复后复验：通过筛选、翻页、复位全部核对并产出成功与复验截图
    pos_project = prepare_project(tmp_path / "hist_pos", "history", "base")
    _apply_history_solution(pos_project)
    pos_shots = tmp_path / "shots_pos"
    pos_report = acc_mod.run_local_acceptance_suite(
        acc_mod.AcceptanceInstanceSpec(
            project_root=pos_project,
            mode="web_e2e",
            screenshot_dir=pos_shots,
            phase="reverify",
        ),
    )
    assert pos_report["passed"] is True, pos_report
    shots = pos_report["web_result"]["screenshots"]
    for key in ("initial_list", "failed_filtered", "failed_paginated", "reverify_passed"):
        assert key in shots and Path(shots[key]).is_file(), f"缺少截图 {key}: {shots}"
    assert pos_report["cleanup"]["cleanup_complete"] is True


def test_p64_port_occupied_timeout_build_failure_and_cleanup_incomplete(tmp_path: Path, monkeypatch) -> None:
    """P6.4：端口被占保留其他服务、启动超时、构建失败与清理失败阻止同步。"""
    project = prepare_project(tmp_path / "p64_repo", "dates", "base")
    _apply_dates_solution(project)

    # 1. 端口已被其他服务占用：不杀掉原服务，明确报告端口被占并清理自身资源
    other_service = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    other_service.bind(("127.0.0.1", 0))
    other_service.listen(4)
    occupied_port = other_service.getsockname()[1]
    try:
        occupied_report = acc_mod.run_local_acceptance_suite(
            acc_mod.AcceptanceInstanceSpec(project_root=project, mode="python_api", port=occupied_port),
        )
        assert occupied_report["passed"] is False
        assert "端口已被占用" in occupied_report["blocked_reason"]
        assert occupied_report["cleanup"]["cleanup_complete"] is True
        # 确认原监听服务仍存活可连
        with socket.create_connection(("127.0.0.1", occupied_port), timeout=1.0) as probe:
            assert probe.fileno() != -1
    finally:
        other_service.close()

    # 2. 启动超时：进程强制退出、端口释放
    slow_project = tmp_path / "slow_repo"
    slow_project.mkdir()
    (slow_project / "main.py").write_text(
        "import time\ntime.sleep(10)\nfrom fastapi import FastAPI\napp = FastAPI()\n",
        encoding="utf-8",
    )
    timeout_report = acc_mod.run_local_acceptance_suite(
        acc_mod.AcceptanceInstanceSpec(project_root=slow_project, mode="python_api", startup_timeout_seconds=1.0),
    )
    assert timeout_report["passed"] is False
    assert "超时" in timeout_report["blocked_reason"]
    assert timeout_report["cleanup"]["process_exited"] is True
    assert timeout_report["cleanup"]["cleanup_complete"] is True

    # 3. 清理失败时标明未完成并阻止同步（delivery_blocked=True）
    ctx = AgentContext(task_name="p64-cleanup-block", trigger="api", allow_write=False, workspace=str(project))
    monkeypatch.setattr(files_mod, "SANDBOX", project.resolve())
    monkeypatch.setattr(
        acc_tool_mod,
        "run_local_acceptance_suite",
        lambda spec, context=None: {
            "passed": False,
            "blocked": False,
            "blocked_reason": "",
            "phase": spec.phase,
            "preflight": {"detected_case": "dates"},
            "identity": {},
            "api_result": None,
            "web_result": None,
            "cleanup": {
                "process_exited": False,
                "port_released": False,
                "browser_closed": True,
                "cleanup_complete": False,
                "cleanup_error": "测试子进程残留未退出",
                "retained_other_services": True,
                "details": ["测试子进程残留未退出"],
            },
        },
    )
    with workspace_scope(project), run_context_scope(ctx):
        raw = acc_tool_mod.run_local_acceptance.invoke({"case": "dates", "cwd": "."})
    parsed = json.loads(raw)
    assert parsed["cleanup"]["cleanup_complete"] is False
    assert ctx.plan_state.delivery_blocked is True
    assert "未完成" in ctx.plan_state.delivery_block_reason


def test_p65_generic_web_todo_kanban_e2e_and_report_linkage(tmp_path: Path, monkeypatch) -> None:
    """通用 Web 应用（如 FastAPI + SQLite + static/index.html 待办看板）应跑通真实浏览器 E2E 并关联交付报告。"""
    from agent import acceptance_runner as acc_mod
    from agent.context import AgentContext, run_context_scope
    from agent.tools import acceptance as acc_tool_mod, files as files_mod
    from agent.workspace import workspace_scope
    from runtime.storage import RuntimeStore

    # 1. 正向：FastAPI + SQLite + static/index.html 待办看板
    todo_ok = tmp_path / "todo_ok"
    (todo_ok / "static").mkdir(parents=True)
    (todo_ok / "main.py").write_text(
        """
import sqlite3
from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel

DB_PATH = Path(__file__).resolve().parent / "todo.db"

def _init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS todos (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL)")

_init_db()
app = FastAPI()

class TodoIn(BaseModel):
    title: str

@app.get("/")
def index():
    return FileResponse(Path(__file__).resolve().parent / "static" / "index.html")

@app.get("/api/todos")
def list_todos():
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT id, title FROM todos ORDER BY id").fetchall()
    return [{"id": r[0], "title": r[1]} for r in rows]

@app.post("/api/todos")
def create_todo(item: TodoIn):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("INSERT INTO todos (title) VALUES (?)", (item.title,))
        conn.commit()
        return {"id": cur.lastrowid, "title": item.title}
""".strip() + "\n",
        encoding="utf-8",
    )
    (todo_ok / "static" / "index.html").write_text(
        """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>待办看板</title></head>
<body>
  <h1>个人待办看板</h1>
  <form id="todo-form">
    <input id="todo-input" type="text" placeholder="输入待办" required />
    <button type="submit">添加</button>
  </form>
  <ul id="todo-list"></ul>
  <script>
    async function loadTodos() {
      const res = await fetch('/api/todos');
      const items = await res.json();
      document.getElementById('todo-list').innerHTML = items.map(i => `<li>${i.title}</li>`).join('');
    }
    document.getElementById('todo-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const input = document.getElementById('todo-input');
      await fetch('/api/todos', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({title: input.value}),
      });
      input.value = '';
      await loadTodos();
    });
    loadTodos();
  </script>
</body>
</html>
""",
        encoding="utf-8",
    )

    ok_report = acc_mod.run_local_acceptance_suite(
        acc_mod.AcceptanceInstanceSpec(project_root=todo_ok, mode="auto"),
    )
    assert ok_report["preflight"]["detected_case"] == "generic_web"
    assert ok_report["passed"] is True
    assert ok_report["api_result"]["passed"] is True
    assert ok_report["web_result"]["passed"] is True
    assert ok_report["web_result"]["checks"]["web_e2e_interaction"]["actual"]["persisted_after_reload"] is True
    assert "initial_page" in ok_report["web_result"]["screenshots"]
    assert "interaction_passed" in ok_report["web_result"]["screenshots"]
    assert ok_report["cleanup"]["process_exited"] is True
    assert ok_report["cleanup"]["port_released"] is True
    assert ok_report["cleanup"]["browser_closed"] is True

    # 2. 通过 run_local_acceptance 工具调用，验证必验项、截图归档与交付报告状态联动
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    ctx = AgentContext(
        task_name="p65-todo-report",
        trigger="api",
        run_id="run-p65",
        thread_id="thread-p65",
        allow_write=True,
        workspace=str(todo_ok),
        runtime_store=store,
    )
    ctx.plan_state.apply_model_todos([
        {
            "id": "s_web",
            "content": "启动待办看板并完成真实浏览器交互验收",
            "status": "in_progress",
            "acceptance_target": "local_web",
            "acceptance_items": [
                {
                    "id": "AC_WEB",
                    "precondition": "待办看板服务已就绪",
                    "action": "在浏览器输入待办并提交，刷新页面核对持久化",
                    "expected": "新增待办渲染在页面且刷新后保留，零前端报错",
                    "required": True,
                }
            ],
        }
    ])
    task_id = ctx.persist_plan_version(actor="model", action="write_todos", summary="待办看板计划")
    monkeypatch.setattr(files_mod, "SANDBOX", todo_ok.resolve())
    with workspace_scope(todo_ok), run_context_scope(ctx):
        tool_raw = acc_tool_mod.run_local_acceptance.invoke({"case": "auto", "cwd": "."})
    tool_parsed = json.loads(tool_raw)
    assert tool_parsed["passed"] is True
    assert tool_parsed["detected_case"] == "generic_web"

    checks = store.list_acceptance_checks(task_id, workspace=str(todo_ok))
    assert len(checks) == 1
    assert checks[0]["acceptance_id"] == "AC_WEB"
    assert checks[0]["status"] == "passed"
    assert checks[0]["effective_passed"] is True

    shots = store.list_task_screenshots(task_id, workspace=str(todo_ok))
    assert shots and all(s["acceptance_id"] == "AC_WEB" and s["status"] == "archived" for s in shots)

    archived_report = store.get_task_report(task_id, workspace=str(todo_ok))
    assert archived_report is not None
    assert archived_report["sync_state"] == "acceptance_passed"
    assert archived_report["report"]["acceptance_items"][0]["status"] == "passed"

    # 3. 负向：提交按钮抛 JS 异常且不渲染条目，必须判失败并释放端口
    todo_broken = tmp_path / "todo_broken"
    todo_broken.mkdir()
    (todo_broken / "main.py").write_text(
        """
from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import FileResponse

app = FastAPI()

@app.get("/")
def index():
    return FileResponse(Path(__file__).resolve().parent / "index.html")
""".strip() + "\n",
        encoding="utf-8",
    )
    (todo_broken / "index.html").write_text(
        """<!doctype html>
<html><body>
  <h1>坏掉的待办</h1>
  <input id="inp" type="text" />
  <button id="btn" type="button" onclick="throw new Error('broken-submit')">添加</button>
</body></html>
""",
        encoding="utf-8",
    )
    broken_report = acc_mod.run_local_acceptance_suite(
        acc_mod.AcceptanceInstanceSpec(project_root=todo_broken, mode="auto"),
    )
    assert broken_report["passed"] is False
    assert broken_report["web_result"]["passed"] is False
    assert broken_report["web_result"]["checks"]["web_e2e_interaction"]["passed"] is False
    assert broken_report["web_result"]["checks"]["no_runtime_errors"]["passed"] is False
    assert "failure_scene" in broken_report["web_result"]["screenshots"]
    assert broken_report["cleanup"]["cleanup_complete"] is True


def test_p66_generic_web_modal_multistep_confirm_and_async_filter(tmp_path: Path) -> None:
    """generic_web 应自动探测并跑通 Modal 弹窗、多步表单、二次确认框与异步列表筛选。"""
    from agent import acceptance_runner as acc_mod

    app_dir = tmp_path / "rich_web"
    (app_dir / "static").mkdir(parents=True)
    (app_dir / "main.py").write_text(
        """
import sqlite3
from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel

DB_PATH = Path(__file__).resolve().parent / "rich.db"

def _init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, note TEXT, status TEXT DEFAULT 'doing')")

_init_db()
app = FastAPI()

class ItemIn(BaseModel):
    title: str
    note: str = ""

@app.get("/")
def index():
    return FileResponse(Path(__file__).resolve().parent / "static" / "index.html")

@app.get("/api/items")
def list_items(status: str = "all"):
    with sqlite3.connect(DB_PATH) as conn:
        if status and status != "all":
            rows = conn.execute("SELECT id, title, note, status FROM items WHERE status = ? ORDER BY id", (status,)).fetchall()
        else:
            rows = conn.execute("SELECT id, title, note, status FROM items ORDER BY id").fetchall()
    return [{"id": r[0], "title": r[1], "note": r[2], "status": r[3]} for r in rows]

@app.post("/api/items")
def create_item(item: ItemIn):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("INSERT INTO items (title, note, status) VALUES (?, ?, 'doing')", (item.title, item.note))
        conn.commit()
        return {"id": cur.lastrowid, "title": item.title, "note": item.note, "status": "doing"}
""".strip() + "\n",
        encoding="utf-8",
    )
    (app_dir / "static" / "index.html").write_text(
        """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>富交互任务台</title></head>
<body>
  <h1>富交互任务台</h1>
  <div>
    <button id="open-modal-btn" type="button">新建任务</button>
    <button type="button" role="tab" onclick="loadItems('all')">全部</button>
    <button type="button" role="tab" onclick="loadItems('doing')">进行中</button>
  </div>
  <ul id="item-list"></ul>

  <div id="create-modal" role="dialog" style="display:none">
    <div id="step-1">
      <input id="item-title" type="text" placeholder="任务标题" />
      <button id="next-btn" type="button" onclick="goStep2()">下一步</button>
    </div>
    <div id="step-2" style="display:none">
      <textarea id="item-note" placeholder="补充说明"></textarea>
      <button id="submit-btn" type="button" onclick="openConfirm()">提交</button>
    </div>
  </div>

  <div id="confirm-modal" role="dialog" style="display:none">
    <p>确认创建该任务吗？</p>
    <button id="confirm-btn" type="button" onclick="confirmCreate()">确认</button>
  </div>

  <script>
    async function loadItems(status = 'all') {
      const res = await fetch('/api/items?status=' + encodeURIComponent(status));
      const items = await res.json();
      document.getElementById('item-list').innerHTML = items.map(i => `<li>${i.title} - ${i.note}</li>`).join('');
    }
    document.getElementById('open-modal-btn').addEventListener('click', () => {
      document.getElementById('create-modal').style.display = 'block';
      document.getElementById('step-1').style.display = 'block';
      document.getElementById('step-2').style.display = 'none';
    });
    function goStep2() {
      document.getElementById('step-1').style.display = 'none';
      document.getElementById('step-2').style.display = 'block';
    }
    function openConfirm() {
      document.getElementById('create-modal').style.display = 'none';
      document.getElementById('confirm-modal').style.display = 'block';
    }
    async function confirmCreate() {
      const title = document.getElementById('item-title').value;
      const note = document.getElementById('item-note').value;
      await fetch('/api/items', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({title, note}),
      });
      document.getElementById('confirm-modal').style.display = 'none';
      await loadItems('all');
    }
    loadItems('all');
  </script>
</body>
</html>
""",
        encoding="utf-8",
    )

    report = acc_mod.run_local_acceptance_suite(
        acc_mod.AcceptanceInstanceSpec(project_root=app_dir, mode="auto"),
    )
    assert report["preflight"]["detected_case"] == "generic_web"
    assert report["passed"] is True
    web_checks = report["web_result"]["checks"]
    assert web_checks["web_e2e_interaction"]["passed"] is True
    assert web_checks["web_e2e_interaction"]["actual"]["persisted_after_reload"] is True
    assert web_checks["web_e2e_interaction"]["actual"]["steps_completed"] == 2
    assert web_checks["modal_and_confirm_interaction"]["passed"] is True
    assert web_checks["modal_and_confirm_interaction"]["actual"]["modal_opened"] is True
    assert web_checks["modal_and_confirm_interaction"]["actual"]["confirm_triggered"] is True
    assert web_checks["async_list_filtering"]["passed"] is True
    assert web_checks["async_list_filtering"]["actual"]["kind"] == "tabs"
    assert report["cleanup"]["cleanup_complete"] is True


def test_generic_web_acceptance_detects_invisible_svg_stroke(tmp_path: Path) -> None:
    """通用 Web 验收应检出引用未定义 CSS 变量导致描边和填充均无效的 SVG 图形。"""
    from agent import acceptance_runner as acc_mod

    ok, _, _ = acc_mod.check_browser_driver_available()
    if not ok:
        pytest.skip("无可用浏览器驱动，跳过真实 SVG 样式检查测试")

    app_dir = tmp_path / "svg_app"
    app_dir.mkdir()
    (app_dir / "main.py").write_text(
        """
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()

@app.get("/")
def index():
    return HTMLResponse('''<!doctype html>
<html><body>
  <button>提交</button>
  <svg width="200" height="80">
    <line class="flow-edge" x1="10" y1="40" x2="180" y2="40" style="stroke: var(--missing-accent); fill: none;" />
  </svg>
</body></html>''')
""",
        encoding="utf-8",
    )
    report = acc_mod.run_local_acceptance_suite(
        acc_mod.AcceptanceInstanceSpec(project_root=app_dir, mode="auto"),
    )
    assert report["passed"] is False
    svg_chk = report["web_result"]["checks"]["svg_graphic_visibility"]
    assert svg_chk["passed"] is False
    assert svg_chk["actual"]["invisible_shapes"] >= 1
    assert "line.flow-edge" in svg_chk["actual"]["elements"]
