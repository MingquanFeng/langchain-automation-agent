"""P9：运行历史日期范围在 SQLite 与 HTTP 两层保持同一分页语义。"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess

from fastapi.testclient import TestClient

from runtime import server as server_mod
from runtime.storage import RuntimeStore


_PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _utc(day: int, hour: int = 0) -> float:
    return datetime(2026, 12, day, hour, tzinfo=timezone.utc).timestamp()


def _record(store: RuntimeStore, run_id: str, timestamp: float, workspace: str) -> None:
    store.start_run(
        run_id=run_id, thread_id=f"thread-{run_id}", task_name=run_id,
        trigger="api", instruction=run_id, started_at=timestamp, workspace=workspace,
    )
    store.finish_run(run_id, status="succeeded", finished_at=timestamp + 1)


def test_history_range_filters_before_pagination_and_keeps_old_query(tmp_path, monkeypatch):
    store = RuntimeStore(tmp_path / "history.sqlite3")
    store.initialize()
    workspace = str((tmp_path / "alpha").resolve())
    other = str((tmp_path / "beta").resolve())
    for number in range(1, 104):
        day = 14 if number <= 53 else 15
        _record(store, f"alpha-{number:03d}", _utc(day) + number, workspace)
    _record(store, "before", _utc(13, 23), workspace)
    _record(store, "boundary", _utc(16), workspace)
    _record(store, "other-workspace", _utc(14, 12), other)

    # 未带新参数的旧客户端仍看到原排序与原分页；工作区过滤在日期与分页之前。
    old_page = store.list_runs(limit=5, workspace=workspace)
    assert [item["run_id"] for item in old_page] == [
        "boundary", "alpha-103", "alpha-102", "alpha-101", "alpha-100",
    ]
    selected = store.list_runs(
        limit=50, workspace=workspace,
        started_after=_utc(14), started_before=_utc(15),
    )
    selected_tail = store.list_runs(
        limit=50, offset=50, workspace=workspace,
        started_after=_utc(14), started_before=_utc(15),
    )
    assert len(selected) == 50
    assert [item["run_id"] for item in selected_tail] == ["alpha-003", "alpha-002", "alpha-001"]
    assert all(item["run_id"].startswith("alpha-") for item in selected + selected_tail)

    monkeypatch.setattr(server_mod, "get_runtime_store", lambda: store)
    server_mod.app.state.desktop_access = None
    with TestClient(server_mod.app) as client:
        old_http = client.get("/runs", params={"limit": 5})
        assert old_http.status_code == 200
        assert old_http.json()[0]["run_id"] == "boundary"
        filtered = client.get("/runs", params={
            "started_after": _utc(14), "started_before": _utc(15), "limit": 100,
        })
        assert filtered.status_code == 200
        assert len(filtered.json()) == 54  # 当前日 53 条与另一工作区 1 条。
        assert client.get("/runs", params={
            "started_after": _utc(15), "started_before": _utc(15),
        }).status_code == 422
        assert client.get("/runs", params={"started_after": -1}).status_code == 422


def test_client_date_contract_and_old_selection_recovery():
    """客户端按本地日历生成半开 UTC 区间，坏的旧配置恢复为空筛选。"""
    script = r'''
import assert from "node:assert/strict";
import { historyDateRange, historyPreferenceKey, isHistoryRunRecord, parseHistorySelection } from "./desktop/web/history_date_filter.mjs";
const range = historyDateRange("2026-12-14", "2026-12-14");
assert.equal(range.startedAfter, Date.parse("2026-12-13T16:00:00Z") / 1000);
assert.equal(range.startedBefore, Date.parse("2026-12-14T16:00:00Z") / 1000);
assert.deepEqual(historyDateRange(), { startedAfter: null, startedBefore: null });
assert.throws(() => historyDateRange("2026-02-30", ""), RangeError);
assert.throws(() => historyDateRange("2026-12-15", "2026-12-14"), RangeError);
assert.deepEqual(parseHistorySelection('{"start":"2026-12-14","end":"2026-12-14"}'),
                 { start: "2026-12-14", end: "2026-12-14" });
assert.deepEqual(parseHistorySelection('{"start":"2026-02-30"}'), { start: "", end: "" });
assert.notEqual(historyPreferenceKey("/AXU/a", "current"), historyPreferenceKey("/AXU/b", "current"));
assert.notEqual(historyPreferenceKey("/AXU/a", "current"), historyPreferenceKey("/AXU/a", "legacy"));
assert.equal(isHistoryRunRecord({ run_id: "r1", started_at: "2026-12-14T00:00:00+00:00" }), true);
assert.equal(isHistoryRunRecord({ run_id: "r1", startedAt: "2026-12-14" }), false);
'''
    env = {**os.environ, "TZ": "Asia/Shanghai"}
    subprocess.run(
        ["node", "--input-type=module", "-e", script], cwd=_PROJECT_ROOT,
        env=env, capture_output=True, text=True, check=True,
    )
    dst_script = r'''
import assert from "node:assert/strict";
import { historyDateRange } from "./desktop/web/history_date_filter.mjs";
const range = historyDateRange("2026-03-08", "2026-03-08");
assert.equal(range.startedBefore - range.startedAfter, 23 * 3600);
'''
    subprocess.run(
        ["node", "--input-type=module", "-e", dst_script], cwd=_PROJECT_ROOT,
        env={**os.environ, "TZ": "America/New_York"},
        capture_output=True, text=True, check=True,
    )
