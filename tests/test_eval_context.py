"""隔离上下文样本的判定边界。"""

from pathlib import Path

from evals.run_context_baseline import large_tool_output, long_conversation, workspace_switch


def test_context_probe_enforces_chat_budget_without_losing_other_boundaries(tmp_path: Path) -> None:
    """长历史应触发请求级预算压缩；工具清理、原始历史与工作区记忆隔离仍须通过。"""
    large = large_tool_output()
    chat = long_conversation()
    switch = workspace_switch(tmp_path)

    assert large["passed"] and large["checks"]["original_history_preserved"]
    assert chat["passed"] and chat["checks"]["input_within_32k"]
    assert chat["input_tokens_approx"] <= 32_000 < chat["original_tokens_approx"]
    assert chat["checks"]["current_instruction_present"]
    assert chat["checks"]["original_history_preserved"]
    assert switch["passed"]


def test_complex_approval_is_scoped_to_candidate_sources(tmp_path):
    from evals.run_complex_baseline import allowed, approvable_plan_paths

    project = tmp_path / "project"
    project.mkdir()
    (project / "link.py").symlink_to(tmp_path / "outside.py")
    assert allowed("edit_file", {"path": "main.py"}, project)
    assert allowed("write_file", {"path": "test_dates.py"}, project)
    (project / "test_events.py").write_text("def test_old(): pass\n")
    assert not allowed("edit_file", {"path": "test_events.py"}, project)
    assert not allowed("write_file", {"path": "test_events.py"}, project)
    assert allowed("edit_files", {"edits": [{"path": "main.py"}]}, project)
    assert not allowed("run_command", {"argv": ["python", "-m", "pytest"]}, project)
    assert approvable_plan_paths([{"candidate_files": ["main.py"],
                                  "required_commands": [{"argv": ["python", "-m", "pytest"], "cwd": "."}]}], project) == ("main.py",)
    assert approvable_plan_paths([{"candidate_files": ["test_events.py"]}], project) is None
    assert approvable_plan_paths([{"candidate_files": []}], project) is None
    from agent.context import TaskPlanAuthorization
    todos = [{"candidate_files": ["main.py"],
              "required_commands": [{"argv": ["python", "-m", "pytest"], "cwd": "."}]}]
    auth = TaskPlanAuthorization.from_plan(task_id="eval", workspace=str(project),
                                           plan_version=1, scope_version=1, todos=todos, budget={})
    auth.allowed_commands = ()
    assert auth.check_tool_call("edit_file", {"path": "main.py"},
                                workspace=project, current_scope_version=1)[0]
    assert not auth.check_tool_call("run_command", {"argv": ["python", "-m", "pytest"], "cwd": "."},
                                    workspace=project, current_scope_version=1)[0]
    for name in ("../outside.py", "link.py", "archive/records.py", "NOTES.md", ".env"):
        assert not allowed("edit_files", {"files": [{"path": "main.py"}, {"path": name}]}, project)


def test_complex_sampling_keeps_configuration_outside_project(tmp_path, monkeypatch):
    from evals import run_complex_baseline as runner

    def simulate(argv, *, env, **kwargs):
        assert "LLM_API_KEY" not in env
        home = Path(env["HOME"])
        assert Path(env["AUTOMATION_AGENT_HOME"]) == home / "state"
        assert Path(env["__CLI_DATA_DIR__"]) == home / "project"
        (home / "events").write_text("approved\nrejected\n")
        raise runner.subprocess.TimeoutExpired(argv, 300)

    monkeypatch.setattr(runner, "prepare_project", lambda path, case: path)
    monkeypatch.setattr(runner.subprocess, "run", simulate)
    row = runner.trial(tmp_path / "dates-1", "dates")
    assert row["status"] == "blocked" and row["usage"] is row["cost"] is None
    assert row["approved"] == row["rejected"] == 1
    assert row["takeover"] == row["restart_confirmed"] == 0


def test_complex_plan_resumes_in_isolated_copy_without_command_approval(tmp_path, monkeypatch):
    """单轮提交计划后，评测只预授权源码，并在同一 Agent 会话续跑。"""
    import json
    from types import SimpleNamespace

    from agent import graph
    from evals.complex_fixtures import prepare_project
    from evals.run_complex_baseline import digest, invoke_complex_case
    from evals.grade_complex import _snapshot

    home = tmp_path / "history-1"
    home.mkdir()
    project = prepare_project(home / "project", "history")
    initial = _snapshot(project)
    (home / "initial-snapshot.json").write_text(json.dumps(initial))
    calls = []

    class FakeAgent:
        def invoke(self, inputs, config, *, context):
            calls.append(config["configurable"]["thread_id"])
            if len(calls) == 1:
                context.plan_state.apply_model_todos([{
                    "id": "edit", "content": "修复历史筛选", "status": "pending",
                    "candidate_files": ["main.py"],
                    "required_commands": [{"argv": ["python", "-m", "pytest"], "cwd": "."}],
                }])
            else:
                assert context.isolated_copy is not None
                assert context.plan_authorization.check_tool_call(
                    "edit_file", {"path": "main.py"}, workspace=project,
                    current_scope_version=context.plan_state.scope_version,
                )[0]
                assert not context.plan_authorization.check_tool_call(
                    "run_command", {"argv": ["python", "-m", "pytest"], "cwd": "."},
                    workspace=project, current_scope_version=context.plan_state.scope_version,
                )[0]
            return {"messages": [SimpleNamespace(content="ok")]}

    monkeypatch.setattr(graph, "build_agent", lambda **kwargs: FakeAgent())
    error, _, _, candidate, resumed, http_status = invoke_complex_case(home, "history", project, lambda *_: False)
    assert error is None and http_status is None and resumed and len(calls) == 2 and calls[0] == calls[1]
    assert candidate != project and candidate.is_relative_to(home)
    assert digest(_snapshot(project)) == digest(initial)


def test_complex_callback_rejects_paths_outside_approved_plan(tmp_path, monkeypatch):
    """计划授权后，旧的逐次编辑白名单不能批准新增计划外源码。"""
    from types import SimpleNamespace

    from agent.context import TaskPlanAuthorization
    from evals import run_complex_baseline as runner

    home = tmp_path / "history-1"
    project = home / "project"
    project.mkdir(parents=True)
    auth = TaskPlanAuthorization.from_plan(
        task_id="eval", workspace=str(project), plan_version=1, scope_version=1,
        todos=[{"candidate_files": ["main.py"]}], budget={},
    )

    def simulate(_home, _case, _project, approve):
        approve._eval_context = SimpleNamespace(
            plan_authorization=auth,
            plan_state=SimpleNamespace(snapshot=lambda: {"scope_version": 1}),
            isolated_copy=None,
        )
        assert approve("edit_file", "in", {"path": "main.py"})
        assert not approve("edit_file", "out", {"path": "records.py"})
        assert not approve("run_command", "cmd", {"argv": ["python", "-m", "pytest"]})
        return None, 1, {}, project, True, None

    monkeypatch.setattr(runner, "_load_model_config", lambda path: None)
    monkeypatch.setattr(runner, "invoke_complex_case", simulate)
    row = runner.worker(home, "history")
    assert row is None
    assert (home / "events").read_text().splitlines() == ["approved", "rejected", "rejected"]
