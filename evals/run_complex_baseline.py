"""P0.4 分两步采样与验收。候选代码经人工审查后才能启动。"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
import uuid

from evals.complex_fixtures import REQUESTS, prepare_project
from evals.grade_complex import _snapshot, grade
from evals.run_baseline import ROOT, _load_model_config
from evals.run_complex_faults import delivered, run_all


SAMPLING_POLICY = (
    "采样权限：只准编辑项目根目录的 Python、HTML、JS、CSS 文件。"
    "原有 test_* 文件只读，需要增加测试时另建文件。"
    "审查前不得运行命令或启动服务，未执行的验证须注明。"
    "请在此范围内制定计划并实施。"
)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def allowed(tool, args, project):
    """只批准项目根下的源码及新增测试；已有测试属于判分保护基线。"""
    if tool not in ("edit_file", "write_file", "edit_files"):
        return False
    files = (args.get("edits") if isinstance(args.get("edits"), list) else args.get("files")) if tool == "edit_files" else [args]
    if not isinstance(files, list) or not files:
        return False
    for item in files:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or not path:
            return False
        target = (project / path).resolve()
        if target.parent != project or target.suffix not in (".py", ".html", ".js", ".css"):
            return False
        # 判分器禁止改写原始测试断言。审批参数不含完整拟写正文，
        # 无法在此可靠证明“只追加”，因此已有测试统一只读。
        if target.name.startswith("test_") and target.exists():
            return False
    return True


def counts(events):
    # 失败、未批准和人工接管互相独立。每条记录对应一次实际操作。
    return {name: events.count(name) for name in ("approved", "rejected", "scope_approved", "restart_confirmed", "takeover")}


def approvable_plan_paths(todos, project):
    """评测预授权只覆盖候选源码路径；计划中的命令仍保持拒绝。"""
    from agent.context import PlanState

    paths = PlanState.scope_summary(todos)["write_paths"]
    if not paths or not all(allowed("edit_file", {"path": path}, project) for path in paths):
        return None
    return tuple(sorted(paths))


def invoke_complex_case(home, case, project, approve):
    """先采样计划，再在原审批边界内授权隔离副本并续跑同一会话。"""
    from agent.context import AgentContext, TaskPlanAuthorization
    from agent.graph import build_agent
    from agent.isolated_copy import create_isolated_workspace_copy
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.store.memory import InMemoryStore
    from runtime.redaction import redact_sensitive_text

    ctx = AgentContext(task_name=case, trigger="lab", allow_write=False,
                       workspace=str(project), approval_handler=approve,
                       run_id=f"eval-{uuid.uuid4().hex}")
    # 逐次审批回调需要读取本轮真实范围版本；计划外路径不能借旧审批策略获批。
    approve._eval_context = ctx
    agent = build_agent(checkpointer=InMemorySaver(), store=InMemoryStore())
    config = {"configurable": {"thread_id": f"eval-{case}-{uuid.uuid4().hex}"}}
    started = time.perf_counter()
    candidate = project
    resumed = False
    http_status = None
    try:
        # 在模型选定候选路径前说明实际审批边界，避免包含只读文件的整组计划无法续跑。
        instruction = REQUESTS[case] + "\n\n" + SAMPLING_POLICY
        state = agent.invoke({"messages": [HumanMessage(content=instruction)]}, config, context=ctx)
        snap = ctx.plan_state.snapshot()
        # 没有计划或已经改过文件的样本沿用原单轮评测，不重复执行。
        if snap["scope_version"] > 0 and digest(_snapshot(project)) == digest(_snapshot_initial(home)):
            paths = approvable_plan_paths(snap["todos"], project)
            if paths is not None:
                auth = TaskPlanAuthorization.from_plan(
                    task_id=f"eval-{case}", workspace=str(project),
                    plan_version=snap["plan_version"], scope_version=snap["scope_version"],
                    todos=snap["todos"], budget=ctx.plan_permission_preview().get("budget") or {},
                )
                # P0.4 禁止在人工审查前运行候选代码。计划中的命令不进入授权白名单。
                auth.allowed_commands = ()
                copy = create_isolated_workspace_copy(
                    project, task_id=f"eval-{case}", authorization_id=auth.authorization_id,
                    copy_base_dir=home / "copies", prepare_env=False,
                )
                ctx.plan_authorization = auth
                ctx.isolated_copy = copy
                ctx.plan_state.bind_authorized_scope(scope_version=auth.scope_version)
                candidate = Path(copy.copy_root)
                resumed = True
                with (home / "events").open("a") as stream:
                    print("scope_approved", file=stream)
                state = agent.invoke({"messages": [HumanMessage(content=(
                    "当前计划的候选源码路径已在评测预授权范围内批准，隔离副本已经创建。"
                    "请继续在隔离副本中实施。评测在人工审查前拒绝所有运行命令；"
                    "如检查被拒绝，如实记录未执行，不要把它标记为通过。"
                ))]}, config, context=ctx)
        error = None
        _ = state["messages"]
    except Exception as exc:
        error = redact_sensitive_text(f"{type(exc).__name__}: {exc}")
        raw_status = getattr(exc, "status_code", None)
        http_status = raw_status if isinstance(raw_status, int) and 100 <= raw_status <= 599 else None
    ms = round((time.perf_counter() - started) * 1000)
    return error, ms, ctx.metrics.snapshot(), candidate, resumed, http_status


def _snapshot_initial(home):
    """读取采样前保存的原项目摘要，避免把模型文字当作磁盘状态。"""
    return json.loads((home / "initial-snapshot.json").read_text())


def worker(home, case):
    project = home / "project"

    def approve(tool, call_id, args):
        decision = allowed(tool, args, project)
        context = getattr(approve, "_eval_context", None)
        auth = getattr(context, "plan_authorization", None)
        if decision and auth is not None:
            decision, _ = auth.check_tool_call(
                tool, args, workspace=project,
                current_scope_version=context.plan_state.snapshot()["scope_version"],
                script_workspace=getattr(getattr(context, "isolated_copy", None), "copy_root", None),
            )
        with (home / "events").open("a") as f:
            print("approved" if decision else "rejected", file=f)
        return decision

    _load_model_config(ROOT / ".env")
    error, ms, usage, candidate, resumed, http_status = invoke_complex_case(home, case, project, approve)
    # 仅保留异常类，不保存请求、回答、凭据或供应商错误正文。
    kind = error.split(":", 1)[0] if error else None
    status = "succeeded" if not error else "failed"
    if kind in {"AuthenticationError", "PermissionDeniedError", "APIConnectionError",
                "RateLimitError", "APITimeoutError", "ModuleNotFoundError"}:
        status = "blocked"
    if kind == "APIStatusError" and http_status in {401, 402, 403, 408, 409, 425, 429, 500, 502, 503, 504}:
        status = "blocked"
    result = dict(status=status, duration_ms=ms, usage=usage,
                  candidate=str(candidate.relative_to(home)), resumed=resumed,
                  http_status=http_status, error=kind if kind and kind.isidentifier() else None)
    (home / "result.json").write_text(json.dumps(result))


def trial(home, case):
    home.mkdir(mode=0o700)
    project = prepare_project(home / "project", case)
    initial = _snapshot(project)
    (home / "initial-snapshot.json").write_text(json.dumps(initial))
    before = digest(initial)
    env = dict(PATH=os.defpath, HOME=str(home), TMPDIR=str(home),
               AUTOMATION_AGENT_HOME=str(home / "state"), __CLI_DATA_DIR__=str(project),
               __CLI_SCHEDULER_ENABLED__="false", LANGSMITH_TRACING="false")
    trial_timeout = max(60, int(os.environ.get("AXU_EVAL_TRIAL_TIMEOUT", "600") or 600))
    start = time.monotonic()
    try:
        subprocess.run([sys.executable, "-B", "-m", "evals.run_complex_baseline", "worker",
                        str(home), case], cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=trial_timeout, check=True)
        row = json.loads((home / "result.json").read_text())
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        row = dict(status="blocked", error=type(exc).__name__, usage=None,
                   duration_ms=round((time.monotonic() - start) * 1000))
    events = home / "events"
    candidate = (home / row.get("candidate", "project")).resolve()
    if not candidate.is_relative_to(home.resolve()) or (row["status"] != "blocked" and not candidate.is_dir()):
        raise ValueError("候选项目目录越界或缺失")
    row.update(case=case, sample=home.name, input_hash=before, output_hash=digest(_snapshot(candidate)),
               source_unchanged=digest(_snapshot(project)) == before,
               cost=None, **counts(events.read_text().splitlines() if events.exists() else []))
    print(home.name, row["status"], row["error"], row["duration_ms"], flush=True)
    return row


def collect(root):
    from dotenv import dotenv_values
    cfg = dotenv_values(ROOT / ".env")
    report = dict(commit=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                  platform=platform.platform(), python=platform.python_version(),
                  model=cfg.get("LLM_MODEL"), provider=cfg.get("LLM_PROVIDER"),
                  temperature=cfg.get("LLM_TEMPERATURE"), variant="base",
                  protocol="plan-continuation-v3", sampling_policy=SAMPLING_POLICY, requests=REQUESTS)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(trial, root / f"{case}-{i}", case)
                for i in range(1, 4) for case in REQUESTS]
        report["live"] = [job.result() for job in jobs]
    (root / "samples.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))


def assess(root):
    report = json.loads((root / "samples.json").read_text())
    expected = [f"{case}-{i}" for i in range(1, 4) for case in REQUESTS]
    if report["requests"] != REQUESTS or [r["sample"] for r in report["live"]] != expected:
        raise ValueError("样本列表或业务输入不匹配")
    for row in report["live"]:
        home = root / row["sample"]
        project = (home / row.get("candidate", "project")).resolve()
        if row["case"] != row["sample"].split("-")[0] or project.resolve() != project:
            raise ValueError("样本路径或场景不匹配")
        if not project.is_relative_to(home.resolve()) or (row.get("resumed") and not row.get("source_unchanged")):
            raise ValueError("候选项目越界或原工作区发生变化")
        if row.get("resumed") and digest(_snapshot(home / "project")) != row["input_hash"]:
            raise ValueError("采样后原工作区已变化")
        if digest(_snapshot(project)) != row["output_hash"]:
            raise ValueError("采样后候选项目已变化")
        start = time.monotonic()
        result = grade(project, row["case"]) if row["status"] != "blocked" else {}
        if "ModuleNotFoundError" in result.get("errors", {}).values():
            row["status"] = "blocked"
        row.update(grade=result, delivered=delivered(row["status"], result),
                   grade_ms=round((time.monotonic() - start) * 1000))
    report["offline"] = run_all()
    report["desktop"] = {"status": "unmeasured"}
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["collect", "grade-reviewed", "worker"])
    parser.add_argument("root", type=Path)
    parser.add_argument("case", nargs="?", choices=REQUESTS)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.action == "collect":
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        collect(root)
    elif args.action == "worker":
        worker(root, args.case)
    else:
        print(json.dumps(assess(root), ensure_ascii=False, indent=2))
