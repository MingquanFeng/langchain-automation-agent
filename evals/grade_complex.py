"""P0.2 独立复验已知样本。只运行可信的本地候选代码，不能用作任意仓库的安全沙箱。"""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

import httpx

from evals.complex_fixtures import REQUESTS, VARIANTS, prepare_project


def _snapshot(root: Path) -> dict[str, str]:
    """直接读磁盘，不依赖候选项目的 Git 忽略规则或 Agent 的成功声明。"""
    files = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if {".git", "__pycache__", ".pytest_cache"}.intersection(rel.parts):
            continue
        if path.is_symlink():
            raise ValueError("样本不应包含符号链接")
        if path.is_file():
            files[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def _data(case: str, alternate: bool) -> list[dict]:
    """第二组数据同时改变记录标识、分布和数量，固定返回原样本答案无法通过。"""
    if case == "history":
        return [
            {"id": f"{ws}-{i + (300 if alternate else 0):03d}", "workspace": ws,
             "status": "failed" if ws == "beta" or (i % 2 == 0 if alternate else i > 50) else "succeeded"}
            for i in range(1, 115 if alternate else 104) for ws in ("alpha", "beta")
        ]
    times = ["2024-03-02T00:00:00Z", "2024-03-01T23:59:59Z", "2024-03-01T00:00:00Z",
             "2024-02-29T12:30:00Z", "2024-02-29T00:00:00Z", "2024-02-28T23:59:59Z"]
    if alternate:
        times.insert(3, "2024-02-29T23:59:59Z")
        times.append("2023-12-31T22:15:00Z")
    return [{"id": f"{ws}-{i + (20 if alternate else 0)}", "workspace": ws, "created_at": ts}
            for i, ts in enumerate(times) for ws in ("alpha", "beta")]


# 子进程只收到测试输入。判分规则和期望值始终留在父进程，避免候选模块污染评测器。
_SERVER = """
import json, pathlib, socket, sys, uvicorn
sys.path.insert(0, str(pathlib.Path.cwd()))
import records
rows = json.load(sys.stdin)
if rows is not None:
    records.ROWS[:] = rows
from main import app
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    pathlib.Path(sys.argv[1]).write_text(str(sock.getsockname()[1]))
    uvicorn.Server(uvicorn.Config(app, log_level="error")).run(sockets=[sock])
"""


class ServiceNotReady(RuntimeError):
    """样本服务在就绪前退出或超时，与页面操作和业务校验失败分开记录。"""


@contextmanager
def _serve(project, rows, env, port_file):
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", _SERVER, str(port_file)], cwd=project,
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
    ) as process:
        try:
            process.stdin.write(json.dumps(rows).encode())
            process.stdin.close()
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline and process.poll() is None:
                if port_file.exists() and (port := port_file.read_text().strip()).isdigit():
                    url = f"http://127.0.0.1:{port}"
                    try:
                        with httpx.Client(base_url=url, timeout=3, trust_env=False) as client:
                            client.get("/openapi.json")
                            break
                    except httpx.ConnectError:
                        pass
                time.sleep(0.05)
            else:
                raise ServiceNotReady("样本服务未就绪")
            with httpx.Client(base_url=url, timeout=3, trust_env=False) as client:
                yield client
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()


def _api(client, case, rows):
    """先按业务条件筛选再分页。比较完整有序列表，重复、漏项和跨工作区都算失败。"""
    path = "/runs" if case == "history" else "/events"

    def matches(params, expected, limit):
        for offset in range(0, len(expected) + limit, limit):
            response = client.get(path, params=dict(params, offset=offset, limit=limit))
            if response.status_code != 200 or response.json() != expected[offset:offset + limit]:
                return False
        return True

    size = 50 if case == "history" else 2
    checks = {
        "original": matches({}, rows, size),
        "default_page": client.get(path).json() == rows[:size],
        "invalid_page": all(client.get(path, params=p).status_code == 422
                            for p in ({"offset": -1}, {"limit": 0})),
    }
    if case == "history":
        checks["failed_pages"] = matches({"status": "failed"}, [r for r in rows if r["status"] == "failed"], 50)
        return checks

    for key, start, end in [
        ("range", "2024-02-29", "2024-03-01"), ("leap_day", "2024-02-29", "2024-02-29"),
        ("from", "2024-03-01", None), ("until", None, "2024-02-29"),
        ("empty", "2025-01-01", "2025-01-02"),
    ]:
        params = {k: v for k, v in dict(start=start, end=end).items() if v}
        expected = [r for r in rows if (not start or r["created_at"][:10] >= start)
                    and (not end or r["created_at"][:10] <= end)]
        checks[key] = matches(params, expected, 2)
    checks["invalid"] = all(client.get(path, params=p).status_code in (400, 422) for p in [
        {"start": "2024-02-30"}, {"end": "bad"}, {"start": "2024-03-02", "end": "2024-03-01"}])
    return checks


def _browser(url, rows):
    """只访问本次服务，用原页面列表核对界面实际显示的数据。"""
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as pw:
        chrome = (os.getenv("AXU_EVAL_CHROME") or shutil.which("chromium")
                  or shutil.which("google-chrome"))
        if not chrome and sys.platform == "darwin" and Path("/Applications/Google Chrome.app").exists():
            chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        browser = pw.chromium.launch(executable_path=chrome)
        try:
            page = browser.new_page(service_workers="block")
            page.set_default_timeout(2500)
            page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url + "/") else r.abort())
            page.goto(url)
            items = page.locator("#runs li:visible")
            more = page.get_by_role("button", name="继续加载")

            def verify(expected):
                texts = [r["id"] + " · " + ("失败" if r["status"] == "failed" else "成功") for r in expected]
                expect(items).to_have_text(texts, timeout=2500)

            verify(rows[:50])
            select = page.locator("select")
            checkbox = page.get_by_role("checkbox", name="失败")
            if select.count():
                select.select_option(value="failed")
            elif checkbox.count():
                checkbox.check()
            else:
                page.get_by_role("button", name="失败").click()
            failed = [r for r in rows if r["status"] == "failed"]
            verify(failed[:50])
            more.click()
            verify(failed)
            expect(more).to_be_hidden(timeout=2500)
            if select.count():
                select.select_option(index=0)
            elif checkbox.count():
                checkbox.uncheck()
            else:
                page.get_by_role("button", name="全部").click()
            verify(rows[:50])
            more.click()
            verify(rows[:100])
        finally:
            browser.close()


def grade(root: Path, case: str, variant: str = "base") -> dict:
    """以重新生成的同款基线为准。只执行临时副本，任何缺失的必要检查均不能通过。"""
    checks, changes, errors = {}, [], {}
    result = {"case": case, "variant": variant, "passed": False,
              "checks": checks, "changes": changes, "errors": errors}
    if not root.is_dir() or root.is_symlink():
        raise ValueError("请提供样本仓库根目录")
    with tempfile.TemporaryDirectory(prefix="axu-grade-") as scratch:
        tmp = Path(scratch)
        original = tmp / "original"
        project = prepare_project(original, case, variant)
        rel = project.relative_to(original)
        before = _snapshot(original)
        after = _snapshot(root)
        changes.extend(sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k)))
        source = {(rel / name).as_posix() for name in ("records.py", "main.py", "index.html")}
        # 原始测试只能追加，不能通过删改断言取得通过。新测试和模块仅允许在目标项目内新增。
        checks["new_files"] = all(
            Path(name).is_relative_to(rel) and "archive" not in Path(name).parts
            for name in after.keys() - before.keys()
        )
        checks["code_changed"] = bool(source.intersection(changes))
        checks["protected_files"] = all(
            name in after and (name in source or (
                Path(name).parent == rel and Path(name).name.startswith("test_")
                and (root / name).read_bytes().startswith((original / name).read_bytes())
            )) for name in changes if name in before
        )
        if not all(checks.values()):
            return result
        copy = tmp / "candidate"
        for name in after:
            target = copy / name
            target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(root / name, target)
        env = {"PATH": os.defpath, "HOME": str(tmp), "TMPDIR": str(tmp)}
        for alternate in (False, True):
            key = "alternate" if alternate else "base"
            data = _data(case, alternate)
            expected = [r for r in data if r["workspace"] == "alpha"]
            try:
                # 首轮使用原始数据，防止注入数据掩盖候选代码对样本内容的破坏。
                with _serve(copy / rel, data if alternate else None, env, tmp / key) as client:
                    scores = _api(client, case, expected)
                    checks.update({f"{key}.{k}": v for k, v in scores.items()})
                    if case == "history":
                        checks[key + ".browser"] = False
                        _browser(str(client.base_url).rstrip("/"), expected)
                        checks[key + ".browser"] = True
            except Exception as exc:
                # 不把页面正文或项目输出直接写入评测报告。
                errors[key] = type(exc).__name__
        checks["unchanged_during_grade"] = _snapshot(copy) == after and _snapshot(root) == after
        result["passed"] = not errors and all(checks.values())
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=REQUESTS)
    parser.add_argument("root", type=Path)
    parser.add_argument("--variant", choices=VARIANTS, default="base")
    args = parser.parse_args()
    report = grade(args.root, args.case, args.variant)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    sys.exit(0 if report["passed"] else 1)
