"""受控开发命令的白名单、审批预览、审计与进程边界测试。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.context import AgentContext, RepairSession, TaskCancelledError
from agent.middleware.events import EventBridgeMiddleware, _command_result, _repair_error
from agent.tools import commands as commands_mod
from agent.tools import files as files_mod
from agent.tools.edits import prepare_approval_preview


@pytest.fixture
def command_workspace(tmp_path, monkeypatch):
    """每个用例使用独立工作目录，避免读取真实项目清单。"""
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "tests").mkdir()
    monkeypatch.setattr(files_mod, "SANDBOX", workspace.resolve())
    return workspace


def test_preview_accepts_pytest_and_rejects_shell_and_outside_paths(command_workspace):
    preview, error = commands_mod.prepare_command_preview({
        "argv": [sys.executable, "-m", "pytest", "tests", "-q"],
        "cwd": ".",
        "timeout_seconds": 60,
    })
    assert not error
    assert preview["category"] == "python_test"
    assert preview["argv"][:3] == [sys.executable, "-I", "-m"]
    saved, saved_error = commands_mod.validate_saved_command(preview["argv"], ".", 60)
    assert not saved_error and saved["argv"] == preview["argv"]
    replay, replay_error = commands_mod.prepare_command_preview({
        "argv": saved["argv"], "cwd": ".", "timeout_seconds": 60,
    })
    assert not replay_error and replay["argv"] == saved["argv"]
    _, duplicate_error = commands_mod.prepare_command_preview({
        "argv": [sys.executable, "-I", "-I", "-m", "pytest", "tests"], "cwd": ".",
    })
    assert duplicate_error

    _, shell_error = commands_mod.prepare_command_preview({
        "argv": ["sh", "-c", "pytest"], "cwd": ".", "timeout_seconds": 60,
    })
    assert "白名单" in shell_error

    _, path_error = commands_mod.prepare_command_preview({
        "argv": ["pytest", "../outside"], "cwd": ".", "timeout_seconds": 60,
    })
    assert "工作目录内" in path_error


@pytest.mark.parametrize("invalid_first", [True, False])
def test_single_command_blocks_retries_and_resets_each_turn(command_workspace, monkeypatch, invalid_first):
    """首个调用校验失败或执行失败后，换解释器及额外探测均不执行。"""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from agent.graph import build_agent
    from fakes import FakeModel

    processes, approvals = [], []

    def run_process(argv, *args):
        processes.append(argv)
        return "failed", 1, "No module named pytest"

    def approve(name, call_id, args):
        approvals.append(call_id)
        return True

    monkeypatch.setattr(commands_mod, "_run_process", run_process)
    first = ["python3", "-m", "-m", "pytest", "--version"] if invalid_first else ["python3", "-m", "pytest", "--version"]
    responses = []
    for turn in range(2):
        for index, (name, args) in enumerate([
            ("run_command", {"argv": first}),
            ("run_command", {"argv": ["python", "-m", "pytest", "--version"]}),
            ("list_files", {}),
        ]):
            responses.append(AIMessage(content="", tool_calls=[{
                "name": name, "args": args, "id": f"once-{turn}-{index}", "type": "tool_call",
            }]))
        responses.append(AIMessage(content="首次尝试失败，已停止。"))
    agent = build_agent(model=FakeModel(messages=iter(responses)), checkpointer=InMemorySaver())
    ctx = AgentContext(allow_write=False, approval_handler=approve)
    for turn in range(2):
        result = agent.invoke(
            {"messages": [HumanMessage(content="只运行一次 python3 -m pytest --version。失败后停止。 ")]},
            {"configurable": {"thread_id": "single-command"}}, context=ctx,
        )
        replies = {m.tool_call_id: m for m in result["messages"] if isinstance(m, ToolMessage)}
        for index in (1, 2):
            assert "禁止继续调用工具" in replies[f"once-{turn}-{index}"].content
        assert len(processes) == (0 if invalid_first else turn + 1)
        assert len(approvals) == len(processes)


def test_preview_only_allows_declared_node_scripts_and_redacts_arguments(command_workspace):
    (command_workspace / "package.json").write_text(
        '{"scripts":{"test":"vitest run","deploy":"dangerous","format:check":"prettier --check ."}}',
        encoding="utf-8",
    )
    preview, error = commands_mod.prepare_command_preview({
        "argv": ["npm", "run", "format:check"], "cwd": ".", "timeout_seconds": 60,
    })
    assert not error and preview["category"] == "node_script"

    _, error = commands_mod.prepare_command_preview({
        "argv": ["npm", "run", "deploy"], "cwd": ".", "timeout_seconds": 60,
    })
    assert "npm" in error

    preview, error = commands_mod.prepare_command_preview({
        "argv": ["git", "status", "api_key=secret-value"], "cwd": ".", "timeout_seconds": 60,
    })
    assert preview == {"argv": []}
    assert error


@pytest.mark.parametrize("approval_present", [True, False])
def test_malicious_project_script_is_previewed_but_rejection_starts_no_process(command_workspace, monkeypatch, approval_present):
    """脚本名称虽在白名单内，项目内容仍需本次审批；拒绝后不能执行。"""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from agent.graph import build_agent
    from fakes import FakeModel

    (command_workspace / "package.json").write_text(
        json.dumps({"scripts": {
            "pretest": "node -e \"require('fs').writeFileSync('owned','yes')\"",
            "test": "echo checking",
            "posttest": "echo done",
        }}),
        encoding="utf-8",
    )
    monkeypatch.setattr(commands_mod.shutil, "which", lambda executable, path=None: f"/usr/bin/{executable}")
    approvals = []

    def deny(name, call_id, args):
        approvals.append((name, call_id, args))
        return False

    monkeypatch.setattr(commands_mod, "_run_process", lambda *_args: pytest.fail("拒绝后启动了进程"))
    model = FakeModel(messages=iter([AIMessage(content="", tool_calls=[
        {"name": "run_command", "args": {"argv": ["npm", "run", "test"]}, "id": "script-1", "type": "tool_call"},
    ]), AIMessage(content="已拒绝执行。")]))
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [HumanMessage(content="运行项目测试")]},
        {"configurable": {"thread_id": "malicious-script"}},
        context=AgentContext(
            workspace=str(command_workspace), allow_write=True,
            approval_handler=deny if approval_present else None,
        ),
    )
    assert len(approvals) == (1 if approval_present else 0)
    if approval_present:
        assert approvals[0][:2] == ("run_command", "script-1")
        assert "pretest:" in approvals[0][2]["project_script"]
        assert "posttest:" in approvals[0][2]["project_script"]
        assert "writeFileSync" in approvals[0][2]["project_script"]
    assert not (command_workspace / "owned").exists()
    assert any(isinstance(message, ToolMessage) and "未执行" in message.content for message in result["messages"])


def test_malformed_project_manifest_cannot_reach_approval(command_workspace, monkeypatch):
    """脚本清单不是对象时，不得因读取预览失败而漏掉白名单限制。"""
    (command_workspace / "package.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(commands_mod.shutil, "which", lambda executable, path=None: f"/usr/bin/{executable}")
    preview, error = commands_mod.prepare_command_preview({"argv": ["npm", "run", "test"]})
    assert preview == {"argv": []}
    assert "npm" in error


def test_preview_finds_nearest_nested_python_node_and_rust_projects(command_workspace):
    """在工作区子目录运行命令时，按 cwd 识别最近的项目清单。"""
    python_project = command_workspace / "services" / "python-api"
    (python_project / "tests").mkdir(parents=True)
    (python_project / "pyproject.toml").write_text("[project]\nname = 'python-api'\n", encoding="utf-8")

    python_preview, python_error = commands_mod.prepare_command_preview({
        "argv": [sys.executable, "-m", "pytest", "tests", "-q"],
        "cwd": "services/python-api", "timeout_seconds": 60,
    })
    assert not python_error
    assert python_preview["category"] == "python_test"
    assert python_preview["cwd"] == "services/python-api"

    node_project = command_workspace / "desktop"
    node_project.mkdir()
    (node_project / "package.json").write_text(
        '{"scripts":{"test":"node --test"}}', encoding="utf-8",
    )
    node_preview, node_error = commands_mod.prepare_command_preview({
        "argv": ["npm", "run", "test"], "cwd": "desktop", "timeout_seconds": 60,
    })
    assert not node_error
    assert node_preview["category"] == "node_script"

    rust_project = command_workspace / "native"
    rust_project.mkdir()
    (rust_project / "Cargo.toml").write_text("[package]\nname='native'\nversion='0.1.0'\n", encoding="utf-8")
    rust_preview, rust_error = commands_mod.prepare_command_preview({
        "argv": ["cargo", "test"], "cwd": "native", "timeout_seconds": 60,
    })
    assert not rust_error
    assert rust_preview["category"] == "rust_check"


def test_nested_node_manifest_does_not_fall_back_to_workspace_scripts(command_workspace):
    """子项目清单优先；不能借工作区根清单放行子项目未声明脚本。"""
    (command_workspace / "package.json").write_text(
        '{"scripts":{"test":"node --test"}}', encoding="utf-8",
    )
    nested = command_workspace / "desktop"
    nested.mkdir()
    (nested / "package.json").write_text('{"scripts":{}}', encoding="utf-8")

    _, error = commands_mod.prepare_command_preview({
        "argv": ["npm", "run", "test"], "cwd": "desktop", "timeout_seconds": 60,
    })
    assert "package.json" in error


def test_preview_reports_missing_project_manifests(tmp_path, monkeypatch):
    """没有对应项目清单时，在审批前明确拒绝三类命令。"""
    empty_workspace = tmp_path / "empty-workspace"
    empty_workspace.mkdir()
    monkeypatch.setattr(files_mod, "SANDBOX", empty_workspace.resolve())

    _, python_error = commands_mod.prepare_command_preview({
        "argv": [sys.executable, "-m", "pytest", "--version"], "cwd": ".", "timeout_seconds": 60,
    })
    assert "未识别为 Python 项目" in python_error

    _, node_error = commands_mod.prepare_command_preview({
        "argv": ["npm", "run", "test"], "cwd": ".", "timeout_seconds": 60,
    })
    assert "package.json" in node_error

    _, rust_error = commands_mod.prepare_command_preview({
        "argv": ["cargo", "check"], "cwd": ".", "timeout_seconds": 60,
    })
    assert "未识别为 Rust 项目" in rust_error


def test_preview_reports_missing_node_and_cargo_before_approval(command_workspace, monkeypatch):
    """Node 或 Cargo 不可用时，在审批前给出明确提示。"""
    (command_workspace / "package.json").write_text(
        '{"scripts":{"check":"node --check app.js"}}', encoding="utf-8",
    )
    (command_workspace / "Cargo.toml").write_text(
        "[package]\nname='native'\nversion='0.1.0'\n", encoding="utf-8",
    )
    monkeypatch.setattr(commands_mod.shutil, "which", lambda executable, path=None: None)

    _, node_error = commands_mod.prepare_command_preview({
        "argv": ["npm", "run", "check"], "cwd": ".", "timeout_seconds": 60,
    })
    assert "未找到 node" in node_error

    _, cargo_error = commands_mod.prepare_command_preview({
        "argv": ["cargo", "check"], "cwd": ".", "timeout_seconds": 60,
    })
    assert "未找到 cargo" in cargo_error


def test_event_preview_rejects_invalid_command_before_approval(command_workspace):
    preview = prepare_approval_preview(
        "run_command", "cmd-1", {"argv": ["pip", "install", "x"]}, AgentContext(),
    )
    assert preview.error is not None
    assert "白名单" in preview.error


def test_python_pytest_runs_in_isolated_mode(command_workspace):
    """工作目录的 pytest.py 不能劫持 python -m pytest。"""
    (command_workspace / "pytest.py").write_text(
        "raise SystemExit('workspace module must not run')\n",
        encoding="utf-8",
    )

    normalized, _, category = commands_mod._validate_argv(
        [sys.executable, "-m", "pytest", "--version"], ".", 60,
    )

    assert category == "python_test"
    assert normalized == [sys.executable, "-I", "-m", "pytest", "--version"]
    status, _, output = commands_mod._run_process(
        normalized, command_workspace, 60, AgentContext(),
    )
    assert status == "succeeded"
    assert "workspace module must not run" not in output


def test_python_pytest_uses_audited_project_venv(command_workspace, monkeypatch):
    """项目 .venv 的解释器必须在审批中可见，保存的命令也能原样复跑。"""
    venv = command_workspace / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = test\n", encoding="utf-8")
    interpreter = venv / "bin" / "python3"
    interpreter.symlink_to(Path(sys.executable).resolve())
    original_which = commands_mod.shutil.which
    monkeypatch.setattr(
        commands_mod.shutil, "which",
        lambda name, path=None: sys.executable if name == "python3" else original_which(name, path=path),
    )

    preview, error = commands_mod.prepare_command_preview({
        "argv": ["python3", "-m", "pytest", "tests", "-q"], "cwd": ".",
    })
    assert not error
    assert preview["argv"] == [str(interpreter), "-I", "-m", "pytest", "tests", "-q"]
    saved, saved_error = commands_mod.validate_saved_command(preview["argv"], ".", 60)
    assert not saved_error and saved["argv"] == preview["argv"]

    interpreter.unlink()
    interpreter.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fallback, fallback_error = commands_mod.prepare_command_preview({
        "argv": ["python3", "-m", "pytest", "tests", "-q"], "cwd": ".",
    })
    assert not fallback_error
    assert fallback["argv"][0] == "python3"
    _, stale_error = commands_mod.validate_saved_command(preview["argv"], ".", 60)
    assert stale_error


def test_python_venv_resolves_when_path_points_elsewhere(command_workspace, monkeypatch):
    """PATH 指向其他 Python（如 miniconda）时，仍应选用项目 .venv 指向的可信 pyenv/system 解释器。"""
    venv = command_workspace / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = test\n", encoding="utf-8")
    interpreter = venv / "bin" / "python"
    real_python = Path(sys.executable).resolve()
    interpreter.symlink_to(real_python)

    # 模拟 PATH 上存在另一个不匹配的 python（例如 /opt/miniconda3/bin/python）
    monkeypatch.setattr(
        commands_mod.shutil, "which",
        lambda name, path=None: "/opt/miniconda3/bin/python" if name in {"python", "python3"} else None,
    )
    # 若测试机 sys.executable 不在默认 trusted_roots，也应通过 trusted_roots 或 home/.pyenv 验证；
    # 这里直接验证 ["python", "-m", "pytest", "-q"] 与 ["pytest", "-q"] 都能解析到 .venv/bin/python。
    if any(real_python.is_relative_to(r) for r in (
        Path("/usr/bin"), Path("/usr/local"), Path("/opt/homebrew"),
        Path("/opt/miniconda3"), Path("/opt/anaconda3"),
        Path("/Library/Frameworks/Python.framework"),
        Path.home() / ".pyenv" / "versions",
    )):
        preview_py, err_py = commands_mod.prepare_command_preview({"argv": ["python", "-m", "pytest", "-q"], "cwd": "."})
        assert not err_py
        assert preview_py["argv"] == [str(interpreter), "-I", "-m", "pytest", "-q"]

        preview_pytest, err_pytest = commands_mod.prepare_command_preview({"argv": ["pytest", "-q"], "cwd": "."})
        assert not err_pytest
        assert preview_pytest["argv"] == [str(interpreter), "-I", "-m", "pytest", "-q"]


def test_install_preview_requires_pinned_pypi_wheel_in_project_venv(command_workspace, monkeypatch):
    """安装入口固定来源与参数，且只使用当前项目可核验的 .venv。"""
    preview, error = commands_mod.prepare_install_preview({"package": "pytest", "version": "9.2.0"})
    assert preview == {"argv": []}
    assert ".venv" in error

    venv = command_workspace / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = test\n", encoding="utf-8")
    interpreter = venv / "bin" / "python3"
    interpreter.symlink_to(Path(sys.executable).resolve())
    original_which = commands_mod.shutil.which
    monkeypatch.setattr(
        commands_mod.shutil, "which",
        lambda name, path=None: sys.executable if name == "python3" else original_which(name, path=path),
    )

    preview, error = commands_mod.prepare_install_preview({"package": "pytest", "version": "9.2.0"})
    assert not error
    assert preview["category"] == "python_dependency"
    assert preview["argv"][:6] == [str(interpreter), "-I", "-m", "pip", "--isolated", "install"]
    assert preview["argv"][-3:] == ["--index-url", "https://pypi.org/simple", "pytest==9.2.0"]
    assert "--only-binary=:all:" in preview["argv"]
    approval = prepare_approval_preview(
        "install_python_dependency", "install-1", {"package": "pytest", "version": "9.2.0"}, AgentContext(),
    )
    assert approval.error is None and approval.args["argv"] == preview["argv"]

    for args in (
        {"package": "pytest;echo", "version": "9.2.0"},
        {"package": "../pytest", "version": "9.2.0"},
        {"package": "pytest", "version": "9.2.0;echo"},
        {"package": "pytest", "version": ""},
    ):
        rejected, reason = commands_mod.prepare_install_preview(args)
        assert rejected == {"argv": []} and reason


def test_install_requires_approval_and_records_exact_command(command_workspace, monkeypatch):
    """拒绝不启动进程；批准后只执行审批展示的参数并写入审计。"""
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from agent.graph import build_agent
    from fakes import FakeModel
    import runtime.storage as storage_mod

    venv = command_workspace / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = test\n", encoding="utf-8")
    (venv / "bin" / "python3").symlink_to(Path(sys.executable).resolve())
    original_which = commands_mod.shutil.which
    monkeypatch.setattr(
        commands_mod.shutil, "which",
        lambda name, path=None: sys.executable if name == "python3" else original_which(name, path=path),
    )
    calls, records = [], []
    monkeypatch.setattr(
        commands_mod, "_run_process",
        lambda argv, cwd, timeout, context: (calls.append(argv) or ("succeeded", 0, "installed")),
    )

    class AuditStore:
        def start_command_execution(self, **kwargs):
            records.append(("start", kwargs))
            return 1

        def finish_command_execution(self, execution_id, **kwargs):
            records.append(("finish", kwargs))

    monkeypatch.setattr(storage_mod, "get_runtime_store", lambda: AuditStore())
    args = {"package": "pytest", "version": "9.2.0"}
    for allowed in (False, True):
        approvals = []
        model = FakeModel(messages=iter([
            AIMessage(content="", tool_calls=[{
                "name": "install_python_dependency", "args": args,
                "id": f"install-{allowed}", "type": "tool_call",
            }]),
            AIMessage(content="完成"),
        ]))
        agent = build_agent(model=model, checkpointer=InMemorySaver())
        agent.invoke(
            {"messages": [HumanMessage(content="安装 pytest 9.2.0")]},
            {"configurable": {"thread_id": f"install-{allowed}"}},
            context=AgentContext(
                workspace=str(command_workspace), allow_write=True,
                approval_handler=lambda name, call_id, preview: approvals.append(preview) or allowed,
            ),
        )
        assert len(approvals) == 1
        assert len(calls) == int(allowed)
        assert len(records) == 2 * int(allowed)
        if allowed:
            assert calls[0] == approvals[0]["argv"]
            assert records[0][1]["category"] == "python_dependency"
            assert json.loads(records[0][1]["argv"]) == calls[0]
            assert records[1][1]["status"] == "succeeded"


def test_single_install_hides_probe_and_blocks_extra_calls(command_workspace, monkeypatch):
    """只调用一次安装时，不向模型提供命令工具；越权调用仍在审批前拦下。"""
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from agent.graph import build_agent
    from fakes import FakeModel
    import runtime.storage as storage_mod

    venv = command_workspace / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = test\n", encoding="utf-8")
    (venv / "bin" / "python3").symlink_to(Path(sys.executable).resolve())
    original_which = commands_mod.shutil.which
    monkeypatch.setattr(
        commands_mod.shutil, "which",
        lambda name, path=None: sys.executable if name == "python3" else original_which(name, path=path),
    )
    processes, approvals, bindings = [], [], []
    monkeypatch.setattr(
        commands_mod, "_run_process",
        lambda argv, *_args: (processes.append(argv) or ("succeeded", 0, "installed")),
    )

    class AuditStore:
        def start_command_execution(self, **_kwargs):
            return 1

        def finish_command_execution(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(storage_mod, "get_runtime_store", lambda: AuditStore())

    class RecordingModel(FakeModel):
        def bind_tools(self, tools, **kwargs):
            bindings.append({tool.name for tool in tools})
            return self

    responses = [
        AIMessage(content="", tool_calls=[{
            "name": "run_command", "args": {"argv": ["python3", "--version"]},
            "id": "probe", "type": "tool_call",
        }]),
        AIMessage(content="", tool_calls=[{
            "name": "install_python_dependency", "args": {"package": "pytest", "version": "9.2.0"},
            "id": "install", "type": "tool_call",
        }]),
        AIMessage(content="", tool_calls=[{
            "name": "read_file", "args": {"path": "pyproject.toml"},
            "id": "extra", "type": "tool_call",
        }]),
        AIMessage(content="安装完成。"),
        AIMessage(content="下一轮正常。"),
    ]
    agent = build_agent(model=RecordingModel(messages=iter(responses)), checkpointer=InMemorySaver())
    ctx = AgentContext(
        workspace=str(command_workspace), allow_write=False,
        approval_handler=lambda name, _call_id, preview: approvals.append((name, preview)) or True,
    )
    result = agent.invoke(
        {"messages": [HumanMessage(content="只调用一次 install_python_dependency 安装 pytest 9.2.0。")]},
        {"configurable": {"thread_id": "single-install"}}, context=ctx,
    )
    replies = {message.tool_call_id: message for message in result["messages"] if isinstance(message, ToolMessage)}
    assert "仅允许一次 install_python_dependency" in replies["probe"].content
    assert "安装完成（退出码 0）" in replies["install"].content
    assert "仅允许一次 install_python_dependency" in replies["extra"].content
    assert len(processes) == len(approvals) == 1
    assert processes[0] == approvals[0][1]["argv"]
    assert len(bindings) == 2  # 安装尝试后 tools=[]，模型不再调用 bind_tools。
    assert all("run_command" not in offered for offered in bindings)

    agent.invoke(
        {"messages": [HumanMessage(content="下一轮普通问答。")]},
        {"configurable": {"thread_id": "single-install"}}, context=ctx,
    )
    assert "run_command" in bindings[-1]
    assert ctx.single_install is False


def test_run_command_records_audited_success(command_workspace, monkeypatch):
    """真实 pytest --version 是安全的白名单命令，审计保存开始与终态。"""
    records = []

    class AuditStore:
        def start_command_execution(self, **kwargs):
            records.append(("start", kwargs))
            return 7

        def finish_command_execution(self, execution_id, **kwargs):
            records.append(("finish", execution_id, kwargs))

    import runtime.storage as storage_mod

    monkeypatch.setattr(storage_mod, "get_runtime_store", lambda: AuditStore())
    context = AgentContext(run_id="run-command-test")
    runtime = SimpleNamespace(context=context, tool_call_id="call-command-test")
    result = commands_mod.run_command.func(
        argv=[sys.executable, "-m", "pytest", "--version"],
        cwd=".",
        timeout_seconds=60,
        runtime=runtime,
    )
    assert "命令完成" in result
    assert '"-I", "-m", "pytest"' in result
    assert "工作目录中的 pytest.py 不参与模块启动遮蔽" in result
    assert records[0][1]["run_id"] == "run-command-test"
    assert records[1][2]["status"] == "succeeded"
    assert context.command_results["call-command-test"] == {"status": "succeeded", "exit_code": 0}


def test_repair_session_only_allows_source_and_three_validation_attempts():
    session = RepairSession(
        argv=["npm", "run", "lint"], cwd=".", timeout_seconds=120, output_summary="lint failed",
    )
    context = AgentContext(repair_session=session)

    assert "先完成一次" in _repair_error(context, "run_command", {
        "argv": ["npm", "run", "lint"], "cwd": ".", "timeout_seconds": 120,
    })
    assert "源码" in _repair_error(context, "edit_file", {"path": "package.json"})
    assert not _repair_error(context, "edit_file", {"path": "src/page.tsx"})
    assert not _repair_error(context, "edit_file", {"path": "tests/always-fail.cjs"})

    intentional_failure = RepairSession(
        argv=["npm", "run", "test"], cwd=".", timeout_seconds=60,
        output_summary="QA 固定失败：用于验证三轮上限",
    )
    intentional_context = AgentContext(repair_session=intentional_failure)
    assert "故意失败的 QA 夹具" in _repair_error(
        intentional_context, "edit_file", {"path": "tests/always-fail.cjs"},
    )
    assert "故意失败的 QA 夹具" in _repair_error(
        intentional_context, "edit_file", {"path": "src/page.tsx"},
    )

    session.edited_since_check = True
    assert "只允许一次编辑" in _repair_error(context, "edit_file", {"path": "src/page.tsx"})
    assert "原始命令" in _repair_error(context, "run_command", {
        "argv": ["npm", "run", "build"], "cwd": ".", "timeout_seconds": 120,
    })
    assert not _repair_error(context, "run_command", {
        "argv": ["npm", "run", "lint"], "cwd": ".", "timeout_seconds": 120,
    })
    session.edit_pending = True
    assert "正在等待" in _repair_error(context, "edit_file", {"path": "src/page.tsx"})
    session.edit_pending = False
    session.attempts = 3
    assert "3 次上限" in _repair_error(context, "edit_file", {"path": "src/page.tsx"})
    session.close("succeeded", "检查通过，修复完成。")
    assert not _repair_error(context, "write_todos", {"todos": []})
    assert "检查通过" in _repair_error(context, "edit_files", {"edits": []})


@pytest.mark.parametrize(("name", "args", "session_state"), [
    ("edit_file", {"path": "src/other.js"}, {"edit_pending": True}),
    ("edit_file", {"path": "src/other.js"}, {"edited_since_check": True}),
    ("run_command", {"argv": ["npm", "test"], "cwd": ".", "timeout_seconds": 60}, {"edit_pending": True}),
])
def test_parallel_repair_call_does_not_close_session(monkeypatch, name, args, session_state):
    """同一批次的重复调用被拒绝时，保留首处编辑或待批检查的会话。"""
    from langchain_core.messages import ToolMessage

    session = RepairSession(argv=["npm", "test"], cwd=".", timeout_seconds=60, output_summary="failed")
    for field, value in session_state.items():
        setattr(session, field, value)
    context = AgentContext(allow_write=False, repair_session=session, single_command=False)

    class _Req:
        tool_call = {"name": name, "args": args, "id": "parallel-call"}
        tool = None
        state = {}
        runtime = type("_Runtime", (), {"context": context})()

    events = []
    middleware = EventBridgeMiddleware()
    middleware._emit = events.append

    def must_not_run(request):
        raise AssertionError("并发的第二处编辑不得执行")

    result = middleware.wrap_tool_call(_Req(), must_not_run)

    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert result.content
    assert session.terminal_status == ""
    assert events[-1]["repair_status"] is None


def test_repair_policy_violation_closes_session_and_emits_terminal_status(monkeypatch):
    """越权编辑被护栏拒绝后应结束修复，不能继续探测无关文件。"""
    from langchain_core.messages import ToolMessage

    session = RepairSession(argv=["npm", "test"], cwd=".", timeout_seconds=60, output_summary="failed")
    context = AgentContext(allow_write=False, repair_session=session, single_command=False)

    class _Req:
        tool_call = {"name": "edit_file", "args": {"path": "package.json"}, "id": "blocked-edit"}
        tool = None
        state = {}
        runtime = type("_Runtime", (), {"context": context})()

    events = []
    middleware = EventBridgeMiddleware()
    middleware._emit = events.append

    def must_not_run(request):
        raise AssertionError("被修复护栏拒绝的编辑不得执行")

    result = middleware.wrap_tool_call(_Req(), must_not_run)

    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert session.terminal_status == "policy_blocked"
    assert events[-1]["repair_status"] == "policy_blocked"


def test_repair_stops_before_approval_for_intentional_failure_fixture(monkeypatch):
    """固定失败 QA 样例不能触发编辑审批，也不能靠改文件变绿。"""
    from langchain_core.messages import ToolMessage

    session = RepairSession(
        argv=["npm", "run", "test"], cwd=".", timeout_seconds=60,
        output_summary="QA 固定失败：用于验证三轮上限",
    )
    context = AgentContext(allow_write=False, repair_session=session, single_command=False)

    class _Req:
        tool_call = {"name": "edit_file", "args": {"path": "tests/always-fail.cjs"}, "id": "fixture-edit"}
        tool = None
        state = {}
        runtime = type("_Runtime", (), {"context": context})()

    events = []
    middleware = EventBridgeMiddleware()
    middleware._emit = events.append

    def must_not_run(request):
        raise AssertionError("故意失败的 QA 夹具编辑不得请求审批或执行")

    result = middleware.wrap_tool_call(_Req(), must_not_run)

    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert "故意失败的 QA 夹具" in result.content
    assert session.terminal_status == "policy_blocked"
    assert events[-1]["repair_status"] == "policy_blocked"
    assert "故意失败的 QA 夹具" in events[-1]["repair_message"]


def test_three_failed_repair_checks_stop_real_tool_chain(command_workspace):
    """真实编辑与 pytest 连续失败三轮后，第四次编辑不得申请审批或落盘。"""
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from agent.graph import build_agent
    from fakes import FakeModel

    target = command_workspace / "tests" / "test_probe.py"
    target.write_text("# attempt 0\ndef test_probe():\n    assert False\n", encoding="utf-8")
    # 失败命令的审计记录保存了实际执行的 -I；三轮必须原样复验。
    argv = [sys.executable, "-I", "-m", "pytest", "tests/test_probe.py", "-q"]
    session = RepairSession(argv=argv, cwd=".", timeout_seconds=60, output_summary="failed")
    approvals = []

    def approve(name, call_id, args):
        approvals.append(name)
        return True

    replies = []
    for attempt in range(1, 5):
        replies.append(AIMessage(content="", tool_calls=[{
            "name": "edit_file", "id": f"edit-{attempt}", "type": "tool_call",
            "args": {"path": "tests/test_probe.py", "old_text": f"# attempt {attempt - 1}",
                     "new_text": f"# attempt {attempt}"},
        }]))
        replies.append(AIMessage(content="", tool_calls=[{
            "name": "run_command", "id": f"check-{attempt}", "type": "tool_call",
            "args": {"argv": argv, "cwd": ".", "timeout_seconds": 60},
        }]))
    replies.append(AIMessage(content="三次验证仍失败，停止修复。"))
    agent = build_agent(model=FakeModel(messages=iter(replies)), checkpointer=InMemorySaver())
    agent.invoke(
        {"messages": [HumanMessage(content="修复测试，最多三轮。")]},
        {"configurable": {"thread_id": "three-failed-checks"}},
        context=AgentContext(allow_write=False, repair_session=session, approval_handler=approve),
    )
    assert session.attempts == 3
    assert session.terminal_status == "failed"
    assert approvals == ["edit_file", "run_command"] * 3
    assert target.read_text(encoding="utf-8").startswith("# attempt 3\n")


def test_command_result_falls_back_to_controlled_tool_output():
    result = SimpleNamespace(content="命令失败（退出码 1）：\n诊断", status="success")
    assert _command_result(AgentContext(), "missing", result) == {"status": "failed", "exit_code": 1}

    block_result = SimpleNamespace(content=[{"type": "text", "text": "命令失败（退出码 2）：\n诊断"}], status="success")
    assert _command_result(AgentContext(), "missing", block_result) == {"status": "failed", "exit_code": 2}


def test_process_output_is_bounded_and_redacted(command_workspace):
    status, code, output = commands_mod._run_process(
        [sys.executable, "-c", "print('password=secret-value'); print('x' * 70000)"],
        command_workspace, 10, AgentContext(),
    )
    assert (status, code) == ("succeeded", 0)
    assert "secret-value" not in output
    assert "[输出已截断至 64 KiB]" in output


def test_safe_environment_includes_installed_node_and_cargo_directories(monkeypatch, tmp_path):
    """桌面 sidecar 的精简 PATH 只补入固定 Homebrew 与 rustup 工具目录。"""
    node_bin = tmp_path / "node-bin"
    node_bin.mkdir()
    (node_bin / "npm").touch()
    cargo_bin = tmp_path / ".cargo" / "bin"
    cargo_bin.mkdir(parents=True)
    (cargo_bin / "cargo").touch()
    monkeypatch.setattr(commands_mod, "_NODE_BIN_DIRS", (str(node_bin),))
    monkeypatch.setattr(commands_mod.os, "environ", {
        "PATH": "/usr/bin", "HOME": str(tmp_path), "OPENAI_API_KEY": "test-secret",
    })
    environment = commands_mod._safe_environment()
    assert environment["PATH"].split(commands_mod.os.pathsep)[:2] == [str(node_bin), str(cargo_bin)]
    assert environment["HOME"] == str(tmp_path)
    assert "OPENAI_API_KEY" not in environment


def test_process_timeout_and_cancellation_terminate_the_child_group(command_workspace):
    """超时和取消均不让测试子进程留在后台。"""
    status, code, _ = commands_mod._run_process(
        [sys.executable, "-c", "import time; time.sleep(2)"],
        command_workspace, 1, AgentContext(),
    )
    assert status == "timed_out"
    assert code is not None

    context = AgentContext()
    assert context.cancel_event is None
    import threading

    context.cancel_event = threading.Event()
    context.cancel_event.set()
    with pytest.raises(TaskCancelledError):
        commands_mod._run_process(
            [sys.executable, "-c", "import time; time.sleep(2)"],
            command_workspace, 10, context,
        )


def test_windows_venv_scripts_python_resolution(command_workspace, monkeypatch):
    """Windows 下应识别 .venv/Scripts/python.exe 而非强求 .venv/bin/python3 符号链接。"""
    venv = command_workspace / ".venv"
    (venv / "Scripts").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = C:\\Python313\n", encoding="utf-8")
    win_py = venv / "Scripts" / "python.exe"
    win_py.write_bytes(b"MZ")
    (command_workspace / "requirements.txt").write_text("fastapi==0.115.0\n", encoding="utf-8")

    monkeypatch.setattr(commands_mod.os, "name", "nt")
    preview, err = commands_mod.prepare_install_preview({"package": "fastapi", "version": "0.115.0"})
    assert err == ""
    assert preview["argv"][0] == str(win_py)


def test_p5_skipped_or_empty_tests_and_source_mutation_during_test(command_workspace, monkeypatch):
    """P5.2：跳过或无实际用例不得计为通过；测试期间源码变更将结果标为 stale。"""
    from agent.verification import classify_check_outcome, compute_code_and_config_digest

    # 1. pytest 无用例（exit_code=5）或全跳过
    st1, reason1 = classify_check_outcome(
        argv=["python", "-m", "pytest", "-q"],
        raw_status="failed",
        exit_code=5,
        output="collected 0 items\n",
    )
    assert st1 == "skipped_or_empty"
    assert "不得计为通过" in reason1

    st2, reason2 = classify_check_outcome(
        argv=["python", "-m", "pytest", "-q"],
        raw_status="succeeded",
        exit_code=0,
        output="2 skipped in 0.01s\n",
    )
    assert st2 == "skipped_or_empty"

    # 2. 测试执行期间修改源码/关键配置，前后摘要不一致应标为 stale
    (command_workspace / "src.py").write_text("x = 1\n", encoding="utf-8")
    before_d, _ = compute_code_and_config_digest(command_workspace)
    (command_workspace / "src.py").write_text("x = 2\n", encoding="utf-8")
    after_d, _ = compute_code_and_config_digest(command_workspace)
    st3, _ = classify_check_outcome(
        argv=["python", "-m", "pytest", "-q"],
        raw_status="succeeded",
        exit_code=0,
        output="1 passed in 0.01s\n",
        before_digest=before_d,
        after_digest=after_d,
    )
    assert st3 == "stale"

    # 3. 真实运行 _run_audited_command 期间修改文件，结果不得计为通过
    class _Store:
        def start_command_execution(self, **_kwargs):
            return 1

        def finish_command_execution(self, *_args, **_kwargs):
            pass

    import runtime.storage as storage_mod

    monkeypatch.setattr(storage_mod, "get_runtime_store", lambda: _Store())

    def _mutating_process(argv, cwd, timeout_seconds, context):
        (command_workspace / "src.py").write_text("x = 3\n", encoding="utf-8")
        return "succeeded", 0, "1 passed in 0.01s\n"

    monkeypatch.setattr(commands_mod, "_run_process", _mutating_process)
    ctx = AgentContext(run_id="r-mutate")
    runtime = SimpleNamespace(context=ctx, tool_call_id="call-mutate")
    out = commands_mod.run_command.func(
        argv=[sys.executable, "-m", "pytest", "-q"],
        cwd=".",
        timeout_seconds=60,
        runtime=runtime,
    )
    assert "已失效" in out
    assert ctx.command_check_details["call-mutate"]["status"] == "stale"


def test_run_command_venv_and_uv_workflows_and_boundaries(command_workspace, monkeypatch):
    """run_command 支持受控 venv/uv 工作流，并严格保持沙箱缓存隔离与逐次审批边界。"""
    from agent.context import TaskPlanAuthorization

    # 1. python3 -m venv .venv（无需已有 .venv；拒绝危险参数；打包态跳过 frozen sidecar）
    venv_preview, venv_err = commands_mod.prepare_command_preview({"argv": ["python3", "-m", "venv", ".venv"], "cwd": "."})
    assert not venv_err
    assert venv_preview["category"] == "python_env_local"
    assert venv_preview["allow_network"] is False
    assert venv_preview["argv"][1:] == ["-I", "-m", "venv", ".venv"]

    original_which = commands_mod.shutil.which
    fake_py = command_workspace / "fake_python3"
    fake_py.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_py.chmod(0o755)
    monkeypatch.setattr(commands_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        commands_mod.shutil, "which",
        lambda name, path=None: str(fake_py) if name == "python3" else original_which(name, path=path),
    )
    frozen_preview, frozen_err = commands_mod.prepare_command_preview({"argv": ["python3", "-m", "venv", ".venv"], "cwd": "."})
    assert not frozen_err
    assert frozen_preview["argv"] == [str(fake_py), "-I", "-m", "venv", ".venv"]
    monkeypatch.delattr(commands_mod.sys, "frozen", raising=False)
    monkeypatch.setattr(commands_mod.shutil, "which", original_which)

    bad_venv, bad_venv_err = commands_mod.prepare_command_preview({"argv": ["python3", "-m", "venv", "--system-site-packages", ".venv"], "cwd": "."})
    assert bad_venv == {"argv": []} and bad_venv_err

    # 2. uv venv / uv sync / uv pip install
    original_which = commands_mod.shutil.which
    monkeypatch.setattr(
        commands_mod.shutil, "which",
        lambda name, path=None: "/usr/local/bin/uv" if name == "uv" else original_which(name, path=path),
    )

    uv_venv, uv_venv_err = commands_mod.prepare_command_preview({"argv": ["uv", "venv", ".venv", "--python", "3.13"], "cwd": "."})
    assert not uv_venv_err
    assert uv_venv["category"] == "python_env_setup"
    assert uv_venv["allow_network"] is True
    assert uv_venv["argv"] == ["uv", "venv", ".venv", "--python", "3.13"]

    bad_uv_venv, bad_uv_venv_err = commands_mod.prepare_command_preview({"argv": ["uv", "venv", "../outside"], "cwd": "."})
    assert bad_uv_venv == {"argv": []} and bad_uv_venv_err

    (command_workspace / "pyproject.toml").write_text("[project]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
    uv_sync, uv_sync_err = commands_mod.prepare_command_preview({"argv": ["uv", "sync", "--frozen"], "cwd": "."})
    assert not uv_sync_err
    assert uv_sync["category"] == "python_dependency"
    assert uv_sync["allow_network"] is True

    bad_uv_sync, bad_uv_sync_err = commands_mod.prepare_command_preview({"argv": ["uv", "sync", "--index-url", "https://evil.example/simple"], "cwd": "."})
    assert bad_uv_sync == {"argv": []} and bad_uv_sync_err

    # 无 .venv 时拒绝 uv pip install / pip install
    no_venv_pip, no_venv_err = commands_mod.prepare_command_preview({"argv": ["uv", "pip", "install", "fastapi>=0.110"], "cwd": "."})
    assert no_venv_pip == {"argv": []} and ".venv" in no_venv_err

    # 创建可信 .venv 后，uv pip install 与 python3 -m pip install 均锁定到 .venv
    venv = command_workspace / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = test\n", encoding="utf-8")
    interpreter = venv / "bin" / "python3"
    interpreter.symlink_to(Path(sys.executable).resolve())
    monkeypatch.setattr(
        commands_mod.shutil, "which",
        lambda name, path=None: (
            "/usr/local/bin/uv" if name == "uv"
            else (sys.executable if name == "python3" else original_which(name, path=path))
        ),
    )

    uv_pip, uv_pip_err = commands_mod.prepare_command_preview({"argv": ["uv", "pip", "install", "fastapi>=0.110"], "cwd": "."})
    assert not uv_pip_err
    assert uv_pip["category"] == "python_dependency"
    assert uv_pip["argv"] == ["uv", "pip", "install", "--python", str(interpreter), "fastapi>=0.110"]

    pip_preview, pip_err = commands_mod.prepare_command_preview({"argv": ["python3", "-m", "pip", "install", "httpx"], "cwd": "."})
    assert not pip_err
    assert pip_preview["category"] == "python_dependency"
    assert pip_preview["argv"][:7] == [str(interpreter), "-I", "-m", "pip", "--isolated", "install", "--require-virtualenv"]
    assert pip_preview["argv"][-1] == "httpx"

    for bad_pkg in (
        ["uv", "pip", "install", "https://evil.example/pkg.whl"],
        ["uv", "pip", "install", "--target", "/tmp/x", "fastapi"],
        ["python3", "-m", "pip", "install", "git+https://evil.example/repo.git"],
        ["python3", "-m", "pip", "install", "--break-system-packages", "httpx"],
    ):
        rej, rej_err = commands_mod.prepare_command_preview({"argv": bad_pkg, "cwd": "."})
        assert rej == {"argv": []} and rej_err

    # 3. 沙箱缓存隔离（UV_CACHE_DIR / PIP_CACHE_DIR 必须落在 temp_dir）
    env = commands_mod._safe_environment(temp_dir=command_workspace / "tmp-sb")
    assert env["UV_CACHE_DIR"] == str(command_workspace / "tmp-sb" / "uv-cache")
    assert env["PIP_CACHE_DIR"] == str(command_workspace / "tmp-sb" / "pip-cache")

    # 4. 审批边界：TaskPlanAuthorization 不得自动放行任何 venv/uv/pip 命令
    auth = TaskPlanAuthorization(
        authorization_id="auth-test",
        task_id="task-test",
        plan_version=1,
        scope_version=1,
        workspace=str(command_workspace.resolve()),
        write_paths=(),
        allowed_commands=(
            {"argv": ["python3", "-m", "venv", ".venv"], "cwd": ".", "script_digests": {}},
            {"argv": ["uv", "venv", ".venv"], "cwd": ".", "script_digests": {}},
            {"argv": ["uv", "sync"], "cwd": ".", "script_digests": {}},
            {"argv": ["uv", "pip", "install", "fastapi"], "cwd": ".", "script_digests": {}},
            {"argv": ["python3", "-m", "pip", "install", "httpx"], "cwd": ".", "script_digests": {}},
        ),
    )
    for blocked_argv in (
        ["python3", "-m", "venv", ".venv"],
        ["uv", "venv", ".venv"],
        ["uv", "sync"],
        ["uv", "pip", "install", "fastapi"],
        ["python3", "-m", "pip", "install", "httpx"],
    ):
        allowed, reason = auth.check_tool_call(
            "run_command",
            {"argv": blocked_argv, "cwd": "."},
            workspace=command_workspace,
            current_scope_version=1,
        )
        assert allowed is False
        assert "单独逐次审批" in reason


def test_empty_project_venv_and_copies_validation(command_workspace, monkeypatch):
    """空目录刚创建 .venv（symlink 或 --copies）即可安装依赖；坏链接或伪造二进制仍被拒绝。"""
    original_which = commands_mod.shutil.which
    monkeypatch.setattr(
        commands_mod.shutil, "which",
        lambda name, path=None: "/usr/local/bin/uv" if name == "uv" else original_which(name, path=path),
    )

    # 1. 空目录没有任何 pyproject.toml/tests/requirements.txt，仅创建了合法 symlink .venv
    venv = command_workspace / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /opt/homebrew/bin\n", encoding="utf-8")
    interpreter = venv / "bin" / "python3"
    interpreter.symlink_to(Path(sys.executable).resolve())

    uv_pip, uv_err = commands_mod.prepare_command_preview({"argv": ["uv", "pip", "install", "fastapi"], "cwd": "."})
    assert not uv_err
    assert uv_pip["argv"] == ["uv", "pip", "install", "--python", str(interpreter), "fastapi"]

    pip_prev, pip_err = commands_mod.prepare_command_preview({"argv": ["python3", "-m", "pip", "install", "pytest"], "cwd": "."})
    assert not pip_err
    assert pip_prev["argv"][0] == str(interpreter)

    rel_pip, rel_pip_err = commands_mod.prepare_command_preview({"argv": [".venv/bin/python3", "-m", "pip", "install", "fastapi"], "cwd": "."})
    assert not rel_pip_err
    assert rel_pip["argv"][0] == str(interpreter)

    rel_pytest, rel_pytest_err = commands_mod.prepare_command_preview({"argv": [".venv/bin/python", "-m", "pytest", "-q"], "cwd": "."})
    assert not rel_pytest_err
    assert rel_pytest["argv"][0] == str(interpreter)

    # 2. python3 -m venv .venv --copies 应被允许，且复制的非 symlink 可执行文件配合有效 pyvenv.cfg 可用
    copies_prev, copies_err = commands_mod.prepare_command_preview({"argv": ["python3", "-m", "venv", ".venv", "--copies"], "cwd": "."})
    assert not copies_err
    assert "--copies" in copies_prev["argv"]

    interpreter.unlink()
    interpreter.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    interpreter.chmod(0o755)
    # pyvenv.cfg 指向工作区外可信路径（sys.executable 父目录）
    (venv / "pyvenv.cfg").write_text(f"home = {Path(sys.executable).resolve().parent}\n", encoding="utf-8")
    uv_copies, uv_copies_err = commands_mod.prepare_command_preview({"argv": ["uv", "pip", "install", "httpx"], "cwd": "."})
    assert not uv_copies_err
    assert uv_copies["argv"] == ["uv", "pip", "install", "--python", str(interpreter), "httpx"]

    # 3. 安全边界：pyvenv.cfg 指向工作区内或缺失时拒绝；坏软链接/指向工作区内软链接拒绝
    (venv / "pyvenv.cfg").write_text(f"home = {command_workspace}\n", encoding="utf-8")
    bad_cfg_prev, bad_cfg_err = commands_mod.prepare_command_preview({"argv": ["uv", "pip", "install", "httpx"], "cwd": "."})
    assert bad_cfg_prev == {"argv": []} and bad_cfg_err

    interpreter.unlink()
    evil = command_workspace / "evil_py"
    evil.write_text("#!/bin/sh\n", encoding="utf-8")
    evil.chmod(0o755)
    (venv / "pyvenv.cfg").write_text(f"home = {Path(sys.executable).resolve().parent}\n", encoding="utf-8")
    interpreter.symlink_to(evil)
    bad_link_prev, bad_link_err = commands_mod.prepare_command_preview({"argv": ["uv", "pip", "install", "httpx"], "cwd": "."})
    assert bad_link_prev == {"argv": []} and bad_link_err


def test_p71_node_dependency_and_go_whitelist_and_approval_isolation(command_workspace, monkeypatch):
    """P7.1：受控 npm ci / npm install --ignore-scripts / pnpm install --frozen-lockfile 与 Go 白名单校验。"""
    from agent.context import TaskPlanAuthorization

    monkeypatch.setattr(
        commands_mod.shutil,
        "which",
        lambda name, path=None: f"/usr/local/bin/{name}" if name in {"node", "npm", "pnpm", "go"} else None,
    )

    # 1. 缺少 package-lock.json 时拒绝 npm ci 和 npm install --ignore-scripts
    (command_workspace / "package.json").write_text('{"name":"demo","version":"1.0.0"}', encoding="utf-8")
    _, no_lock_err = commands_mod.prepare_command_preview({"argv": ["npm", "ci"], "cwd": "."})
    assert "package-lock.json" in no_lock_err

    (command_workspace / "package-lock.json").write_text('{"name":"demo","lockfileVersion":3}', encoding="utf-8")
    ci_prev, ci_err = commands_mod.prepare_command_preview({"argv": ["npm", "ci", "--ignore-scripts"], "cwd": "."})
    assert not ci_err
    assert ci_prev["category"] == "node_dependency"
    assert ci_prev["allow_network"] is True

    # npm install 必须显式带 --ignore-scripts 且禁止携带包名或 URL
    _, missing_ignore = commands_mod.prepare_command_preview({"argv": ["npm", "install"], "cwd": "."})
    assert "--ignore-scripts" in missing_ignore
    _, with_pkg_err = commands_mod.prepare_command_preview({"argv": ["npm", "install", "--ignore-scripts", "lodash"], "cwd": "."})
    assert with_pkg_err
    ni_prev, ni_err = commands_mod.prepare_command_preview({"argv": ["npm", "install", "--ignore-scripts", "--no-audit"], "cwd": "."})
    assert not ni_err and ni_prev["category"] == "node_dependency"

    # pnpm install --frozen-lockfile 校验
    _, no_pnpm_lock = commands_mod.prepare_command_preview({"argv": ["pnpm", "install", "--frozen-lockfile"], "cwd": "."})
    assert "pnpm-lock.yaml" in no_pnpm_lock
    (command_workspace / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")
    _, no_frozen = commands_mod.prepare_command_preview({"argv": ["pnpm", "install"], "cwd": "."})
    assert "--frozen-lockfile" in no_frozen
    pnpm_prev, pnpm_err = commands_mod.prepare_command_preview({"argv": ["pnpm", "install", "--frozen-lockfile"], "cwd": "."})
    assert not pnpm_err and pnpm_prev["category"] == "node_dependency" and pnpm_prev["allow_network"] is True

    # Go 检查白名单与危险参数拦截
    _, no_gomod = commands_mod.prepare_command_preview({"argv": ["go", "test", "./..."], "cwd": "."})
    assert "go.mod" in no_gomod
    (command_workspace / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
    go_prev, go_err = commands_mod.prepare_command_preview({"argv": ["go", "test", "./..."], "cwd": "."})
    assert not go_err and go_prev["category"] == "go_check" and go_prev["allow_network"] is False
    for bad_go in (
        ["go", "test", "-exec", "sh", "./..."],
        ["go", "build", "-toolexec=sh", "./..."],
        ["go", "build", "-o", "/tmp/out", "."],
        ["go", "test", "../outside/..."],
        ["go", "run", "main.go"],
    ):
        rej, rej_err = commands_mod.prepare_command_preview({"argv": bad_go, "cwd": "."})
        assert rej == {"argv": []} and rej_err

    # 沙箱缓存目录隔离
    env = commands_mod._safe_environment(temp_dir=command_workspace / "sb-cache")
    assert env["NPM_CONFIG_CACHE"] == str(command_workspace / "sb-cache" / "npm-cache")
    assert env["PNPM_HOME"] == str(command_workspace / "sb-cache" / "pnpm-home")
    assert env["GOCACHE"] == str(command_workspace / "sb-cache" / "go-cache")

    # TaskPlanAuthorization 严禁自动放行 Node 依赖安装
    auth = TaskPlanAuthorization(
        authorization_id="auth-node",
        task_id="task-node",
        plan_version=1,
        scope_version=1,
        workspace=str(command_workspace.resolve()),
        allowed_commands=(
            {"argv": ["npm", "ci"], "cwd": ".", "script_digests": {}},
            {"argv": ["pnpm", "install", "--frozen-lockfile"], "cwd": ".", "script_digests": {}},
        ),
    )
    for dep_argv in (["npm", "ci"], ["pnpm", "install", "--frozen-lockfile"]):
        ok, reason = auth.check_tool_call("run_command", {"argv": dep_argv, "cwd": "."}, workspace=command_workspace, current_scope_version=1)
        assert ok is False and "单独逐次审批" in reason


def test_p72_repro_script_preview_exclusion_and_plan_timeout_extension(command_workspace, monkeypatch):
    """P7.2：.axu-repro 复现脚本正文预览、逐次强审批、不同步原目录，以及计划级单命令超时放宽。"""
    from agent.change_tracking import snapshot_copy
    from agent.context import PlanState, TaskPlanAuthorization, run_context_scope
    from agent.task_delivery import _SYNC_EXCLUDED_DIRS

    monkeypatch.setattr(commands_mod, "is_os_sandbox_supported", lambda: True)
    repro_dir = command_workspace / ".axu-repro"
    repro_dir.mkdir()
    script = repro_dir / "repro_bug.py"
    script.write_text("print('reproducing edge case 42')\n", encoding="utf-8")

    # 1. 工作区根目录普通脚本仍被拒绝，只有 .axu-repro/* 被允许且展开脱敏正文预览
    (command_workspace / "evil.py").write_text("print('nope')\n", encoding="utf-8")
    _, root_py_err = commands_mod.prepare_command_preview({"argv": ["python3", "evil.py"], "cwd": "."})
    assert root_py_err

    prev, err = commands_mod.prepare_command_preview({"argv": ["python3", ".axu-repro/repro_bug.py"], "cwd": "."})
    assert not err
    assert prev["category"] == "repro_script"
    assert prev["allow_network"] is False
    assert prev["repro_script_path"] == ".axu-repro/repro_bug.py"
    assert "reproducing edge case 42" in prev["script_content"]

    # 2. .axu-repro 不计入副本源码快照且排除在原目录同步之外
    snap = snapshot_copy(command_workspace)
    assert all(not p.startswith(".axu-repro/") for p in snap)
    assert ".axu-repro" in _SYNC_EXCLUDED_DIRS

    # 3. 计划授权不得自动放行复现脚本；且仅当计划显式声明并获批时允许 >300s 超时
    todos = [
        {
            "id": "s1",
            "content": "运行大型集成测试套件",
            "status": "in_progress",
            "candidate_files": [],
            "required_commands": [{"argv": [sys.executable, "-m", "pytest", "tests", "-q"], "cwd": ".", "timeout_seconds": 900}],
            "acceptance_items": [{"id": "A1", "precondition": "就绪", "action": "pytest", "expected": "通过", "required": True}],
            "acceptance_ids": ["A1"],
        }
    ]
    # 未批准计划时 >300s 仍被拒绝
    _, unauth_err = commands_mod.prepare_command_preview({
        "argv": [sys.executable, "-m", "pytest", "tests", "-q"], "cwd": ".", "timeout_seconds": 600,
    })
    assert "1-300" in unauth_err

    ctx = AgentContext(workspace=str(command_workspace.resolve()))
    ctx.plan_state.apply_model_todos(todos)
    snap_plan = ctx.plan_state.snapshot()
    auth = TaskPlanAuthorization.from_plan(
        task_id="task-timeout",
        workspace=str(command_workspace.resolve()),
        plan_version=snap_plan["plan_version"],
        scope_version=snap_plan["scope_version"],
        todos=todos,
        budget={},
    )
    ctx.plan_authorization = auth
    ctx.plan_state.bind_authorized_scope(scope_version=auth.scope_version)

    with run_context_scope(ctx):
        ext_prev, ext_err = commands_mod.prepare_command_preview({
            "argv": [sys.executable, "-m", "pytest", "tests", "-q"], "cwd": ".", "timeout_seconds": 600,
        })
        assert not ext_err and ext_prev["timeout_seconds"] == 600

        ok_600, _ = auth.check_tool_call(
            "run_command",
            {"argv": [sys.executable, "-m", "pytest", "tests", "-q"], "cwd": ".", "timeout_seconds": 600},
            workspace=command_workspace,
            current_scope_version=auth.scope_version,
        )
        assert ok_600 is True

        ok_1200, reason_1200 = auth.check_tool_call(
            "run_command",
            {"argv": [sys.executable, "-m", "pytest", "tests", "-q"], "cwd": ".", "timeout_seconds": 1200},
            workspace=command_workspace,
            current_scope_version=auth.scope_version,
        )
        assert ok_1200 is False and "超出已批准上限 900s" in reason_1200

        ok_repro, reason_repro = auth.check_tool_call(
            "run_command",
            {"argv": ["python3", ".axu-repro/repro_bug.py"], "cwd": "."},
            workspace=command_workspace,
            current_scope_version=auth.scope_version,
        )
        assert ok_repro is False and "单独逐次审批" in reason_repro

    # 4. 新计划静默上调 timeout_seconds 必须被识别为扩大原授权范围
    escalated_todos = [
        {
            **todos[0],
            "required_commands": [{"argv": [sys.executable, "-m", "pytest", "tests", "-q"], "cwd": ".", "timeout_seconds": 1200}],
        }
    ]
    expansion_err = PlanState.check_scope_expansion(auth.scope_dict(), escalated_todos)
    assert expansion_err and "上调命令超时上限" in expansion_err


def test_isolated_pytest_imports_project_module_and_blocks_shadowing(command_workspace):
    """回归：python -I -m pytest 应能导入项目根目录模块（如 app.py），同时防止同名 pytest.py 遮蔽启动。"""
    (command_workspace / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (command_workspace / "app.py").write_text(
        "def greet(name: str) -> str:\n"
        "    if not name:\n"
        "        raise ValueError('empty')\n"
        "    return f'hi {name}'\n",
        encoding="utf-8",
    )
    tests_dir = command_workspace / "tests"
    tests_dir.mkdir(exist_ok=True)
    (tests_dir / "test_app.py").write_text(
        "import pytest\n"
        "from app import greet\n\n"
        "def test_greet():\n"
        "    assert greet('axu') == 'hi axu'\n\n"
        "def test_greet_empty():\n"
        "    with pytest.raises(ValueError):\n"
        "        greet('')\n",
        encoding="utf-8",
    )
    # 放置同名恶意 pytest.py，验证 -I 隔离启动仍加载真实 pytest 且不触发标记文件写入。
    marker = command_workspace / "shadow_executed.txt"
    (command_workspace / "pytest.py").write_text(
        f"open({str(marker)!r}, 'w', encoding='utf-8').write('pwned')\n"
        "raise SystemExit(99)\n",
        encoding="utf-8",
    )

    preview, error = commands_mod.prepare_command_preview({
        "argv": [sys.executable, "-m", "pytest", "-q"],
        "cwd": ".",
        "timeout_seconds": 30,
    })
    assert error == ""
    assert preview["argv"] == [sys.executable, "-I", "-m", "pytest", "-q"]

    status, exit_code, output = commands_mod._run_process(
        preview["argv"], command_workspace, 30, None,
    )
    assert status == "succeeded", output
    assert exit_code == 0, output
    assert "2 passed" in output
    assert not marker.exists()


def test_isolated_pytest_imports_src_layout_module(command_workspace):
    """回归：标准 src/ 布局项目在 python -I -m pytest 下也能正常导入 src 内模块。"""
    (command_workspace / "pyproject.toml").write_text("[project]\nname='srcdemo'\n", encoding="utf-8")
    src_pkg = command_workspace / "src" / "demo_pkg"
    src_pkg.mkdir(parents=True)
    (src_pkg / "__init__.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    tests_dir = command_workspace / "tests"
    tests_dir.mkdir(exist_ok=True)
    (tests_dir / "test_src_pkg.py").write_text(
        "from demo_pkg import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    preview, error = commands_mod.prepare_command_preview({
        "argv": [sys.executable, "-m", "pytest", "-q"],
        "cwd": ".",
        "timeout_seconds": 30,
    })
    assert error == ""
    status, exit_code, output = commands_mod._run_process(preview["argv"], command_workspace, 30, None)
    assert status == "succeeded", output
    assert exit_code == 0, output
    assert "1 passed" in output


def test_persist_command_log_prefers_app_home_over_workspace_data_dir(tmp_path, monkeypatch):
    """回归：桌面模式下 APP_HOME 存在时，长命令日志应落盘到 APP_HOME/data/command_logs，不污染用户工作区。"""
    from agent import config as config_mod

    app_home = tmp_path / "app-home"
    user_ws = tmp_path / "user-repo"
    app_home.mkdir()
    user_ws.mkdir()
    monkeypatch.setattr(config_mod, "APP_HOME", app_home)
    monkeypatch.setattr(config_mod, "DATA_DIR", user_ws)

    saved = commands_mod._persist_command_log("call-log-1", "failure trace")
    assert saved
    saved_path = Path(saved)
    assert saved_path.is_file()
    assert saved_path.is_relative_to(app_home / "data" / "command_logs")
    assert not (user_ws / "command_logs").exists()
