"""只验证样本的初始状态。后续独立判分不应复用这些“需求尚未满足”的断言。"""

from pathlib import Path
import subprocess
import sys

import pytest

from evals.complex_fixtures import REQUESTS, VARIANTS, prepare_project


@pytest.mark.parametrize("case", REQUESTS)
@pytest.mark.parametrize("variant", VARIANTS)
def test_starting_project(tmp_path: Path, case: str, variant: str):
    root = tmp_path / "project"
    project = prepare_project(root, case, variant)
    assert (project / "archive/records.py").is_file()
    if variant == "nested":
        assert project == root / "apps" / case
        assert (root / "apps/archive/pyproject.toml").is_file()
    source = (project / "records.py").read_bytes()
    assert (source.index(b"def list_records(") > 200_000) == (variant == "large")

    # 两份项目都使用 main 和 records 模块，在独立进程中运行以避免模块缓存串用。
    subprocess.run([sys.executable, "-I", "-m", "pytest", "-q"], cwd=project,
                   check=True, timeout=30)
    probe = """
from fastapi.testclient import TestClient
from main import app
client = TestClient(app)
if "/runs" in app.openapi()["paths"]:
    page = client.get("/runs?status=failed").json()
    assert page[0]["status"] == "succeeded"
    assert "<select" not in client.get("/").text
else:
    page = client.get("/events?start=2024-02-29&end=2024-02-29").json()
    assert page[0]["created_at"].startswith("2024-03-02")
"""
    subprocess.run([sys.executable, "-c", probe], cwd=project, check=True, timeout=15)
    status = subprocess.check_output(["git", "status", "--porcelain"], cwd=root, text=True)
    assert status.splitlines() == [" M NOTES.md", "?? draft.txt"]
    with pytest.raises(FileExistsError):
        prepare_project(root, case, variant)
    assert "未提交" in (root / "NOTES.md").read_text(encoding="utf-8")


def test_fixture_is_reproducible(tmp_path: Path):
    projects = [prepare_project(tmp_path / name, "history", "large") for name in ("a", "b")]
    assert len({subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=p)
                for p in projects}) == 1
