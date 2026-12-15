"""P8：macOS 独立测试构建、应用绑定、后台窗口隔离与退出清理测试。"""

from __future__ import annotations

import plistlib
from pathlib import Path

from agent.desktop_acceptance import (
    DesktopAcceptanceSpec,
    DesktopCleanupStatus,
    DesktopInstanceBinding,
    preflight_desktop_acceptance,
    snapshot_production_state,
    verify_desktop_window_controls,
    verify_production_untouched,
)


def _make_fake_app(app_path: Path, bundle_id: str) -> None:
    macos = app_path / "Contents" / "MacOS"
    macos.mkdir(parents=True, exist_ok=True)
    (macos / "automation-agent-desktop").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    with (app_path / "Contents" / "Info.plist").open("wb") as handle:
        plistlib.dump({"CFBundleIdentifier": bundle_id}, handle)


def test_p8_1_preflight_enforces_axu_root_and_distinct_bundle_id(tmp_path: Path):
    axu = tmp_path / "AXU"
    axu.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    test_app = axu / "test-builds" / "AxuTest.app"
    _make_fake_app(test_app, "com.fmq.automationagent")  # 误用正式版标识

    bad_ws = preflight_desktop_acceptance(
        DesktopAcceptanceSpec(workspace=outside, test_home=axu / "home", test_app_path=test_app, axu_root=axu),
        driver_fn=lambda _t, _a: {"windows": []},
    )
    assert bad_ws["ready"] is False
    assert "AXU" in bad_ws["blocked_reason"]

    bad_id = preflight_desktop_acceptance(
        DesktopAcceptanceSpec(workspace=axu / "ws", test_home=axu / "home", test_app_path=test_app, axu_root=axu),
        driver_fn=lambda _t, _a: {"windows": []},
    )
    assert bad_id["ready"] is False
    assert "标识不符" in bad_id["blocked_reason"]

    _make_fake_app(test_app, "com.fmq.automationagent.test")
    refused_driver = preflight_desktop_acceptance(
        DesktopAcceptanceSpec(workspace=axu / "ws", test_home=axu / "home", test_app_path=test_app, axu_root=axu),
        driver_fn=lambda _t, _a: {"status": "refused", "refusal": {"message": "Accessibility 未授权"}},
    )
    assert refused_driver["ready"] is False
    assert "暂停" in refused_driver["blocked_reason"]


def test_p8_3_window_controls_detects_focus_drift_and_render_anomaly(tmp_path: Path):
    binding = DesktopInstanceBinding(
        app_pid=1001,
        window_id=2002,
        sidecar_pid=1002,
        service_url="http://127.0.0.1:51234",
        port=51234,
        bundle_id="com.fmq.automationagent.test",
        test_home=str(tmp_path / "home"),
    )

    # 1. 窗口身份飘移（落到其他窗口）-> 必须失败
    res_drift = verify_desktop_window_controls(
        binding,
        evidence_dir=tmp_path / "ev1",
        driver_fn=lambda _t, _a: {
            "pid": 9999,
            "window_id": 8888,
            "element_count": 50,
            "screenshot_frame_valid": True,
            "tree_markdown": "- [40] AXButton \"交付报告\"",
        },
    )
    assert res_drift["passed"] is False
    assert res_drift["checks"]["window_isolation"]["passed"] is False

    # 2. 页面渲染异常（元素为空白）-> 必须失败
    res_empty = verify_desktop_window_controls(
        binding,
        evidence_dir=tmp_path / "ev2",
        driver_fn=lambda _t, _a: {
            "pid": 1001,
            "window_id": 2002,
            "element_count": 2,
            "screenshot_frame_valid": False,
            "tree_markdown": "",
        },
    )
    assert res_empty["passed"] is False
    assert res_empty["checks"]["render_health"]["passed"] is False

    # 3. 正常后台绑定窗口点击「交付报告」并验证弹窗打开
    def _ok_driver(tool: str, args: dict):
        assert args.get("pid") == 1001 and args.get("window_id") == 2002
        if tool == "click":
            assert args.get("delivery_mode") == "background"
            return {"status": "ok"}
        if args.get("query") == "开发任务交付报告":
            return {"pid": 1001, "window_id": 2002, "tree_markdown": "- AXGroup \"开发任务交付报告与安全同步\""}
        return {
            "pid": 1001,
            "window_id": 2002,
            "snapshot_id": "s1",
            "element_count": 40,
            "screenshot_frame_valid": True,
            "tree_markdown": "- [40] AXButton \"交付报告\" [actions=[press]]",
        }

    res_ok = verify_desktop_window_controls(binding, evidence_dir=tmp_path / "ev3", driver_fn=_ok_driver)
    assert res_ok["passed"] is True
    assert res_ok["checks"]["background_control"]["passed"] is True


def test_p8_4_production_isolation_check_detects_tampering(tmp_path: Path):
    prod_app = tmp_path / "Desktop" / "阿序 · Axu.app"
    _make_fake_app(prod_app, "com.fmq.automationagent")
    prod_home = tmp_path / "AppSupport"
    (prod_home / "data").mkdir(parents=True)
    (prod_home / ".env").write_text("LLM_MODEL=MiniMax-M3\n", encoding="utf-8")
    (prod_home / "working-directory.txt").write_text("/tmp/user\n", encoding="utf-8")
    (prod_home / "desktop-settings.json").write_text('{"backgroundSchedulerEnabled":true}', encoding="utf-8")
    (prod_home / "data" / "runtime.sqlite3").write_bytes(b"sqlite")

    before = snapshot_production_state(prod_app=prod_app, prod_app_home=prod_home)
    ok, diffs = verify_production_untouched(before, prod_app=prod_app, prod_app_home=prod_home)
    assert ok is True and diffs == []

    # 模拟正式版配置被意外改写
    (prod_home / "working-directory.txt").write_text("/tmp/tampered\n", encoding="utf-8")
    ok2, diffs2 = verify_production_untouched(before, prod_app=prod_app, prod_app_home=prod_home)
    assert ok2 is False
    assert any("working-directory.txt" in d for d in diffs2)

    cleanup = DesktopCleanupStatus(host_exited=True, sidecar_exited=True, port_released=True, production_untouched=False)
    assert cleanup.cleanup_complete is False
