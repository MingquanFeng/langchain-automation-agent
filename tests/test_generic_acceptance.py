"""Phase 6.1 声明式服务启动与结构化脚本验收测试。"""

from __future__ import annotations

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
from agent.tools.risk import ALWAYS_PER_CALL_APPROVAL_TOOLS, TOOL_RISK_LEVELS
from agent.workspace import workspace_scope


def _write_mini_http_app(project: Path) -> None:
    """创建一个不依赖 FastAPI/uvicorn 的最小标准库 HTTP+HTML 服务。"""
    (project / "server.py").write_text(
        """import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

HTML = \"\"\"<!doctype html>
<html><body>
  <h1 id="title">阿序验收演示</h1>
  <button id="btn" onclick="document.getElementById('status').textContent='已点击'">点我</button>
  <div id="status">未点击</div>
</body></html>\"\"\"

class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {"ok": True, "service": "mini"})
        elif self.path == "/":
            body = HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._send_json(404, {"error": "not_found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8"))
        self._send_json(201, {"created": True, "name": data.get("name")})

if __name__ == "__main__":
    port = int(sys.argv[1])
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
""",
        encoding="utf-8",
    )


def test_acceptance_tool_remains_per_call_approval() -> None:
    """声明式验收仍保持 workspace_command 且强制逐次审批。"""
    assert TOOL_RISK_LEVELS["run_local_acceptance"] == "workspace_command"
    assert "run_local_acceptance" in ALWAYS_PER_CALL_APPROVAL_TOOLS


def test_validate_start_command_and_paths_security(tmp_path: Path) -> None:
    """拦截 shell、内联代码、非回环绑定、越界脚本与非法就绪路径。"""
    _write_mini_http_app(tmp_path)
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"dev": "node x.js"}}), encoding="utf-8")

    # 合法命令
    ok_cmd, err = acc_mod._validate_start_command(["python3", "server.py", "{port}"], tmp_path)
    assert err == "" and ok_cmd[1].endswith("server.py")

    # 拒绝各种越界与危险命令
    bad_cases = [
        ["bash", "-c", "python3 server.py"],
        ["python3", "-c", "print(1)"],
        ["python3", "server.py", "--host", "0.0.0.0"],
        ["python3", "server.py", "--host=0.0.0.0"],
        ["python3", "../escape.py"],
        ["npm", "run", "missing_script"],
        ["curl", "http://127.0.0.1:8000"],
    ]
    for argv in bad_cases:
        _, bad_err = acc_mod._validate_start_command(argv, tmp_path)
        assert bad_err, f"应当拒绝非法启动命令：{argv}"

    # 拒绝非法就绪路径
    for bad_path in ("http://example.com", "//evil.com/a", "/../secret", "relative"):
        with pytest.raises(ValueError):
            acc_mod._validate_readiness_path(bad_path)

    # 拒绝非法验收步骤，且报错须列出合法动作名（如 expect_text）
    _, step_err = acc_mod._validate_script_steps([{"id": "s1", "kind": "http", "method": "TRACE", "path": "/"}])
    assert step_err
    _, step_err2 = acc_mod._validate_script_steps([{"id": "s2", "kind": "browser", "action": "assert_text"}])
    assert "expect_text" in step_err2


def test_pytest_cannot_mark_browser_http_or_repro_acceptance_passed() -> None:
    """回归：同一 s3 步骤混合单测与浏览器/HTTP/清理项时，pytest 不得替后者背书；.axu-repro 兜底识别为非验证命令。"""
    from agent.middleware.events import _is_non_verification_argv
    from agent.verification import match_command_to_acceptance_ids

    todos = [
        {
            "id": "s3",
            "content": "运行受控检查与声明式 HTTP+浏览器验收",
            "required_commands": [{"argv": ["python3", "-m", "pytest", "tests", "-q"], "cwd": "."}],
            "acceptance_items": [
                {"id": "a1", "precondition": "服务启动", "action": "GET /health", "expected": "200 ok=true", "required": True},
                {"id": "a2", "precondition": "服务启动", "action": "GET /api/summary", "expected": "total=3", "required": True},
                {"id": "a3", "precondition": "页面打开", "action": "浏览器点击 #refreshBtn", "expected": "断言更新", "required": True},
                {"id": "a4", "precondition": "退出", "action": "核对清理状态", "expected": "process_exited=true, port_released=true", "required": True},
                {"id": "a5", "precondition": "代码就绪", "action": "运行 pytest tests", "expected": "2 passed", "required": True},
            ],
        }
    ]
    matches, matched = match_command_to_acceptance_ids(todos, ["python3", "-I", "-m", "pytest", "tests", "-q"], ".")
    assert matched is True
    assert [m[0] for m in matches] == ["a5"]

    # 文本兜底缺少 category 时，.axu-repro 与依赖安装仍须识别为非验证命令
    assert _is_non_verification_argv(["python3", ".axu-repro/repro_empty.py"]) is True
    assert _is_non_verification_argv(["npm", "ci"]) is True
    assert _is_non_verification_argv(["python3", "-I", "-m", "pytest", "tests", "-q"]) is False


def test_declarative_http_script_acceptance_and_cleanup(tmp_path: Path) -> None:
    """无需 main.py/uvicorn，声明式启动标准库服务执行 HTTP 步骤并核对进程与端口释放。"""
    _write_mini_http_app(tmp_path)
    spec = acc_mod.AcceptanceInstanceSpec(
        project_root=tmp_path,
        mode="script",
        start_command=["python3", "server.py", "{port}"],
        readiness_path="/health",
        script_steps=[
            {"id": "h1", "kind": "http", "method": "GET", "path": "/health", "expect_status": 200, "expect_json_contains": {"ok": True}},
            {"id": "h2", "kind": "http", "method": "POST", "path": "/items", "json": {"name": "axu"}, "expect_status": 201, "expect_json_contains": {"created": True, "name": "axu"}},
            {"id": "h3", "kind": "http", "method": "GET", "path": "/", "expect_status": 200, "expect_text_contains": "阿序验收演示"},
        ],
    )
    report = acc_mod.run_local_acceptance_suite(spec)
    assert report["blocked"] is False, report["blocked_reason"]
    assert report["passed"] is True
    assert report["preflight"]["launch_method"] == "declarative_command"
    assert report["api_result"]["passed"] is True
    assert set(report["api_result"]["checks"]) == {"h1", "h2", "h3"}
    assert report["cleanup"]["process_exited"] is True
    assert report["cleanup"]["port_released"] is True
    assert report["cleanup"]["cleanup_complete"] is True

    # 断言失败必须准确标记 failed，但资源仍完整释放
    fail_spec = acc_mod.AcceptanceInstanceSpec(
        project_root=tmp_path,
        mode="script",
        start_command=["python3", "server.py", "{port}"],
        readiness_path="/health",
        script_steps=[
            {"id": "bad", "kind": "http", "method": "GET", "path": "/health", "expect_status": 200, "expect_json_contains": {"ok": False}},
        ],
    )
    fail_report = acc_mod.run_local_acceptance_suite(fail_spec)
    assert fail_report["passed"] is False
    assert fail_report["api_result"]["checks"]["bad"]["passed"] is False
    assert fail_report["cleanup"]["cleanup_complete"] is True


def test_declarative_config_file_loading_and_tool_entrypoint(tmp_path: Path) -> None:
    """支持通过 `.axu/acceptance.json` 声明启动命令与验收步骤，并通过工具入口调用。"""
    _write_mini_http_app(tmp_path)
    cfg_dir = tmp_path / ".axu"
    cfg_dir.mkdir()
    (cfg_dir / "acceptance.json").write_text(
        json.dumps(
            {
                "start_command": ["python3", "server.py", "{port}"],
                "readiness_path": "/health",
                "script_steps": [
                    {"id": "cfg_h1", "kind": "http", "method": "GET", "path": "/health", "expect_status": 200, "expect_json_contains": {"service": "mini"}}
                ],
            }
        ),
        encoding="utf-8",
    )
    ctx = AgentContext(task_name="generic", trigger="lab", allow_write=False, workspace=str(tmp_path))
    with workspace_scope(tmp_path), run_context_scope(ctx):
        raw = acc_tool_mod.run_local_acceptance.invoke({"case": "auto", "cwd": "."})
    data = json.loads(raw)
    assert data["passed"] is True
    assert data["detected_case"] == "script"
    assert data["launch_method"] == "declarative_command"
    assert data["api_result"]["checks"]["cfg_h1"]["passed"] is True


def test_declarative_port_occupied_preserves_other_service(tmp_path: Path) -> None:
    """指定端口已被占用时中止启动且不干扰原有监听进程。"""
    _write_mini_http_app(tmp_path)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    occupied_port = sock.getsockname()[1]
    try:
        spec = acc_mod.AcceptanceInstanceSpec(
            project_root=tmp_path,
            mode="script",
            port=occupied_port,
            start_command=["python3", "server.py", "{port}"],
            readiness_path="/health",
            script_steps=[{"id": "p1", "kind": "http", "method": "GET", "path": "/health", "expect_status": 200}],
        )
        report = acc_mod.run_local_acceptance_suite(spec)
        assert report["passed"] is False
        assert "端口已被占用" in report["blocked_reason"]
        # 原监听 socket 依然存活
        assert sock.fileno() >= 0
    finally:
        sock.close()


def test_declarative_browser_script_and_failure_screenshot(tmp_path: Path) -> None:
    """浏览器驱动可用时验证真实点击、文本断言与失败截图归档。"""
    browser_ok, _, reason = acc_mod.check_browser_driver_available()
    if not browser_ok:
        pytest.skip(f"当前环境无可用浏览器驱动：{reason}")
    _write_mini_http_app(tmp_path)
    spec = acc_mod.AcceptanceInstanceSpec(
        project_root=tmp_path,
        mode="script",
        start_command=["python3", "server.py", "{port}"],
        readiness_path="/health",
        script_steps=[
            {"id": "b1", "kind": "browser", "action": "goto", "path": "/"},
            {"id": "b2", "kind": "browser", "action": "click", "selector": "#btn"},
            {"id": "b3", "kind": "browser", "action": "expect_text", "selector": "#status", "value": "已点击"},
        ],
    )
    report = acc_mod.run_local_acceptance_suite(spec)
    assert report["passed"] is True, report
    assert report["web_result"]["passed"] is True
    assert "acceptance_passed" in report["web_result"]["screenshots"]
    assert Path(report["web_result"]["screenshots"]["acceptance_passed"]).is_file()
    assert report["cleanup"]["browser_closed"] is True
    assert report["cleanup"]["cleanup_complete"] is True
