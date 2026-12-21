"""受控本地服务与浏览器真实验收工具（P6）。

本模块仅提供受控验收入口 `run_local_acceptance`，不改变 `commands.py`
与 `web.py` 的原有安全限制。所有调用均登记为 `workspace_command`，必须
逐次审批，并在隔离副本、回环地址和严格超时边界内执行。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from langchain_core.tools import tool

from ..acceptance_runner import (
    AcceptanceInstanceSpec,
    run_local_acceptance_suite,
)
from ..preview_manager import PREVIEW_MANAGER
from ..context import check_cancelled, get_current_context
from ..redaction import redact_sensitive_text
from . import files as files_mod


def _resolve_acceptance_dir(cwd: str) -> Path:
    root = files_mod.workspace_root()
    candidate = (root / (cwd or ".")).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_dir():
        raise ValueError("cwd 必须是当前工作目录内已存在的目录。")
    return candidate


@tool(parse_docstring=True)
def run_local_acceptance(
    case: Literal["auto", "history", "dates", "desktop", "script"] = "auto",
    cwd: str = ".",
    port: int = 0,
    startup_timeout_seconds: int = 12,
    phase: Literal["preflight", "verify", "reverify"] = "verify",
    start_command: list[str] | None = None,
    readiness_path: str = "",
    script_steps: list[dict[str, Any]] | None = None,
) -> str:
    """在隔离环境下启动受控本地服务或独立测试版桌面应用并执行真实验收。每次调用均需逐次审批。

    Args:
        case: 验收类型，支持 auto、history、dates、desktop 或 script（按声明式步骤验收）。
        cwd: 相对于当前工作目录的子项目路径，默认 "."。
        port: 回环监听端口，0 表示自动分配空闲端口，或指定 1024-65535 的端口。
        startup_timeout_seconds: 服务启动就绪超时秒数（1-30，默认 12）。
        phase: 验收阶段，支持 preflight（仅预检条件）、verify（首次验收）或 reverify（修复后复验）。
        start_command: 可选声明式启动命令数组（如 ["python", "-m", "http.server", "{port}"] 或 ["npm", "run", "dev"]），支持 {port}/{host} 占位符；也可用工作区 `.axu/acceptance.json` 声明。
        readiness_path: 可选就绪探测相对路径（默认声明式为 "/"，FastAPI 为 "/openapi.json"）。
        script_steps: 当 case="script" 时传入的结构化验收步骤数组（最多 40 步）。支持两类步骤：
            1）kind="http"：method 支持 GET/POST/PUT/PATCH/DELETE，必填 path（以 / 开头），可选 params/json/headers/expect_status/expect_json_contains/expect_text_contains；
            2）kind="browser"：action 仅支持 goto、click、fill、select、expect_text、expect_visible、expect_hidden、wait_ms、screenshot（注意是 expect_text 不是 assert_text），配合 selector 或 role+name 与 value/path/label。
    """
    ctx = get_current_context()
    check_cancelled(ctx)
    try:
        project_root = _resolve_acceptance_dir(cwd)
    except ValueError as exc:
        return str(exc)

    if case == "desktop":
        from ..desktop_acceptance import DesktopAcceptanceSpec, run_desktop_acceptance_suite

        test_home = Path.home() / "Documents" / "AXU" / f"p8-app-home-{project_root.name}"
        report = run_desktop_acceptance_suite(
            DesktopAcceptanceSpec(
                workspace=project_root,
                test_home=test_home,
                startup_timeout_seconds=float(max(10, startup_timeout_seconds)),
            )
        )
        if ctx is not None:
            ctx.last_acceptance_report = report
            cleanup = report.get("cleanup") or {}
            setattr(ctx, "last_acceptance_cleanup", cleanup)
            if not cleanup.get("cleanup_complete", True):
                reason = f"桌面测试实例清理或隔离核对未完成：{cleanup.get('cleanup_error') or '存在残留'}，已阻止同步。"
                if hasattr(ctx, "plan_state") and ctx.plan_state is not None:
                    ctx.plan_state.delivery_blocked = True
                    ctx.plan_state.delivery_block_reason = reason
        return redact_sensitive_text(json.dumps(report, ensure_ascii=False, indent=2))

    mode_map: dict[str, Literal["auto", "python_api", "web_e2e", "script"]] = {
        "dates": "python_api",
        "history": "web_e2e",
        "script": "script",
    }
    spec = AcceptanceInstanceSpec(
        project_root=project_root,
        mode=mode_map.get(case, "auto"),
        host="127.0.0.1",
        port=port,
        startup_timeout_seconds=float(startup_timeout_seconds),
        start_command=start_command,
        readiness_path=readiness_path,
        script_steps=script_steps,
        phase=phase,
    )
    report = run_local_acceptance_suite(spec, context=ctx)
    if ctx is not None:
        ctx.last_acceptance_report = report
        cleanup = report.get("cleanup") or {}
        setattr(ctx, "last_acceptance_cleanup", cleanup)
        if not cleanup.get("cleanup_complete", True):
            reason = f"本地验收资源清理未完成：{cleanup.get('cleanup_error') or '进程或端口未释放'}，已阻止同步。"
            if hasattr(ctx, "plan_state") and ctx.plan_state is not None:
                ctx.plan_state.delivery_blocked = True
                ctx.plan_state.delivery_block_reason = reason
                if hasattr(ctx, "persist_plan_version"):
                    ctx.persist_plan_version(actor="model", action="acceptance_cleanup_incomplete", summary=reason)
        dev_task_id = getattr(ctx, "dev_task_id", "") or ""
        store = getattr(ctx, "runtime_store", None)
        ws = str(getattr(ctx, "workspace", "") or "")
        if dev_task_id and store is not None and ws:
            from ..task_delivery import archive_acceptance_screenshots, build_and_archive_task_report
            from ..verification import compute_code_and_config_digest, match_local_acceptance_to_ids

            detected_case = str((report.get("preflight") or {}).get("detected_case") or case)
            todos = ctx.plan_state.snapshot().get("todos", []) if hasattr(ctx, "plan_state") else []
            matches = match_local_acceptance_to_ids(todos, detected_case)
            primary_acc_id = next((acc_id for acc_id, _, req in matches if req), matches[0][0])

            if spec.phase != "preflight" and not report.get("blocked"):
                code_digest, _ = compute_code_and_config_digest(project_root)
                passed = bool(report.get("passed"))
                acc_status = "passed" if passed else "failed"
                acc_argv = ["run_local_acceptance", f"--case={detected_case}", f"--phase={spec.phase}"]
                acc_summary = redact_sensitive_text(
                    f"受控本地验收（{detected_case}/{spec.phase}）："
                    f"{'通过' if passed else '未通过'}"
                    + (f"（{report['blocked_reason']}）" if report.get("blocked_reason") else "")
                )
                for acc_id, step_id, required in matches:
                    if hasattr(ctx, "plan_state") and ctx.plan_state is not None:
                        ctx.plan_state.record_acceptance_evidence(
                            acceptance_id=acc_id,
                            step_id=step_id,
                            required=required,
                            code_digest=code_digest,
                            cwd=cwd,
                            argv=acc_argv,
                            exit_code=0 if passed else 1,
                            status=acc_status,
                            summary=acc_summary,
                        )
                    if hasattr(store, "record_acceptance_check"):
                        store.record_acceptance_check(
                            task_id=dev_task_id,
                            run_id=getattr(ctx, "run_id", "") or "",
                            call_id=f"acc-{detected_case}-{spec.phase}",
                            acceptance_id=acc_id,
                            step_id=step_id,
                            required=required,
                            code_digest=code_digest,
                            cwd=cwd,
                            argv=acc_argv,
                            exit_code=0 if passed else 1,
                            status=acc_status,
                            summary=acc_summary,
                        )

            archive_acceptance_screenshots(
                store,
                task_id=dev_task_id,
                run_id=getattr(ctx, "run_id", "") or "",
                workspace=ws,
                acceptance_report=report,
                acceptance_id=primary_acc_id,
            )
            build_and_archive_task_report(store, task_id=dev_task_id, workspace=ws)

    web_result = report.get("web_result")
    screenshot_paths = (
        dict(web_result.get("screenshots"))
        if isinstance(web_result, dict) and isinstance(web_result.get("screenshots"), dict)
        else {}
    )
    summary_payload = {
        "passed": report["passed"],
        "blocked": report["blocked"],
        "blocked_reason": report["blocked_reason"],
        "phase": report["phase"],
        "detected_case": (report.get("preflight") or {}).get("detected_case"),
        "launch_method": (report.get("preflight") or {}).get("launch_method"),
        "identity": report.get("identity"),
        "api_result": report.get("api_result"),
        "web_result": web_result,
        "screenshot_paths": screenshot_paths,
        "cleanup": report.get("cleanup"),
    }
    return redact_sensitive_text(json.dumps(summary_payload, ensure_ascii=False, indent=2))


def _resolve_preview_dir(cwd: str, ctx: Any) -> Path:
    source_ws = getattr(ctx, "workspace", None) if ctx is not None else None
    root = Path(source_ws).expanduser().resolve() if source_ws else files_mod.workspace_root()
    candidate = (root / (cwd or ".")).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_dir():
        raise ValueError("cwd 必须是当前工作目录内已存在的目录。")
    return candidate


@tool(parse_docstring=True)
def start_local_preview(
    cwd: str = ".",
    port: int = 0,
    startup_timeout_seconds: int = 12,
) -> str:
    """在 127.0.0.1 沙箱隔离下启动常驻本地预览服务（不会在工具返回后自动退出）。每次调用均需逐次审批。

    Args:
        cwd: 相对于原工作目录的子项目路径，默认 "."。
        port: 回环监听端口，0 表示自动分配空闲端口，或指定 1024-65535 的端口。
        startup_timeout_seconds: 服务启动就绪超时秒数（1-30，默认 12）。
    """
    ctx = get_current_context()
    check_cancelled(ctx)
    try:
        project_root = _resolve_preview_dir(cwd, ctx)
        result = PREVIEW_MANAGER.start_preview(
            project_root,
            port=port,
            startup_timeout_seconds=float(startup_timeout_seconds),
            context=ctx,
        )
    except (ValueError, RuntimeError, TimeoutError) as exc:
        return redact_sensitive_text(json.dumps({"started": False, "error": str(exc)}, ensure_ascii=False, indent=2))
    return redact_sensitive_text(json.dumps({"started": True, **result}, ensure_ascii=False, indent=2))


@tool(parse_docstring=True)
def stop_local_preview(cwd: str = ".") -> str:
    """停止指定工作区正在运行的常驻本地预览服务并释放端口。每次调用均需逐次审批。

    Args:
        cwd: 相对于原工作目录的子项目路径，默认 "."。
    """
    ctx = get_current_context()
    check_cancelled(ctx)
    try:
        project_root = _resolve_preview_dir(cwd, ctx)
        result = PREVIEW_MANAGER.stop_preview(workspace=project_root)
    except ValueError as exc:
        return redact_sensitive_text(json.dumps({"stopped": False, "error": str(exc)}, ensure_ascii=False, indent=2))
    return redact_sensitive_text(json.dumps(result, ensure_ascii=False, indent=2))


ACCEPTANCE_TOOLS = [run_local_acceptance, start_local_preview, stop_local_preview]
