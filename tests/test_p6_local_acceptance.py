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
