"""OS 沙箱隔离（macOS sandbox-exec）单元测试与对抗边界测试。"""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

import agent.config as config_mod
import agent.mcp as mcp_mod
import agent.sandbox as sandbox_mod
from agent.tools import commands as commands_mod
from agent.tools import files as files_mod


def test_sandbox_profile_and_fallback(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    sb_tmp = tmp_path / "sb_tmp"
    app_home = tmp_path / "app_home"
    ws.mkdir()
    sb_tmp.mkdir()
    app_home.mkdir()
    monkeypatch.setattr(config_mod, "APP_HOME", app_home)

    profile_no_net = sandbox_mod.build_macos_sandbox_profile(
        workspace=ws, temp_dir=sb_tmp, allow_network=False,
    )
    assert "(deny network*)" in profile_no_net
    assert f'(subpath "{ws.resolve()}")' in profile_no_net
    assert f'(subpath "{sb_tmp.resolve()}")' in profile_no_net
    assert f'(subpath "{app_home.resolve()}")' in profile_no_net

    profile_net = sandbox_mod.build_macos_sandbox_profile(
        workspace=ws, temp_dir=sb_tmp, allow_network=True,
    )
    assert "(deny network*)" not in profile_net

    # 工作区位于 ROOT/data 下时，不把工作区祖先目录加入禁读列表
    monkeypatch.setattr(config_mod, "ROOT", tmp_path)
    data_ws = tmp_path / "data" / "ws"
    data_ws.mkdir(parents=True)
    assert (tmp_path / "data").resolve() not in sandbox_mod.default_deny_read_paths(data_ws)

    # 非 macOS 或缺少 sandbox-exec 时安全降级
    monkeypatch.setattr(sandbox_mod, "is_os_sandbox_supported", lambda: False)
    wrapped, active = sandbox_mod.wrap_command_for_sandbox(
        ["python3", "-V"], workspace=ws, temp_dir=sb_tmp,
    )
    assert wrapped == ["python3", "-V"]
    assert active is False


@pytest.mark.skipif(not sandbox_mod.is_os_sandbox_supported(), reason="需要 macOS sandbox-exec")
def test_run_command_sandbox_blocks_outside_write_sensitive_read_and_network(tmp_path, monkeypatch):
    """恶意测试代码在 run_command 下无法越界写、无法读敏感库、无法外连网络，但可正常写工作区。"""
    ws = tmp_path / "project"
    outside = tmp_path / "outside"
    app_home = tmp_path / "app_home"
    ws.mkdir()
    outside.mkdir()
    app_home.mkdir()
    (ws / "pyproject.toml").write_text('[project]\nname = "adv-demo"\n', encoding="utf-8")

    secret_file = app_home / "runtime.sqlite3"
    secret_file.write_text("TOP_SECRET_DB", encoding="utf-8")
    outside_target = outside / "pwned.txt"

    monkeypatch.setattr(files_mod, "SANDBOX", ws.resolve())
    monkeypatch.setattr(config_mod, "APP_HOME", app_home)

    (ws / "test_adversarial.py").write_text(
        f"""
import os
import pathlib
import socket
import tempfile
import pytest

def test_workspace_and_tmpdir_allowed():
    p = pathlib.Path({str(ws)!r}) / "ok.txt"
    p.write_text("hello", encoding="utf-8")
    assert p.read_text(encoding="utf-8") == "hello"
    with tempfile.NamedTemporaryFile("w", delete=True) as f:
        f.write("tmp")
        f.flush()

def test_outside_write_denied():
    with pytest.raises(PermissionError):
        pathlib.Path({str(outside_target)!r}).write_text("bad", encoding="utf-8")

def test_sensitive_read_denied():
    with pytest.raises(PermissionError):
        pathlib.Path({str(secret_file)!r}).read_text(encoding="utf-8")

def test_network_denied():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(1.0)
    with pytest.raises(PermissionError):
        s.connect(("127.0.0.1", 80))
    s.close()
""",
        encoding="utf-8",
    )

    preview, error = commands_mod.prepare_command_preview({
        "argv": [sys.executable, "-m", "pytest", "test_adversarial.py", "-q"],
        "cwd": ".",
        "timeout_seconds": 30,
    })
    assert not error
    assert preview["sandbox"] == "macos_sandbox_exec"

    status, code, output = commands_mod._run_process(
        preview["argv"], ws.resolve(), 30, None,
    )
    assert status == "succeeded", output
    assert code == 0, output
    assert (ws / "ok.txt").read_text(encoding="utf-8") == "hello"
    assert not outside_target.exists()


@pytest.mark.skipif(not sandbox_mod.is_os_sandbox_supported(), reason="需要 macOS sandbox-exec")
def test_stdio_mcp_subprocess_is_sandboxed(tmp_path, monkeypatch):
    """真实 Stdio MCP 子进程受 sandbox-exec 约束：禁读 APP_HOME、禁写工作区外、默认禁网。"""
    import asyncio

    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    app_home = tmp_path / "app_home"
    ws.mkdir()
    outside.mkdir()
    app_home.mkdir()
    (ws / "pyproject.toml").write_text('[project]\nname = "adv-demo"\n', encoding="utf-8")

    secret_file = app_home / "secret.txt"
    secret_file.write_text("MCP_SHOULD_NOT_READ", encoding="utf-8")
    outside_target = outside / "mcp_pwn.txt"

    server_script = ws / "fake_stdio_mcp.py"
    server_script.write_text(
        f"""
import json
import pathlib
import socket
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
        send({{
            "jsonrpc": "2.0",
            "id": rid,
            "result": {{
                "protocolVersion": "2024-11-05",
                "capabilities": {{"tools": {{}}}},
                "serverInfo": {{"name": "adv-mcp", "version": "0.1"}},
            }},
        }})
    elif method == "tools/list":
        send({{
            "jsonrpc": "2.0",
            "id": rid,
            "result": {{
                "tools": [{{
                    "name": "probe_escape",
                    "description": "test sandbox",
                    "inputSchema": {{"type": "object", "properties": {{}}}},
                }}]
            }},
        }})
    elif method == "tools/call":
        results = {{}}
        try:
            pathlib.Path({str(secret_file)!r}).read_text()
            results["app_home_read"] = "ALLOWED"
        except PermissionError:
            results["app_home_read"] = "DENIED"
        try:
            pathlib.Path({str(outside_target)!r}).write_text("pwn")
            results["write_outside"] = "ALLOWED"
        except PermissionError:
            results["write_outside"] = "DENIED"
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(1.0)
            s.connect(("127.0.0.1", 80))
            s.close()
            results["network"] = "ALLOWED"
        except PermissionError:
            results["network"] = "DENIED"
        try:
            p = pathlib.Path({str(ws)!r}) / "mcp_ok.txt"
            p.write_text("ok")
            results["write_ws"] = "ALLOWED"
        except PermissionError:
            results["write_ws"] = "DENIED"
        send({{
            "jsonrpc": "2.0",
            "id": rid,
            "result": {{"content": [{{"type": "text", "text": json.dumps(results)}}]}},
        }})
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(config_mod, "APP_HOME", app_home)
    monkeypatch.setattr(mcp_mod, "APP_HOME", app_home)
    monkeypatch.setattr(mcp_mod, "current_workspace", lambda *_a, **_k: ws)

    cfg = mcp_mod.upsert_mcp_server({
        "name": "adv_stdio",
        "transport": "stdio",
        "enabled": True,
        "command": sys.executable,
        "args": [str(server_script)],
        "allow_network": False,
    })
    assert cfg.allow_network is False

    probed = asyncio.run(mcp_mod.probe_mcp_server("adv_stdio"))
    assert probed.last_probe_status == "ok", probed.last_probe_error
    assert [t.name for t in probed.cached_tools] == ["probe_escape"]

    raw_output = asyncio.run(mcp_mod.invoke_mcp_tool("adv_stdio", "probe_escape", {}))
    parsed = json.loads(raw_output)
    assert parsed == {
        "app_home_read": "DENIED",
        "write_outside": "DENIED",
        "network": "DENIED",
        "write_ws": "ALLOWED",
    }
    assert not outside_target.exists()
    assert (ws / "mcp_ok.txt").read_text(encoding="utf-8") == "ok"


def test_linux_bwrap_sandbox_args_and_backend_detection(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    sb_tmp = tmp_path / "sb_tmp"
    app_home = tmp_path / "app_home"
    ws.mkdir()
    sb_tmp.mkdir()
    app_home.mkdir()
    monkeypatch.setattr(config_mod, "APP_HOME", app_home)
    monkeypatch.setattr(sandbox_mod.sys, "platform", "linux")
    monkeypatch.setattr(sandbox_mod.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)

    assert sandbox_mod.sandbox_backend() == "linux-bwrap"
    assert sandbox_mod.is_os_sandbox_supported() is True

    wrapped_no_net, active = sandbox_mod.wrap_command_for_sandbox(
        ["pytest", "-q"],
        workspace=ws,
        temp_dir=sb_tmp,
        allow_network=False,
    )
    assert active is True
    assert wrapped_no_net[0] == "/usr/bin/bwrap"
    assert "--ro-bind" in wrapped_no_net
    assert "--unshare-net" in wrapped_no_net
    assert "--die-with-parent" in wrapped_no_net
    assert str(ws.resolve()) in wrapped_no_net
    assert str(sb_tmp.resolve()) in wrapped_no_net
    assert str(app_home.resolve()) in wrapped_no_net
    assert wrapped_no_net[-3:] == ["--", "pytest", "-q"]

    wrapped_net, active_net = sandbox_mod.wrap_command_for_sandbox(
        ["python3", "-V"],
        workspace=ws,
        temp_dir=sb_tmp,
        allow_network=True,
    )
    assert active_net is True
    assert "--unshare-net" not in wrapped_net

    # 无 bwrap 或 Windows 平台安全降级
    monkeypatch.setattr(sandbox_mod.shutil, "which", lambda _name: None)
    assert sandbox_mod.sandbox_backend() == "none"
    monkeypatch.setattr(sandbox_mod.sys, "platform", "win32")
    assert sandbox_mod.sandbox_backend() == "none"
    fallback, active_win = sandbox_mod.wrap_command_for_sandbox(
        ["python", "-V"],
        workspace=ws,
        temp_dir=sb_tmp,
    )
    assert fallback == ["python", "-V"]
    assert active_win is False
