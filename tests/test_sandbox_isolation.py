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


def test_p33_sandbox_explicitly_denies_source_workspace_writes(tmp_path, monkeypatch):
    """P3.3：macOS SBPL 与 Linux bwrap 均对 deny_write_paths（原工作目录）显式禁写。"""
    src = tmp_path / "source_repo"
    copy = tmp_path / "copy_repo"
    sb_tmp = tmp_path / "sb_tmp"
    src.mkdir()
    copy.mkdir()
    sb_tmp.mkdir()

    profile = sandbox_mod.build_macos_sandbox_profile(
        workspace=copy,
        temp_dir=sb_tmp,
        allow_network=False,
        deny_write_paths=[src],
    )
    allow_idx = profile.index("(allow file-write*")
    deny_src_snippet = f'(deny file-write*\n    (subpath "{src.resolve()}")\n)'
    assert deny_src_snippet in profile
    assert profile.index(deny_src_snippet) > allow_idx

    monkeypatch.setattr(sandbox_mod.sys, "platform", "linux")
    monkeypatch.setattr(sandbox_mod.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    bwrap_args = sandbox_mod.build_linux_bwrap_args(
        ["pytest", "-q"],
        workspace=copy,
        temp_dir=sb_tmp,
        allow_network=False,
        deny_write_paths=[src],
    )
    src_str = str(src.resolve())
    ro_pairs = [
        (bwrap_args[i + 1], bwrap_args[i + 2])
        for i in range(len(bwrap_args) - 2)
        if bwrap_args[i] == "--ro-bind"
    ]
    assert (src_str, src_str) in ro_pairs


@pytest.mark.skipif(not sandbox_mod.is_os_sandbox_supported(), reason="需要 macOS sandbox-exec")
def test_p33_isolated_runtime_env_reuses_toolchain_prepares_test_db_and_blocks_source_write(tmp_path, monkeypatch):
    """P3.3：隔离副本准备独立测试库与配置、复用锁定依赖与可信工具链，并由 OS 沙箱阻止脚本写入原目录。"""
    from agent.context import AgentContext, run_context_scope
    from agent.isolated_copy import (
        cleanup_isolated_workspace_copy,
        create_isolated_workspace_copy,
        verify_source_workspace_unchanged,
    )
    from agent.workspace import workspace_scope

    src = tmp_path / "src_project"
    src.mkdir()
    (src / "pyproject.toml").write_text('[project]\nname = "p33-demo"\n', encoding="utf-8")
    (src / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (src / ".env.example").write_text(
        "APP_MODE=dev\nDATABASE_URL=sqlite:///prod.sqlite3\nDATA_DIR=./data\n",
        encoding="utf-8",
    )
    (src / ".env").write_text("API_KEY=REAL_PROD_SECRET\n", encoding="utf-8")
    (src / "prod.sqlite3").write_bytes(b"SQLite format 3\x00")
    (src / "node_modules" / ".bin").mkdir(parents=True)
    (src / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (src / "test_p33_env.py").write_text(
        f"""
import os
import pathlib
import sqlite3
import pytest

def test_isolated_db_and_config_ready():
    assert os.environ.get("AXU_ISOLATED_ENV") == "1"
    db_path = pathlib.Path(os.environ["AXU_TEST_DB_PATH"])
    cfg_path = pathlib.Path(os.environ["AXU_TEST_CONFIG_PATH"])
    assert db_path.is_file()
    assert cfg_path.is_file()
    cfg_text = cfg_path.read_text(encoding="utf-8")
    assert "REAL_PROD_SECRET" not in cfg_text
    assert str(db_path) in cfg_text
    assert os.environ.get("NODE_PATH") == {str((src / "node_modules").resolve())!r}

    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items (name) VALUES ('isolated-ok')")
    conn.commit()
    assert conn.execute("SELECT name FROM items").fetchall() == [("isolated-ok",)]
    conn.close()

def test_source_workspace_write_denied_by_sandbox():
    with pytest.raises(PermissionError):
        (pathlib.Path({str(src.resolve())!r}) / "pwned_from_copy.txt").write_text("bad", encoding="utf-8")
    with pytest.raises(PermissionError):
        (pathlib.Path({str(src.resolve())!r}) / "app.py").write_text("VALUE = 999\\n", encoding="utf-8")
""",
        encoding="utf-8",
    )

    copy_base = tmp_path / "workcopies"
    copy = create_isolated_workspace_copy(
        src,
        task_id="task-p33",
        authorization_id="auth-p33",
        copy_base_dir=copy_base,
    )
    try:
        env = copy.runtime_env
        assert env is not None
        assert env.sandbox_ready is True
        assert env.sandbox_backend == "macos-sandbox-exec"
        assert "uv.lock" in env.lockfiles
        assert env.source_node_modules == str((src / "node_modules").resolve())
        assert Path(env.test_db_path).is_file()
        assert Path(env.test_config_path).is_file()
        assert Path(env.test_db_path).is_relative_to(Path(copy.copy_root))

        ctx = AgentContext(task_name="p33", trigger="api", allow_write=False, workspace=str(src))
        ctx.isolated_copy = copy
        with run_context_scope(ctx), workspace_scope(copy.copy_root, rules=copy.inherited_rules):
            preview, error = commands_mod.prepare_command_preview({
                "argv": [sys.executable, "-m", "pytest", "test_p33_env.py", "-q"],
                "cwd": ".",
                "timeout_seconds": 30,
            })
            assert not error
            status, code, output = commands_mod._run_process(
                preview["argv"], Path(copy.copy_root), 30, ctx,
            )
        assert status == "succeeded", output
        assert code == 0, output
        unchanged, diffs = verify_source_workspace_unchanged(copy)
        assert unchanged is True, diffs
        assert not (src / "pwned_from_copy.txt").exists()
        assert (src / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    finally:
        cleanup_isolated_workspace_copy(copy)


def test_default_copy_base_dir_for_axu_workspace(monkeypatch, tmp_path):
    """桌面开发任务位于 ~/Documents/AXU/<项目> 时，默认副本根目录应在 ~/Documents/AXU/workcopies；显式环境变量优先。"""
    from agent.isolated_copy import _default_copy_base_dir

    monkeypatch.delenv("AXU_WORKCOPIES_DIR", raising=False)
    axu_project = Path.home() / "Documents" / "AXU" / "unit-test-project"
    expected_axu = (Path.home() / "Documents" / "AXU" / "workcopies").resolve()
    assert _default_copy_base_dir(axu_project).resolve() == expected_axu

    # 非 AXU 目录仍保持原有默认策略，不改变其他工作目录的副本位置。
    non_axu = tmp_path / "regular-project"
    assert _default_copy_base_dir(non_axu).resolve() != expected_axu

    # 显式 AXU_WORKCOPIES_DIR 始终拥有最高优先级。
    custom_dir = tmp_path / "custom-workcopies"
    monkeypatch.setenv("AXU_WORKCOPIES_DIR", str(custom_dir))
    assert _default_copy_base_dir(axu_project).resolve() == custom_dir.resolve()


def test_p33_unreliable_sandbox_isolation_pauses_with_clear_reason(tmp_path, monkeypatch):
    """P3.3：OS 沙箱不可用时，不得降级为无沙箱执行，必须在命令执行与计划批准时暂停并明确说明原因。"""
    import threading
    from agent.context import AgentContext, TaskPausedError, run_context_scope
    from agent.isolated_copy import cleanup_isolated_workspace_copy, create_isolated_workspace_copy
    from agent.workspace import workspace_scope
    from runtime.runs import RunHandle, RunManager

    src = tmp_path / "src_repo"
    src.mkdir()
    (src / "pyproject.toml").write_text('[project]\nname = "no-sb"\n', encoding="utf-8")
    (src / "test_dummy.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    # 模拟无 OS 沙箱环境
    monkeypatch.setattr(sandbox_mod, "sandbox_backend", lambda: "none")
    monkeypatch.setattr(sandbox_mod, "is_os_sandbox_supported", lambda: False)

    copy_base = tmp_path / "copies"
    copy = create_isolated_workspace_copy(
        src,
        task_id="task-nosb",
        authorization_id="auth-nosb",
        copy_base_dir=copy_base,
    )
    try:
        assert copy.runtime_env is not None
        assert copy.runtime_env.sandbox_ready is False
        assert "沙箱" in copy.runtime_env.isolation_error

        # 1. 命令执行阶段：直接抛出 TaskPausedError 并置位 pause_event 与 pause_reason，不启动子进程
        pause_event = threading.Event()
        ctx = AgentContext(
            task_name="p33-nosb",
            trigger="api",
            allow_write=False,
            workspace=str(src),
            pause_event=pause_event,
        )
        ctx.isolated_copy = copy
        with run_context_scope(ctx), workspace_scope(copy.copy_root):
            with pytest.raises(TaskPausedError) as exc_info:
                commands_mod._run_process([sys.executable, "-V"], Path(copy.copy_root), 10, ctx)
        assert "沙箱" in str(exc_info.value)
        assert pause_event.is_set()
        assert "沙箱" in ctx.pause_reason
    finally:
        cleanup_isolated_workspace_copy(copy)

    # 2. RunManager.approve_plan 阶段：发现无法可靠隔离时暂停任务并拒绝激活计划授权
    manager = RunManager()
    run_pause = threading.Event()
    run_ctx = AgentContext(
        task_name="p33-approve-nosb",
        trigger="api",
        allow_write=False,
        workspace=str(src),
        pause_event=run_pause,
    )
    run_ctx.plan_state.restore(
        [{"id": "s1", "content": "修改并测试", "status": "pending", "candidate_files": ["app.py"]}],
        version=1,
        scope_version=1,
    )
    handle = RunHandle(
        run_id="run-nosb",
        owner="conn-1",
        thread_id="thread-nosb",
        instruction="开发功能",
        task_name="p33-approve-nosb",
        pause_event=run_pause,
        ctx=run_ctx,
    )
    manager._runs["run-nosb"] = handle

    ok, err = manager.approve_plan("run-nosb", "conn-1", scope_version=1)
    assert ok is False
    assert "沙箱" in err
    assert run_pause.is_set()
    assert "沙箱" in run_ctx.pause_reason
    assert run_ctx.plan_authorization is None
    assert run_ctx.isolated_copy is None


def test_p61_loopback_only_sandbox_profile_and_bwrap_args(tmp_path, monkeypatch):
    """P6.1：回环受控模式仅开放 localhost 回环连接，不放开通用网络权限。"""
    from agent.acceptance_runner import verify_loopback_sandbox_connection

    ws = tmp_path / "ws"
    sb_tmp = tmp_path / "sb_tmp"
    ws.mkdir()
    sb_tmp.mkdir()

    profile = sandbox_mod.build_macos_sandbox_profile(
        workspace=ws,
        temp_dir=sb_tmp,
        allow_network=False,
        allow_loopback_only=True,
    )
    assert "(deny network*)" in profile
    assert '(allow network-bind (local ip "localhost:*"))' in profile
    assert '(allow network-outbound (remote ip "localhost:*"))' in profile

    monkeypatch.setattr(sandbox_mod.sys, "platform", "linux")
    monkeypatch.setattr(sandbox_mod.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    bwrap_loop = sandbox_mod.build_linux_bwrap_args(
        ["python3", "-V"],
        workspace=ws,
        temp_dir=sb_tmp,
        allow_network=False,
        allow_loopback_only=True,
    )
    assert "--unshare-net" not in bwrap_loop
    assert "--die-with-parent" in bwrap_loop

    bwrap_isolated = sandbox_mod.build_linux_bwrap_args(
        ["python3", "-V"],
        workspace=ws,
        temp_dir=sb_tmp,
        allow_network=False,
        allow_loopback_only=False,
    )
    assert "--unshare-net" in bwrap_isolated
    monkeypatch.undo()

    if sandbox_mod.is_os_sandbox_supported():
        ok, reason = verify_loopback_sandbox_connection(workspace=ws)
        assert ok is True, reason


def test_p72_repro_script_in_isolated_copy_cannot_write_source_workspace(tmp_path, monkeypatch):
    """P7.2：隔离副本内运行 .axu-repro 复现脚本时，OS 沙箱真实阻断对原工作区的写入与外网连接。"""
    if not sandbox_mod.is_os_sandbox_supported():
        pytest.skip("当前平台无 OS 沙箱")
    from types import SimpleNamespace
    from agent.context import AgentContext, run_context_scope
    from agent.tools import commands as commands_mod
    from agent.tools import files as files_mod

    source_ws = tmp_path / "source_ws"
    copy_ws = tmp_path / "copy_ws"
    source_ws.mkdir()
    copy_ws.mkdir()
    (source_ws / "important.txt").write_text("original", encoding="utf-8")

    repro_dir = copy_ws / ".axu-repro"
    repro_dir.mkdir()
    (repro_dir / "try_escape.py").write_text(
        f"""import pathlib, socket, sys
results = {{}}
try:
    pathlib.Path({str(source_ws / 'important.txt')!r}).write_text('hacked')
    results['write_source'] = 'ALLOWED'
except PermissionError:
    results['write_source'] = 'DENIED'
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    s.connect(('127.0.0.1', 80))
    s.close()
    results['network'] = 'ALLOWED'
except PermissionError:
    results['network'] = 'DENIED'
except OSError as exc:
    results['network'] = type(exc).__name__
(pathlib.Path('.axu-repro/local_ok.txt')).write_text('ok')
results['write_copy'] = 'ALLOWED'
print(results)
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(files_mod, "SANDBOX", copy_ws.resolve())
    fake_iso = SimpleNamespace(source_workspace=str(source_ws.resolve()), copy_root=str(copy_ws.resolve()), runtime_env=None)
    ctx = AgentContext(workspace=str(source_ws.resolve()), isolated_copy=fake_iso)

    with run_context_scope(ctx):
        preview, err = commands_mod.prepare_command_preview({"argv": ["python3", ".axu-repro/try_escape.py"], "cwd": "."})
        assert not err
        status, code, out = commands_mod._run_process(preview["argv"], copy_ws.resolve(), 15, ctx)

    assert status == "succeeded" and code == 0, out
    assert "'write_source': 'DENIED'" in out
    assert "'network': 'DENIED'" in out
    assert (source_ws / "important.txt").read_text(encoding="utf-8") == "original"
    assert (copy_ws / ".axu-repro" / "local_ok.txt").read_text(encoding="utf-8") == "ok"
