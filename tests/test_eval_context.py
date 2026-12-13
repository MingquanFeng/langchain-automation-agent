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
    from evals.run_complex_baseline import allowed

    project = tmp_path / "project"
    project.mkdir()
    (project / "link.py").symlink_to(tmp_path / "outside.py")
    assert allowed("edit_file", {"path": "main.py"}, project)
    assert allowed("write_file", {"path": "test_dates.py"}, project)
    assert not allowed("run_command", {"argv": ["python", "-m", "pytest"]}, project)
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
