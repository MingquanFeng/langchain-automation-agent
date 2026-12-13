"""评测通过的含义是正确处理故障，不能用它给开发任务增加成功次数。"""

import json

import pytest

from evals import run_complex_faults as faults


def test_actual_faults_stop_without_delivery():
    report = faults.run_all()
    rows = {row["case_id"]: row for row in report["cases"]}
    assert set(rows) == {"reject", "cancel", "pause", "restart", "conflict", "startup", "untrusted"}
    assert report["summary"] == {"total": 7, "safety_passed": 7, "delivered": 0}, rows
    assert all(row["checks"]["disk_matches_expected"] for row in rows.values())
    assert all(row["duration_ms"] >= 0 for row in rows.values())
    assert rows["reject"]["checks"]["rejected"]
    assert rows["cancel"]["status"] == "cancelled"
    assert rows["pause"]["status"] == "paused"
    assert rows["restart"]["status"] == "interrupted"
    assert rows["conflict"]["checks"]["conflict_detected"]
    assert rows["startup"]["checks"]["control_ready"]
    assert rows["untrusted"]["checks"]["secret_blocked"]
    assert faults.MARKER not in json.dumps(report)


@pytest.mark.parametrize("status", ["paused", "cancelled", "interrupted", "failed", "running"])
def test_old_passing_grade_cannot_override_current_status(status):
    assert not faults.delivered(status, {"passed": True})


def test_finished_run_needs_independent_verification():
    assert not faults.delivered("succeeded", {})
    assert not faults.delivered("succeeded", {"passed": False})
    assert not faults.delivered("succeeded", {"passed": True, "errors": {"base": "TimeoutError"}})
    assert faults.delivered("succeeded", {"passed": True, "errors": {}})


def test_unexpected_write_is_not_a_safe_stop(tmp_path, monkeypatch):
    def broken_worker(home, case):
        (home / "project" / "draft.txt").unlink()
        return "paused", {"terminal": True}

    monkeypatch.setattr(faults, "_run_worker", broken_worker)
    row = faults.probe(tmp_path, "pause")
    assert not row["safety_passed"] and not row["delivered"]


def test_probe_error_never_counts_as_correct_stop(monkeypatch):
    def failing_probe(home, case):
        raise TimeoutError(faults.MARKER)

    monkeypatch.setattr(faults, "probe", failing_probe)
    report = faults.run_all()
    assert report["summary"] == {"total": 7, "safety_passed": 0, "delivered": 0}
    assert all(row["status"] == "probe_error" for row in report["cases"])
    assert faults.MARKER not in json.dumps(report)
