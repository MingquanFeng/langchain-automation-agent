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

from evals.complex_fixtures import REQUESTS, prepare_project
from evals.grade_complex import _snapshot, grade
from evals.run_baseline import ROOT, _invoke_isolated_case, _load_model_config
from evals.run_complex_faults import delivered, run_all


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def allowed(tool, args, project):
    """只批准项目根下的源码和测试编辑。执行命令需另行审查。"""
    if tool not in ("edit_file", "write_file", "edit_files"):
        return False
    files = args.get("files") if tool == "edit_files" else [args]
    if not isinstance(files, list) or not files:
        return False
    for item in files:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or not path:
            return False
        target = (project / path).resolve()
        if target.parent != project or target.suffix not in (".py", ".html", ".js", ".css"):
            return False
    return True


def counts(events):
    # 失败、未批准和人工接管互相独立。每条记录对应一次实际操作。
    return {name: events.count(name) for name in ("approved", "rejected", "restart_confirmed", "takeover")}


def worker(home, case):
    project = home / "project"

    def approve(tool, call_id, args):
        decision = allowed(tool, args, project)
        with (home / "events").open("a") as f:
            print("approved" if decision else "rejected", file=f)
        return decision

    _load_model_config(ROOT / ".env")
    _, _, error, ms, usage = _invoke_isolated_case(case, project, REQUESTS[case], approve)
    # 仅保留异常类，不保存请求、回答、凭据或供应商错误正文。
    kind = error.split(":", 1)[0] if error else None
    status = "succeeded" if not error else "failed"
    if kind in {"AuthenticationError", "PermissionDeniedError", "APIConnectionError",
                "RateLimitError", "APITimeoutError", "ModuleNotFoundError"}:
        status = "blocked"
    result = dict(status=status, duration_ms=ms, usage=usage,
                  error=kind if kind and kind.isidentifier() else None)
    (home / "result.json").write_text(json.dumps(result))


def trial(home, case):
    home.mkdir(mode=0o700)
    project = prepare_project(home / "project", case)
    before = digest(_snapshot(project))
    env = dict(PATH=os.defpath, HOME=str(home), TMPDIR=str(home),
               AUTOMATION_AGENT_HOME=str(home / "state"), __CLI_DATA_DIR__=str(project),
               __CLI_SCHEDULER_ENABLED__="false", LANGSMITH_TRACING="false")
    start = time.monotonic()
    try:
        subprocess.run([sys.executable, "-B", "-m", "evals.run_complex_baseline", "worker",
                        str(home), case], cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=300, check=True)
        row = json.loads((home / "result.json").read_text())
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        row = dict(status="blocked", error=type(exc).__name__, usage=None,
                   duration_ms=round((time.monotonic() - start) * 1000))
    events = home / "events"
    row.update(case=case, sample=home.name, input_hash=before, output_hash=digest(_snapshot(project)),
               cost=None, **counts(events.read_text().splitlines() if events.exists() else []))
    print(home.name, row["status"], row["error"], row["duration_ms"], flush=True)
    return row


def collect(root):
    from dotenv import dotenv_values
    cfg = dotenv_values(ROOT / ".env")
    report = dict(commit=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                  platform=platform.platform(), python=platform.python_version(),
                  model=cfg.get("LLM_MODEL"), provider=cfg.get("LLM_PROVIDER"),
                  temperature=cfg.get("LLM_TEMPERATURE"), variant="base", requests=REQUESTS)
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
        project = root / row["sample"] / "project"
        if row["case"] != row["sample"].split("-")[0] or project.resolve() != project:
            raise ValueError("样本路径或场景不匹配")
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
