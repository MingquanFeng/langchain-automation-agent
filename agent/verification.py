"""P5：按验收项验证、失效与漏测判定、按问题累计 3 轮修复与任务总预算控制。

主要职责：
1. P5.1 单独记录每项检查：保存验收项、代码摘要、执行目录、命令、退出码、结果和时间；
   只有对应代码版本下的必要检查通过才解除阻塞，无关成功或文件存在均不能清除失败。
2. P5.2 处理失效与漏测：比较测试前后源码和关键配置；改后将相关或全部必验项置为待复验；
   严格区分未执行、运行失败、超时、被拒绝、取消、跳过/无实际用例、待复验与已通过。
3. P5.3 按问题累计 3 轮：以任务、稳定验收项、失败行为与测试标识关联问题；
   首次发现不计轮次，开始修改时登记，复验使用同一轮；换报错或重启不重置，独立故障另计；
   三次仍失败暂停，禁止第四轮自动写入。
4. P5.4 控制任务总预算：基于 P0 基线校准任务级初值，跨探索与续跑累计运行时间、模型调用、
   工具调用、Token 与费用，显式展示剩余量，费用未知保持 None（不得显示为 0），
   任一耗尽时保存进度并允许清理。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
import time
from typing import Any

from .isolated_copy import EXCLUDED_DIR_NAMES, ISOLATED_ENV_DIRNAME


# ============================================================
# 1. P0 校准的任务总预算初值与剩余量计算（P5.4）
# ============================================================

# 依据 evals/results/complex-baseline-2026-12-13.md 与从零全栈开发实测校准：
# - 早期 P0 较小任务单轮均值约 25 万 Token，而从零全栈开发因多轮工具调用累计重传上下文，
#   往往在 s4/s5 自然超过 60 万 Token；
# - 提高默认任务级预算初值与续期增量，同时保留模型/工具调用上限、时长上限与 3 轮修复熔断。
DEFAULT_TASK_MODEL_CALLS = 60
DEFAULT_TASK_TOOL_CALLS = 100
DEFAULT_TASK_TOKENS = 1_800_000
DEFAULT_TASK_DURATION_SECONDS = 5400


def renew_exhausted_budget_limits(
    limits: dict[str, Any],
    *,
    used_model_calls: int = 0,
    used_tool_calls: int = 0,
    used_tokens: int | None = None,
    used_duration_ms: int = 0,
) -> dict[str, Any]:
    """人工显式恢复已耗尽预算的任务时，保留历史已用记录并为超限维度授予定额增量续期。"""
    updated = dict(limits or {})
    max_model = int(updated.get("max_model_calls") or DEFAULT_TASK_MODEL_CALLS)
    max_tool = int(updated.get("max_tool_calls") or DEFAULT_TASK_TOOL_CALLS)
    max_tokens = int(updated.get("max_run_tokens") or DEFAULT_TASK_TOKENS)
    max_dur = int(updated.get("max_run_duration_seconds") or DEFAULT_TASK_DURATION_SECONDS)

    if used_model_calls >= max_model:
        updated["max_model_calls"] = used_model_calls + 20
    elif max_model - used_model_calls < 12:
        updated["max_model_calls"] = used_model_calls + 12

    if used_tool_calls >= max_tool:
        updated["max_tool_calls"] = used_tool_calls + 40
    elif max_tool - used_tool_calls < 20:
        updated["max_tool_calls"] = used_tool_calls + 20

    if isinstance(used_tokens, int):
        if used_tokens >= max_tokens:
            updated["max_run_tokens"] = used_tokens + 800_000
        elif max_tokens - used_tokens < 400_000:
            updated["max_run_tokens"] = used_tokens + 400_000

    used_dur_sec = int((max(0, int(used_duration_ms)) + 999) // 1000)
    if used_dur_sec >= max_dur:
        updated["max_run_duration_seconds"] = used_dur_sec + 1800
    elif max_dur - used_dur_sec < 600:
        updated["max_run_duration_seconds"] = used_dur_sec + 600
    return updated


def calibrated_task_budget_limits(
    *,
    max_model_calls: int | None = None,
    max_tool_calls: int | None = None,
    max_run_tokens: int | None = None,
    max_run_cost_usd: float | None = None,
    max_run_duration_seconds: int | None = None,
) -> dict[str, Any]:
    """生成经 P0 基线校准的任务总预算上限；保留已有正数安全限额，费用未知保持 None。"""
    from .config import RUNTIME

    model_limit = (
        max_model_calls
        if isinstance(max_model_calls, int) and max_model_calls > 0
        else (RUNTIME.max_model_calls if RUNTIME.max_model_calls > 0 else DEFAULT_TASK_MODEL_CALLS)
    )
    tool_limit = (
        max_tool_calls
        if isinstance(max_tool_calls, int) and max_tool_calls > 0
        else DEFAULT_TASK_TOOL_CALLS
    )
    cfg_tokens = max_run_tokens if max_run_tokens is not None else RUNTIME.max_run_tokens
    token_limit = cfg_tokens if isinstance(cfg_tokens, int) and cfg_tokens > 0 else DEFAULT_TASK_TOKENS

    cfg_duration = (
        max_run_duration_seconds
        if max_run_duration_seconds is not None
        else RUNTIME.max_run_duration_seconds
    )
    duration_limit = (
        cfg_duration
        if isinstance(cfg_duration, int) and cfg_duration > 0
        else DEFAULT_TASK_DURATION_SECONDS
    )

    cfg_cost = max_run_cost_usd if max_run_cost_usd is not None else RUNTIME.max_run_cost_usd
    cost_limit: float | None = (
        float(cfg_cost) if isinstance(cfg_cost, (int, float)) and float(cfg_cost) > 0 else None
    )

    return {
        "max_model_calls": int(model_limit),
        "max_tool_calls": int(tool_limit),
        "max_run_tokens": int(token_limit),
        "max_run_duration_seconds": int(duration_limit),
        "max_run_cost_usd": cost_limit,
        "calibrated_from": "p0-baseline-2026-12-13",
    }


def compute_budget_summary(
    limits: dict[str, Any],
    *,
    used_model_calls: int = 0,
    used_tool_calls: int = 0,
    used_tokens: int | None = 0,
    used_duration_ms: int = 0,
    used_cost_usd: float | None = None,
    cost_known: bool = False,
) -> dict[str, Any]:
    """计算预算上限、已用与显式剩余量；费用未知时绝不伪造为 0。"""
    max_model = int(limits.get("max_model_calls") or DEFAULT_TASK_MODEL_CALLS)
    max_tool = int(limits.get("max_tool_calls") or DEFAULT_TASK_TOOL_CALLS)
    max_tokens = int(limits.get("max_run_tokens") or DEFAULT_TASK_TOKENS)
    max_duration_sec = int(limits.get("max_run_duration_seconds") or DEFAULT_TASK_DURATION_SECONDS)
    raw_cost_limit = limits.get("max_run_cost_usd")
    max_cost: float | None = (
        float(raw_cost_limit)
        if isinstance(raw_cost_limit, (int, float)) and float(raw_cost_limit) > 0
        else None
    )

    used_dur_sec = round(max(0, int(used_duration_ms)) / 1000.0, 2)
    rem_dur_sec = round(max(0.0, float(max_duration_sec) - used_dur_sec), 2)
    rem_tokens = (
        max(0, max_tokens - int(used_tokens))
        if isinstance(used_tokens, int) and used_tokens >= 0
        else None
    )

    # 只有在明确知道供应商定价且 token 用量完整时，费用才视为已知；否则保持 None（未知）。
    effective_cost_usd: float | None = (
        round(float(used_cost_usd), 6)
        if cost_known and isinstance(used_cost_usd, (int, float))
        else None
    )
    rem_cost_usd: float | None = (
        round(max(0.0, max_cost - effective_cost_usd), 6)
        if max_cost is not None and effective_cost_usd is not None
        else None
    )

    exhausted_reasons: list[str] = []
    if used_model_calls >= max_model:
        exhausted_reasons.append(f"模型调用已用尽（{used_model_calls}/{max_model}）")
    if used_tool_calls >= max_tool:
        exhausted_reasons.append(f"工具调用已用尽（{used_tool_calls}/{max_tool}）")
    if isinstance(used_tokens, int) and used_tokens >= max_tokens:
        exhausted_reasons.append(f"Token 预算已用尽（{used_tokens}/{max_tokens}）")
    if used_dur_sec >= max_duration_sec:
        exhausted_reasons.append(f"运行时长预算已用尽（{used_dur_sec:.1f}s/{max_duration_sec}s）")
    if max_cost is not None and effective_cost_usd is not None and effective_cost_usd >= max_cost:
        exhausted_reasons.append(f"费用预算已用尽（${effective_cost_usd:.6f}/${max_cost:.6f}）")

    return {
        "max_model_calls": max_model,
        "max_tool_calls": max_tool,
        "max_run_tokens": max_tokens,
        "max_run_duration_seconds": max_duration_sec,
        "max_run_cost_usd": max_cost,
        "calibrated_from": limits.get("calibrated_from") or "p0-baseline-2026-12-13",
        "used": {
            "model_calls": int(used_model_calls),
            "tool_calls": int(used_tool_calls),
            "tokens": used_tokens if isinstance(used_tokens, int) else None,
            "duration_seconds": used_dur_sec,
            "cost_usd": effective_cost_usd,
        },
        "remaining": {
            "model_calls": max(0, max_model - int(used_model_calls)),
            "tool_calls": max(0, max_tool - int(used_tool_calls)),
            "tokens": rem_tokens,
            "duration_seconds": rem_dur_sec,
            "cost_usd": rem_cost_usd,
        },
        "cost_status": "known" if effective_cost_usd is not None else "unknown",
        "exhausted": bool(exhausted_reasons),
        "exhausted_reasons": exhausted_reasons,
    }


# ============================================================
# 2. P5.2 源码与关键配置摘要、测试漏测与状态判定
# ============================================================

_CODE_AND_CONFIG_SKIP_DIRS = EXCLUDED_DIR_NAMES | {
    ISOLATED_ENV_DIRNAME,
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    "coverage",
    "htmlcov",
}

_SOURCE_EXTENSIONS = frozenset({
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".html", ".css", ".scss", ".sass", ".less",
    ".rs", ".go", ".java", ".kt", ".swift", ".rb", ".php", ".cs",
    ".vue", ".svelte", ".sql",
})

_CRITICAL_CONFIG_NAMES = frozenset({
    "pyproject.toml",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "tsconfig.json",
    "cargo.toml",
    "cargo.lock",
    "uv.lock",
    "checks.json",
    "pytest.ini",
    "setup.cfg",
    "setup.py",
    "vite.config.js",
    "vite.config.ts",
    "vitest.config.js",
    "vitest.config.ts",
})


def is_tracked_code_or_config(rel_path: str) -> bool:
    """判断相对路径是否属于参与测试有效性比对的源码或关键配置。"""
    p = Path(rel_path)
    name = p.name.lower()
    if name in _CRITICAL_CONFIG_NAMES or name.startswith("requirements") and name.endswith(".txt"):
        return True
    return p.suffix.lower() in _SOURCE_EXTENSIONS


def compute_code_and_config_digest(root: str | Path | None) -> tuple[str, dict[str, str]]:
    """计算工作区或副本的源码与关键配置 SHA-256 摘要，排除缓存与测试产物。"""
    if not root:
        return "", {}
    base = Path(root).expanduser().resolve()
    if not base.is_dir():
        return "", {}
    files: dict[str, str] = {}
    for path in sorted(base.rglob("*")):
        try:
            rel = path.relative_to(base)
        except ValueError:
            continue
        if any(part in _CODE_AND_CONFIG_SKIP_DIRS for part in rel.parts):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        rel_posix = rel.as_posix()
        if not is_tracked_code_or_config(rel_posix):
            continue
        h = hashlib.sha256()
        try:
            with path.open("rb") as handle:
                while chunk := handle.read(65_536):
                    h.update(chunk)
        except OSError:
            continue
        files[rel_posix] = h.hexdigest()
    overall = hashlib.sha256(
        json.dumps(files, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return overall, files


_PYTEST_NO_TESTS_RE = re.compile(
    r"(?:collected\s+0\s+items|no\s+tests\s+ran|\b0\s+items\s+collected)",
    re.I,
)
_PASSED_COUNT_RE = re.compile(r"\b(\d+)\s+passed\b", re.I)
_SKIPPED_COUNT_RE = re.compile(r"\b(\d+)\s+(?:skipped|xfailed|deselected)\b", re.I)
_GENERIC_ZERO_TESTS_RE = re.compile(
    r"(?:"
    r"test\s+result:\s*ok\.\s*0\s+passed"
    r"|Tests:\s*0\s+total"
    r"|Ran\s+0\s+tests"
    r"|#\s*tests\s+0\b"
    r"|0\s+passing\b"
    r")",
    re.I,
)
_PYTEST_FAILED_TEST_RE = re.compile(r"^(?:FAILED|ERROR)\s+([^\s]+)", re.M)
_NODE_FAILED_TEST_RE = re.compile(r"^(?:not ok\s+\d+\s+-\s+|✖\s+)(.+)$", re.M)
_CARGO_FAILED_TEST_RE = re.compile(r"^test\s+([^\s]+)\s+\.\.\.\s+FAILED$", re.M)


def is_test_command_argv(argv: list[str]) -> bool:
    """判断命令是否为测试运行器，用于执行漏测/空跑拦截。"""
    if not argv:
        return False
    if any(arg in {"--version", "-V", "--help", "-h", "--collect-only"} for arg in argv):
        return False
    joined = " ".join(argv).lower()
    head = Path(argv[0]).name.lower()
    if "pytest" in joined or "unittest" in joined:
        return True
    if head in {"npm", "pnpm", "yarn", "bun"} and ("test" in argv or "vitest" in joined or "jest" in joined):
        return True
    if head in {"npx", "node"} and any(k in joined for k in ("--test", "vitest", "jest", "mocha")):
        return True
    if head == "cargo" and "test" in argv:
        return True
    return False


def classify_check_outcome(
    *,
    argv: list[str],
    raw_status: str,
    exit_code: int | None,
    output: str,
    before_digest: str = "",
    after_digest: str = "",
) -> tuple[str, str]:
    """将命令执行结果严格分类为 P5.2 规定状态，阻止跳过或空跑冒充通过。

    返回值：(status, reason)
    status 取值：passed | failed | timed_out | rejected | cancelled | skipped_or_empty | stale | not_run
    """
    if raw_status in {"not_run", "rejected", "cancelled", "timed_out"}:
        return raw_status, ""
    if raw_status != "succeeded" or (exit_code is not None and exit_code != 0):
        # pytest exit_code == 5 表示没有收集到任何测试
        if exit_code == 5 and is_test_command_argv(argv):
            return "skipped_or_empty", "测试未收集到任何实际用例（pytest 退出码 5），不得计为通过。"
        return "failed", f"命令退出码 {exit_code}"

    # 退出码为 0 时仍需核查测试是否真有实际通过用例
    if is_test_command_argv(argv):
        if _PYTEST_NO_TESTS_RE.search(output) or _GENERIC_ZERO_TESTS_RE.search(output):
            return "skipped_or_empty", "测试未运行任何实际用例，不得计为通过。"
        passed_matches = [int(m.group(1)) for m in _PASSED_COUNT_RE.finditer(output)]
        skipped_matches = [int(m.group(1)) for m in _SKIPPED_COUNT_RE.finditer(output)]
        if skipped_matches and (not passed_matches or sum(passed_matches) == 0):
            return "skipped_or_empty", "测试用例全部被跳过，无实际通过用例，不得计为通过。"
        if passed_matches and sum(passed_matches) == 0:
            return "skipped_or_empty", "实际通过用例数为 0，不得计为通过。"

    if before_digest and after_digest and before_digest != after_digest:
        return "stale", "测试执行期间源码或关键配置发生变化，原结果已失效，需重新验证。"

    return "passed", ""


def extract_failed_test_ids(argv: list[str], output: str) -> list[str]:
    """从测试输出中提取稳定的失败测试标识；提取不到时回退到命令目标标识。"""
    ids: list[str] = []
    for pattern in (_PYTEST_FAILED_TEST_RE, _NODE_FAILED_TEST_RE, _CARGO_FAILED_TEST_RE):
        for match in pattern.finditer(output or ""):
            ident = match.group(1).strip()
            if ident and ident not in ids:
                ids.append(ident[:160])
    if ids:
        return ids[:10]
    cmd_key = " ".join(argv[:4]) if argv else "unknown_check"
    return [f"cmd:{cmd_key[:120]}"]


def extract_failure_behavior(argv: list[str], status: str, category: str = "") -> str:
    """提取不随具体报错细节漂移的稳定失败行为分类（用于换报错不重置轮次）。"""
    if status == "timed_out":
        return "timeout"
    if status == "skipped_or_empty":
        return "empty_or_skipped_tests"
    if category:
        return category
    if is_test_command_argv(argv):
        return "test_failure"
    return "check_failure"


# ============================================================
# 3. P5.1 / P5.2 验收项检查证据账本
# ============================================================

def command_key(argv: list[str], cwd: str) -> str:
    return json.dumps({"argv": list(argv), "cwd": cwd or "."}, ensure_ascii=False, sort_keys=True)


def _norm_cwd_for_match(cwd: Any) -> str:
    text = str(cwd or ".").strip().rstrip("/")
    return "." if text in {"", "."} else text


def _normalize_command_argv_for_match(argv: list[str]) -> list[str]:
    """将 commands.py 注入的隔离参数与解释器路径归一化，仅用于匹配计划必验项。"""
    tokens = [str(item) for item in argv if isinstance(item, str) and item]
    if not tokens:
        return []
    head_name = Path(tokens[0]).name
    if head_name in {"python", "python3"} or head_name.startswith(("python3.", "python2.")):
        tokens[0] = "python"
        if len(tokens) > 1 and tokens[1] == "-I":
            del tokens[1]
        if len(tokens) >= 3 and tokens[1:3] == ["-m", "pytest"]:
            tokens = ["pytest", *tokens[3:]]
    elif head_name == "pytest":
        tokens[0] = "pytest"
    return tokens


def _command_argv_matches(planned_argv: list[str], actual_argv: list[str]) -> bool:
    """判断实际执行的命令是否匹配计划中的 required_commands（支持 -I 与附加测试参数）。"""
    planned = _normalize_command_argv_for_match(planned_argv)
    actual = _normalize_command_argv_for_match(actual_argv)
    if not planned or not actual:
        return False
    if planned == actual:
        return True
    return len(actual) > len(planned) and actual[: len(planned)] == planned


_LOCAL_ACCEPTANCE_ONLY_KEYWORDS = (
    "浏览器",
    "端到端",
    "playwright",
    "e2e",
    "process_exited",
    "port_released",
    "cleanup_complete",
    "清理状态",
    "端口释放",
    "进程退出",
    "run_local_acceptance",
    "get /",
    "post /",
    "put /",
    "patch /",
    "delete /",
)


_NEGATED_LOCAL_ACCEPTANCE_RE = re.compile(
    r"(?:不启动|无需|无须|无|不含|不包含|不依赖|不引入|不使用|非|免|不涉及|without\s+|no\s+)(?:浏览器|playwright|端到端|e2e)",
    re.IGNORECASE,
)


def _criterion_requires_local_acceptance(criterion: dict[str, Any]) -> bool:
    """判断单条验收项是否语义上要求受控本地服务/浏览器验收（不能被普通 pytest 替代通过）。

    若文案明确包含“不启动浏览器 / 无浏览器步骤 / 不含浏览器”等否定声明，直接视为非浏览器验收项，
    避免括号内顺带举例“（如 playwright/selenium）”被误判。
    """
    blob = " ".join([
        str(criterion.get("precondition") or ""),
        str(criterion.get("action") or ""),
        str(criterion.get("expected") or ""),
    ]).lower()
    if _NEGATED_LOCAL_ACCEPTANCE_RE.search(blob):
        return False
    return any(kw in blob for kw in _LOCAL_ACCEPTANCE_ONLY_KEYWORDS)


def _is_test_command_argv(argv: list[str]) -> bool:
    """判断命令是否为可用于关联前置实现步骤的测试命令（目前保守限定为 pytest）。"""
    norm = _normalize_command_argv_for_match(argv)
    return bool(norm) and norm[0] == "pytest"


def _collect_step_acceptance_items(
    step: dict[str, Any],
    criteria_by_id: dict[str, dict[str, Any]],
) -> list[str]:
    """收集单个步骤声明的验收项 ID（保留顺序并去重）。"""
    acc_ids = [
        str(a).strip() for a in (step.get("acceptance_ids") or [])
        if isinstance(a, str) and a.strip()
    ]
    for crit in (step.get("acceptance_items") or []):
        if isinstance(crit, dict) and isinstance(crit.get("id"), str) and crit["id"].strip():
            cid = crit["id"].strip()
            if cid not in acc_ids:
                acc_ids.append(cid)
    # 过滤掉语义上要求受控本地服务/浏览器验收的条目，避免普通单测越权替代通过。
    return [
        cid for cid in acc_ids
        if not (cid in criteria_by_id and _criterion_requires_local_acceptance(criteria_by_id[cid]))
    ]


def match_command_to_acceptance_ids(
    todos: list[dict[str, Any]],
    argv: list[str],
    cwd: str,
) -> tuple[list[tuple[str, str, bool]], bool]:
    """将执行命令映射到计划中的 (acceptance_id, step_id, required)。

    返回：(匹配列表, 是否为必验/关联了明确验收项)。
    若未匹配到任何显式 required_commands，返回空列表。
    1. 直接匹配 required_commands 命中的步骤。
    2. 若命中的是测试命令（pytest），沿 depends_on 回溯无独立 required_commands、
       无 acceptance_target 且非浏览器/HTTP/清理类的前置步骤，把真实测试结果一并关联到
       其验收项（避免开发计划将实现与测试拆为 s1/s2/s3 时 a1/a2/a3 永久停留在 not_run）。
    """
    required_map: dict[str, bool] = {}
    criteria_by_id: dict[str, dict[str, Any]] = {}
    steps_by_id: dict[str, dict[str, Any]] = {}
    for step in todos:
        if not isinstance(step, dict):
            continue
        sid = str(step.get("id") or "").strip()
        if sid:
            steps_by_id[sid] = step
        for crit in (step.get("acceptance_items") or []):
            if isinstance(crit, dict) and isinstance(crit.get("id"), str) and crit["id"].strip():
                cid = crit["id"].strip()
                required_map[cid] = bool(crit.get("required"))
                criteria_by_id[cid] = crit

    matches: list[tuple[str, str, bool]] = []
    seen_acc_ids: set[str] = set()
    norm_cwd = _norm_cwd_for_match(cwd)
    is_test_cmd = _is_test_command_argv(list(argv))

    def _add_match(acc_id: str, step_id: str) -> None:
        if acc_id in seen_acc_ids:
            return
        seen_acc_ids.add(acc_id)
        matches.append((acc_id, step_id, required_map.get(acc_id, False)))

    for step in todos:
        if not isinstance(step, dict):
            continue
        step_id = str(step.get("id") or "").strip()
        cmds = step.get("required_commands") or []
        cmd_hit = any(
            isinstance(c, dict)
            and _command_argv_matches(list(c.get("argv") or []), list(argv))
            and (_norm_cwd_for_match(c.get("cwd")) == norm_cwd)
            for c in cmds
        )
        if not cmd_hit:
            continue
        direct_ids = _collect_step_acceptance_items(step, criteria_by_id)
        if not direct_ids and not (step.get("acceptance_ids") or step.get("acceptance_items")):
            direct_ids = [f"step:{step_id}" if step_id else "general"]
        for acc_id in direct_ids:
            _add_match(acc_id, step_id)

        # 保守回溯 depends_on 前置实现步骤：仅在 pytest 命令命中时生效，且跳过自带命令或本地验收步骤。
        if is_test_cmd:
            stack = [str(d).strip() for d in (step.get("depends_on") or []) if isinstance(d, str) and d.strip()]
            visited: set[str] = {step_id} if step_id else set()
            while stack:
                dep_id = stack.pop()
                if dep_id in visited:
                    continue
                visited.add(dep_id)
                dep_step = steps_by_id.get(dep_id)
                if dep_step is None:
                    continue
                for next_dep in (dep_step.get("depends_on") or []):
                    if isinstance(next_dep, str) and next_dep.strip():
                        stack.append(next_dep.strip())
                if dep_step.get("required_commands") or str(dep_step.get("acceptance_target") or "").strip():
                    continue
                for acc_id in _collect_step_acceptance_items(dep_step, criteria_by_id):
                    _add_match(acc_id, dep_id)
    return matches, bool(matches)


_WEB_ACCEPTANCE_KEYWORDS = (
    "浏览器",
    "端到端",
    "页面",
    "界面",
    "交互",
    "前端",
    "看板",
    "待办",
    "验收",
    "playwright",
    "e2e",
    "web",
    "ui",
    "run_local_acceptance",
    "本地服务",
    "端口",
    "服务进程",
    "释放",
)


def match_local_acceptance_to_ids(
    todos: list[dict[str, Any]],
    detected_case: str,
) -> list[tuple[str, str, bool]]:
    """将受控本地验收（run_local_acceptance）结果关联到计划中的验收项。

    优先匹配显式声明了 `acceptance_target` 的步骤；若未声明，则匹配无 `required_commands`
    或语义指向浏览器/Web/本地服务验收的 `acceptance_items`。
    """
    required_map: dict[str, bool] = {}
    for step in todos:
        for crit in (step.get("acceptance_items") or []):
            if isinstance(crit, dict) and isinstance(crit.get("id"), str) and crit["id"].strip():
                required_map[crit["id"].strip()] = bool(crit.get("required", True))

    def _collect_step_matches(step: dict[str, Any]) -> list[tuple[str, str, bool]]:
        step_id = str(step.get("id") or "").strip()
        acc_ids = [
            str(a).strip()
            for a in (step.get("acceptance_ids") or [])
            if isinstance(a, str) and a.strip()
        ]
        for crit in (step.get("acceptance_items") or []):
            if isinstance(crit, dict) and isinstance(crit.get("id"), str) and crit["id"].strip():
                cid = crit["id"].strip()
                if cid not in acc_ids:
                    acc_ids.append(cid)
        return [(acc_id, step_id, required_map.get(acc_id, True)) for acc_id in acc_ids]

    target_matches: list[tuple[str, str, bool]] = []
    semantic_matches: list[tuple[str, str, bool]] = []
    for step in todos:
        if not isinstance(step, dict):
            continue
        step_matches = _collect_step_matches(step)
        if not step_matches:
            continue
        if str(step.get("acceptance_target") or "").strip():
            target_matches.extend(step_matches)
            continue
        has_cmds = bool(step.get("required_commands"))
        text_blob = " ".join([
            str(step.get("content") or ""),
            *[
                " ".join([
                    str(c.get("action") or ""),
                    str(c.get("expected") or ""),
                ])
                for c in (step.get("acceptance_items") or [])
                if isinstance(c, dict)
            ],
        ]).lower()
        if not has_cmds or any(kw in text_blob for kw in _WEB_ACCEPTANCE_KEYWORDS):
            semantic_matches.extend(step_matches)

    chosen = [*target_matches, *semantic_matches]
    if chosen:
        deduped: list[tuple[str, str, bool]] = []
        seen: set[str] = set()
        for acc_id, step_id, req in chosen:
            if acc_id not in seen:
                seen.add(acc_id)
                deduped.append((acc_id, step_id, req))
        return deduped
    if detected_case == "history":
        return [("H01", "", False)]
    return [("local_acceptance", "", False)]


def resolve_affected_acceptance_ids(
    todos: list[dict[str, Any]],
    changed_paths: list[str],
) -> tuple[list[str], bool]:
    """根据修改的文件路径判断哪些验收项需要置为待复验；影响不明时返回全部必验项。"""
    all_required: list[str] = []
    path_to_acc: dict[str, set[str]] = {}
    for step in todos:
        step_accs = {
            str(a).strip() for a in (step.get("acceptance_ids") or [])
            if isinstance(a, str) and a.strip()
        }
        for crit in (step.get("acceptance_items") or []):
            if isinstance(crit, dict) and isinstance(crit.get("id"), str) and crit["id"].strip():
                cid = crit["id"].strip()
                step_accs.add(cid)
                if crit.get("required") is True and cid not in all_required:
                    all_required.append(cid)
        for cand in (step.get("candidate_files") or []):
            if isinstance(cand, str) and cand.strip():
                path_to_acc.setdefault(cand.strip(), set()).update(step_accs)

    if not changed_paths:
        return all_required, True

    affected: set[str] = set()
    unknown_impact = False
    for rel in changed_paths:
        name = Path(rel).name.lower()
        if name in _CRITICAL_CONFIG_NAMES or rel not in path_to_acc:
            unknown_impact = True
            break
        affected.update(path_to_acc[rel])

    if unknown_impact or not affected:
        return all_required, True
    return sorted(affected), False


# ============================================================
# 4. P5.3 按问题累计 3 轮的纯函数标识生成
# ============================================================

def build_issue_id(
    *,
    task_id: str,
    acceptance_id: str,
    failure_behavior: str,
    test_id: str,
) -> str:
    """以任务、稳定验收项、失败行为与测试标识生成稳定 issue_id（换报错不重置）。"""
    raw = json.dumps(
        {
            "task_id": task_id,
            "acceptance_id": acceptance_id or "general",
            "failure_behavior": failure_behavior or "check_failure",
            "test_id": test_id or "unknown",
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return "iss-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


# ============================================================
# 5. Phase 3 受影响测试推荐与最终答复强对账
# ============================================================

_IGNORED_TEST_WALK_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build"})
_OPTIMISTIC_CLAIM_RE = re.compile(
    r"(?:全部|所有|均已|已全部|各项)(?:测试|检查|验收|用例)?(?:均?已?)?(?:通过|完成并验证|验证通过)|"
    r"\ball\s+(?:tests?|checks?|acceptance)\s+passed\b",
    re.IGNORECASE,
)


def recommend_affected_tests(changed_files: list[str], workspace: Path) -> list[str]:
    """根据变更文件列表结合命名约定与 import 反查，推荐最小受影响测试集（不替代全量必验）。"""
    if not changed_files or not workspace.is_dir():
        return []

    ws = workspace.resolve()
    recommended: list[str] = []
    seen: set[str] = set()

    def _add(rel: str) -> None:
        if rel not in seen and len(recommended) < 15:
            seen.add(rel)
            recommended.append(rel)

    test_files: list[Path] = []
    for root, dirs, files in os.walk(ws):
        dirs[:] = [d for d in dirs if d not in _IGNORED_TEST_WALK_DIRS and not d.startswith(".")]
        for fname in files:
            low = fname.lower()
            if (
                (low.startswith("test_") and low.endswith(".py"))
                or low.endswith(("_test.py", "_test.go", ".test.ts", ".test.tsx", ".test.js", ".test.jsx", ".spec.ts", ".spec.js"))
            ):
                test_files.append(Path(root) / fname)
                if len(test_files) >= 150:
                    break
        if len(test_files) >= 150:
            break

    changed_stems: list[str] = []
    for raw_path in changed_files:
        rel = str(raw_path or "").strip().replace("\\", "/")
        if not rel:
            continue
        p = Path(rel)
        low = p.name.lower()
        if (
            (low.startswith("test_") and low.endswith(".py"))
            or low.endswith(("_test.py", "_test.go", ".test.ts", ".test.tsx", ".test.js", ".test.jsx", ".spec.ts", ".spec.js"))
        ):
            if (ws / rel).is_file():
                _add(rel)
            continue
        stem = p.stem
        if stem and stem not in {"__init__", "index", "main", "mod", "lib"}:
            changed_stems.append(stem)

    if not changed_stems or not test_files:
        return recommended

    for tf in test_files:
        tf_rel = tf.relative_to(ws).as_posix()
        tf_low = tf.name.lower()
        if any(stem.lower() in tf_low for stem in changed_stems):
            _add(tf_rel)
            continue
        try:
            text = tf.read_text(encoding="utf-8", errors="ignore")[:32_000]
        except OSError:
            continue
        if any(re.search(rf"\b{re.escape(stem)}\b", text) for stem in changed_stems):
            _add(tf_rel)

    return recommended


def reconcile_final_reply_with_report(
    output: str,
    report: dict[str, Any] | None,
) -> tuple[str, bool]:
    """核对模型最终答复与正式验收报告：若存在未运行或失败项但模型宣称全部通过，强制追加对账声明。"""
    if not isinstance(report, dict):
        return output, False
    items = report.get("acceptance_items")
    if not isinstance(items, list) or not items:
        return output, False

    not_run_ids: list[str] = []
    failed_ids: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        acc_id = str(item.get("id") or "").strip() or "unknown"
        status = str(item.get("status") or "not_run").strip()
        if status == "not_run":
            not_run_ids.append(acc_id)
        elif status != "passed":
            failed_ids.append(f"{acc_id}({status})")

    if not not_run_ids and not failed_ids:
        return output, False

    text = str(output or "")
    has_optimistic_claim = bool(_OPTIMISTIC_CLAIM_RE.search(text))
    already_annotated = "[运行时验收对账修正]" in text
    if already_annotated:
        return output, False
    if not has_optimistic_claim and not (not_run_ids or failed_ids):
        return output, False

    # 即使模型未用固定短语，只要存在未通过或未运行项且未在正文标注对应状态，也补充清晰状态提示。
    missing_mention = any(acc_id not in text for acc_id in not_run_ids) or any(
        fid.split("(", 1)[0] not in text for fid in failed_ids
    )
    if not has_optimistic_claim and not missing_mention:
        return output, False

    notes: list[str] = []
    if not_run_ids:
        notes.append(f"尚未运行（not_run）：{'、'.join(not_run_ids)}")
    if failed_ids:
        notes.append(f"未通过：{'、'.join(failed_ids)}")
    notice = (
        "\n\n[运行时验收对账修正]\n"
        + ("模型答复与正式验收报告存在不一致，以正式报告为准：" if has_optimistic_claim else "正式验收报告存在未闭环项：")
        + "；".join(notes)
        + "。"
    )
    return text.rstrip() + notice, True


_EDIT_WRITE_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "edit_files",
    "append_file",
    "restore_file_backup",
})


class EditVerificationTracker:
    """追踪单轮运行内源码修改与改后检查回执（M2 Verify-after-Edit 硬提醒）。

    复用 `is_tracked_code_or_config` 与 `is_test_command_argv`：
    - 仅在成功修改了源码/关键配置后才登记待验证文件；
    - 仅在改后成功执行了测试/检查命令或 `run_local_acceptance` 时清空；
    - `git status` 等非检查命令不会误消除待验证状态；
    - 不拦截运行、不增加额外模型轮次，避免纯文档/拒绝审批场景死循环。
    """

    def __init__(self) -> None:
        self._pending: dict[str, tuple[str, dict[str, Any]]] = {}
        self.unverified_files: list[str] = []
        self._seen_files: set[str] = set()
        self.last_edit_seq = 0
        self.last_pass_seq = 0
        self._seq = 0

    def _add_file(self, raw_path: Any) -> None:
        if not isinstance(raw_path, str):
            return
        rel = raw_path.strip()
        if not rel or not is_tracked_code_or_config(rel):
            return
        if rel not in self._seen_files:
            self._seen_files.add(rel)
            self.unverified_files.append(rel)
        self.last_edit_seq = self._seq

    def observe(self, event: Any) -> None:
        etype = getattr(event, "type", None)
        call_id = str(getattr(event, "call_id", "") or "")
        if etype == "tool.start":
            name = str(getattr(event, "name", "") or "")
            args = getattr(event, "args", None)
            self._pending[call_id] = (name, dict(args) if isinstance(args, dict) else {})
            return
        if etype != "tool.end":
            return
        self._seq += 1
        name, args = self._pending.pop(call_id, (str(getattr(event, "name", "") or ""), {}))
        ok = bool(getattr(event, "ok", False))
        if name in _EDIT_WRITE_TOOLS and ok:
            if name == "edit_files":
                edits = args.get("edits")
                if isinstance(edits, list):
                    for item in edits:
                        if isinstance(item, dict):
                            self._add_file(item.get("path"))
            else:
                self._add_file(args.get("path"))
            return
        if name == "run_local_acceptance":
            cmd_res = getattr(event, "command_result", None)
            passed = (
                isinstance(cmd_res, dict) and cmd_res.get("status") == "passed"
            ) or (cmd_res is None and ok)
            if passed:
                self.unverified_files.clear()
                self._seen_files.clear()
                self.last_pass_seq = self._seq
            return
        if name == "run_command":
            argv = args.get("argv")
            if not (isinstance(argv, list) and is_test_command_argv([str(a) for a in argv])):
                return
            cmd_res = getattr(event, "command_result", None)
            passed = False
            if isinstance(cmd_res, dict):
                passed = cmd_res.get("exit_code") == 0 or cmd_res.get("status") in {"passed", "succeeded"}
            else:
                preview = str(getattr(event, "result_preview", "") or "")
                passed = ok and not any(tok in preview for tok in ("失败", "拒绝", "超时", "退出码："))
            if passed:
                self.unverified_files.clear()
                self._seen_files.clear()
                self.last_pass_seq = self._seq

    def build_notice(self, output: str, approval_results: dict[str, Any] | None = None) -> str | None:
        if not self.unverified_files or self.last_edit_seq <= self.last_pass_seq:
            return None
        text = str(output or "")
        if any(mark in text for mark in ("[未验证提醒]", "[运行时验收对账修正]", "未运行测试验证")):
            return None
        shown = "、".join(self.unverified_files[:5])
        if len(self.unverified_files) > 5:
            shown += f" 等 {len(self.unverified_files)} 个文件"
        rejected = False
        if isinstance(approval_results, dict):
            rejected = any(
                val is False or (isinstance(val, dict) and val.get("approved") is False)
                for val in approval_results.values()
            )
        if rejected:
            return f"\n\n[未验证提醒] 本轮修改了源码（{shown}），因检查命令或相关审批未获批准，未运行测试验证。"
        return f"\n\n[未验证提醒] 本轮修改了源码（{shown}），但改后尚未运行通过任何测试或检查命令（未运行测试验证）。"
