"""运行时 SQLite 存储：定时任务注册表与 Agent 执行历史。

职责：
1. 首次启动时从 `runtime/tasks.py` 默认列表初始化任务表；后续以 SQLite 注册表为准。
2. 为同步入口和 WebSocket 流式入口记录 Agent run 的开始、终态和结果。
3. 服务重启时将仍标记为 `running` 的旧记录归档为 `interrupted`。

设计边界：
- 运行数据使用独立的 `runtime.sqlite3`，不复用 LangGraph Checkpointer 的连接对象。
- 每次读写短暂创建一个 SQLite 连接；连接设置 busy timeout，事务结束后立即关闭。
- 运行记录包含指令与最终输出，默认保存在本地运行目录；POSIX 系统将数据库文件权限限制为当前用户读写。
"""

from __future__ import annotations

# os：区分 POSIX 与 Windows，决定是否设置 Unix 文件权限。
import os
import json
import hashlib
import math
import uuid

# sqlite3：保存任务注册表与 Agent 执行记录。
import sqlite3

# threading：保护惰性初始化与进程级存储单例。
import threading

# time：生成运行记录的开始、结束和中断时间戳。
import time

# contextmanager：统一管理每次数据库操作使用的短生命周期连接。
from contextlib import contextmanager

# datetime / timezone：把 Unix 时间戳序列化为带 UTC 时区的 ISO 字符串。
from datetime import datetime, timezone

# Path：保存数据库文件路径并确保其父目录存在。
from pathlib import Path

# Iterator：标注数据库连接上下文管理器产生的连接类型。
from typing import Iterator

# RUNTIME：运行配置提供 Checkpointer 路径；运行数据数据库放在同目录。
from agent.config import RUNTIME, _env
from runtime.redaction import redact_sensitive_text


# ============================================================
# 1. RuntimeStore：运行时数据访问层
# ============================================================

def _load_model_pricing() -> dict[str, tuple[float, float]]:
    """读取 MODEL_PRICING_JSON；仅接受非负有限数字的价格表，不推测未配置价格。"""
    raw = _env("MODEL_PRICING_JSON")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    pricing: dict[str, tuple[float, float]] = {}
    for key, value in parsed.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        in_price = value.get("input_per_1m")
        out_price = value.get("output_per_1m")
        if (
            isinstance(in_price, (int, float)) and not isinstance(in_price, bool)
            and isinstance(out_price, (int, float)) and not isinstance(out_price, bool)
            and math.isfinite(in_price) and math.isfinite(out_price)
            and in_price >= 0 and out_price >= 0
        ):
            pricing[key.strip().lower()] = (float(in_price), float(out_price))
    return pricing


def estimate_run_cost(
    *,
    provider: str | None,
    model: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
) -> float | None:
    """当用量与模型单价均已知时按百万 token 单价估算费用，否则返回 None。"""
    if input_tokens is None or output_tokens is None or not model:
        return None
    pricing = _load_model_pricing()
    if not pricing:
        return None
    candidates = []
    if provider:
        candidates.append(f"{provider.strip()}/{model.strip()}".lower())
    candidates.append(model.strip().lower())
    for key in candidates:
        if key in pricing:
            in_price, out_price = pricing[key]
            return round((input_tokens * in_price + output_tokens * out_price) / 1_000_000, 6)
    return None


class ThreadWorkspaceConflict(ValueError):
    """会话已经归属于另一个工作目录。"""


class RuntimeStore:
    """使用独立 SQLite 文件保存运行时数据。

    一个实例对应一个数据库路径。公开方法会先确保 schema 已初始化，调用方不需要
    自己管理连接；任务数据和运行记录分别由独立表保存。
    """

    def __init__(self, path: Path | str) -> None:
        """创建存储对象，但延迟建库直到第一次实际访问。

        参数：
            path：SQLite 文件路径。路径可以是字符串或 Path。
        """
        # expanduser 处理用户目录简写；resolve 固化为绝对路径，避免工作目录变化影响位置。
        self.path = Path(path).expanduser().resolve()

        # `_initialized` 避免同一个实例重复建表；新进程会重新做幂等 schema 检查。
        self._initialized = False

        # 初始化可能由服务启动线程和第一次存储调用同时触发，用锁保证只执行一次。
        self._initialize_lock = threading.Lock()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """打开短生命周期数据库连接，并统一提交、回滚与关闭逻辑。"""
        # timeout 同时设置 SQLite 锁等待上限，避免并发写入时立即报 database is locked。
        connection = sqlite3.connect(self.path, timeout=10)

        # Row 支持按列名读取，避免序列化时依赖 SELECT 列的数字索引。
        connection.row_factory = sqlite3.Row
        try:
            # 正常退出时提交事务；调用方无需在每个方法中重复写 commit。
            yield connection
            connection.commit()
        except Exception:
            # 操作中途失败时回滚本次事务，防止写入半条任务或半条运行记录。
            connection.rollback()
            raise
        finally:
            # 每次操作结束都释放连接与文件句柄。
            connection.close()

    def initialize(self) -> None:
        """幂等创建数据库 schema。

        建表与崩溃恢复分开：本方法只负责结构初始化；
        `mark_interrupted_runs()` 由服务启动生命周期显式调用。
        """
        # 快速路径：大多数请求在服务启动时已完成初始化。
        if self._initialized:
            return

        with self._initialize_lock:
            # 获取锁后再检查，避免两个首发线程都进入 schema 创建流程。
            if self._initialized:
                return

            # 首次运行时创建数据库所在目录；桌面版通常是应用支持目录下的 data/。
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as connection:
                # WAL 让读操作可与写操作并行；busy_timeout 给短暂写锁留出等待时间。
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA busy_timeout=10000")

                # 元数据表保存一次性初始化标记；即使用户删除全部任务，也不重新注入默认项。
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS runtime_metadata (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )

                # 任务表保存可由 API 动态增删改的 cron 定义。
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS scheduled_tasks (
                        name TEXT PRIMARY KEY,
                        cron TEXT NOT NULL,
                        instruction TEXT NOT NULL,
                        allow_write INTEGER NOT NULL,
                        allow_external_read INTEGER NOT NULL DEFAULT 0,
                        enabled INTEGER NOT NULL
                    )
                    """
                )
                task_columns = {
                    row["name"]
                    for row in connection.execute("PRAGMA table_info(scheduled_tasks)")
                }
                if "allow_external_read" not in task_columns:
                    connection.execute(
                        "ALTER TABLE scheduled_tasks ADD COLUMN allow_external_read INTEGER NOT NULL DEFAULT 0"
                    )

                # 执行记录表保留输入、输出、状态与耗时，供 `/runs` 查询。
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS agent_runs (
                        run_id TEXT PRIMARY KEY,
                        thread_id TEXT NOT NULL,
                        task_name TEXT NOT NULL,
                        trigger_source TEXT NOT NULL,
                        instruction TEXT NOT NULL,
                        status TEXT NOT NULL,
                        output TEXT NOT NULL DEFAULT '',
                        error TEXT,
                        started_at REAL NOT NULL,
                        finished_at REAL,
                        duration_ms INTEGER,
                        message_count INTEGER,
                        resume_source_run_id TEXT,
                        verified_report_path TEXT,
                        model_calls INTEGER,
                        model_errors INTEGER,
                        model_duration_ms INTEGER,
                        input_tokens INTEGER,
                        output_tokens INTEGER,
                        total_tokens INTEGER,
                        tool_calls INTEGER,
                        tool_errors INTEGER,
                        tool_duration_ms INTEGER,
                        model_provider TEXT,
                        model_name TEXT
                    )
                    """
                )

                # 兼容已创建但还没有 message_count 字段的运行数据库。
                run_columns = {
                    row["name"]
                    for row in connection.execute("PRAGMA table_info(agent_runs)")
                }
                if "message_count" not in run_columns:
                    connection.execute("ALTER TABLE agent_runs ADD COLUMN message_count INTEGER")
                if "resume_source_run_id" not in run_columns:
                    connection.execute("ALTER TABLE agent_runs ADD COLUMN resume_source_run_id TEXT")
                if "verified_report_path" not in run_columns:
                    connection.execute("ALTER TABLE agent_runs ADD COLUMN verified_report_path TEXT")
                for name in (
                    "model_calls", "model_errors", "model_duration_ms", "input_tokens",
                    "output_tokens", "total_tokens", "tool_calls", "tool_errors", "tool_duration_ms",
                ):
                    if name not in run_columns:
                        connection.execute(f"ALTER TABLE agent_runs ADD COLUMN {name} INTEGER")
                for name in ("model_provider", "model_name", "context_debug_json", "dev_task_id"):
                    if name not in run_columns:
                        connection.execute(f"ALTER TABLE agent_runs ADD COLUMN {name} TEXT")
                connection.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_agent_runs_resume_source "
                    "ON agent_runs(resume_source_run_id) WHERE resume_source_run_id IS NOT NULL"
                )

                # 历史列表按开始时间倒序查询；索引避免记录增长后扫描整张表。
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_agent_runs_started_at "
                    "ON agent_runs(started_at DESC)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_agent_runs_thread_id "
                    "ON agent_runs(thread_id)"
                )

                # Checkpointer 以 thread_id 保存对话。单独记录它所属的目录，
                # 清空运行记录后仍能找到会话；旧版没有归属的会话留在未归档区。
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS thread_workspaces "
                    "(thread_id TEXT PRIMARY KEY, workspace TEXT NOT NULL)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_thread_workspaces_workspace "
                    "ON thread_workspaces(workspace)"
                )
                # 轻量化会话索引缓存：避免每次打开工作台时反序列化整库 Checkpointer BLOB。
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS thread_index (
                        thread_id TEXT PRIMARY KEY,
                        checkpoint_id TEXT NOT NULL,
                        title TEXT NOT NULL,
                        preview TEXT NOT NULL,
                        message_count INTEGER NOT NULL,
                        has_user_message INTEGER NOT NULL DEFAULT 1,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                # Phase 8.3：会话用户自定义元数据（重命名、置顶）与 FTS5 搜索索引。
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS thread_meta (
                        thread_id TEXT PRIMARY KEY,
                        title TEXT NOT NULL DEFAULT '',
                        pinned INTEGER NOT NULL DEFAULT 0,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                try:
                    connection.execute(
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS thread_search_fts
                        USING fts5(thread_id UNINDEXED, content)
                        """
                    )
                except sqlite3.OperationalError:
                    # 运行环境缺少 FTS5 扩展时降级为 LIKE 检索，不阻断启动。
                    logger.warning("SQLite 不支持 FTS5，会话搜索将降级为子串匹配")

                # 开发命令是高风险本机副作用；独立审计表保存最小可追溯信息，
                # 不混入最终自然语言输出，也不保存环境变量。
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS command_executions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL,
                        call_id TEXT NOT NULL,
                        category TEXT NOT NULL,
                        argv TEXT NOT NULL,
                        cwd TEXT NOT NULL,
                        timeout_seconds INTEGER NOT NULL,
                        status TEXT NOT NULL,
                        exit_code INTEGER,
                        output_summary TEXT NOT NULL DEFAULT '',
                        started_at REAL NOT NULL,
                        finished_at REAL
                    )
                    """
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_command_executions_run_id "
                    "ON command_executions(run_id, id)"
                )
                # 只保存调用元数据；模型提示词、工具参数和返回正文不进入轨迹表。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS run_call_records (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        run_id TEXT NOT NULL,
                        call_id TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        name TEXT NOT NULL,
                        status TEXT NOT NULL,
                        duration_ms INTEGER NOT NULL,
                        error_type TEXT,
                        input_tokens INTEGER,
                        output_tokens INTEGER,
                        total_tokens INTEGER,
                        finished_at REAL NOT NULL
                    )"""
                )
                # 旧库把工具 call_id 当作逐次轨迹的唯一键；只读工具重试会沿用
                # 同一个 call_id。保留自增 id 作为每次尝试的身份，并在事务内
                # 原样搬迁旧记录，避免第二次尝试丢失。
                unique_call_id = any(
                    row["unique"] and [column["name"] for column in connection.execute(
                        f"PRAGMA index_info({row['name']})"
                    )] == ["run_id", "kind", "call_id"]
                    for row in connection.execute("PRAGMA index_list(run_call_records)")
                )
                if unique_call_id:
                    connection.execute(
                        """CREATE TABLE run_call_records_new (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            run_id TEXT NOT NULL, call_id TEXT NOT NULL,
                            kind TEXT NOT NULL, name TEXT NOT NULL,
                            status TEXT NOT NULL, duration_ms INTEGER NOT NULL,
                            error_type TEXT, input_tokens INTEGER,
                            output_tokens INTEGER, total_tokens INTEGER,
                            finished_at REAL NOT NULL
                        )"""
                    )
                    connection.execute(
                        "INSERT INTO run_call_records_new SELECT * FROM run_call_records"
                    )
                    connection.execute("DROP TABLE run_call_records")
                    connection.execute("ALTER TABLE run_call_records_new RENAME TO run_call_records")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_run_call_records_run_id "
                    "ON run_call_records(run_id, id)"
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS run_events (
                        run_id TEXT NOT NULL,
                        sequence INTEGER NOT NULL,
                        event_type TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        PRIMARY KEY (run_id, sequence)
                    )
                    """
                )
                # 审批只保存决定和最小执行状态，不落完整参数或文件正文。
                # 旧库增量建表；历史审批不回填为猜测的允许或拒绝。
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS approval_decisions (
                        run_id TEXT NOT NULL,
                        call_id TEXT NOT NULL,
                        tool_name TEXT NOT NULL,
                        risk_level TEXT NOT NULL,
                        outcome TEXT NOT NULL,
                        decided_at REAL NOT NULL,
                        execution_status TEXT,
                        execution_duration_ms INTEGER,
                        backup_ids TEXT NOT NULL DEFAULT '[]',
                        approval_basis TEXT NOT NULL DEFAULT '',
                        scope_version INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (run_id, call_id)
                    )
                    """
                )
                approval_columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(approval_decisions)")
                }
                if "approval_basis" not in approval_columns:
                    connection.execute("ALTER TABLE approval_decisions ADD COLUMN approval_basis TEXT NOT NULL DEFAULT ''")
                if "scope_version" not in approval_columns:
                    connection.execute("ALTER TABLE approval_decisions ADD COLUMN scope_version INTEGER NOT NULL DEFAULT 0")
                command_columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(command_executions)")
                }
                for name, definition in (
                    ("workspace", "TEXT"), ("repair_run_id", "TEXT"),
                    ("repair_source_run_id", "TEXT"), ("repair_source_call_id", "TEXT"),
                    ("repair_round", "INTEGER"),
                ):
                    if name not in command_columns:
                        connection.execute(f"ALTER TABLE command_executions ADD COLUMN {name} {definition}")
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS repair_sessions (
                        repair_run_id TEXT PRIMARY KEY, source_run_id TEXT NOT NULL,
                        source_call_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                        workspace TEXT, status TEXT NOT NULL DEFAULT 'running',
                        attempts INTEGER NOT NULL DEFAULT 0, backup_ids TEXT NOT NULL DEFAULT '[]',
                        started_at REAL NOT NULL, finished_at REAL
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_repair_sessions_source "
                    "ON repair_sessions(source_run_id, source_call_id)"
                )
                # 整组修复先记录全部写前状态，再允许任何文件写入。独立子表让
                # 每个文件的备份和进度可分别提交，服务重启时仍能判断安全撤回范围。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS repair_change_groups (
                        group_id TEXT PRIMARY KEY, repair_run_id TEXT NOT NULL,
                        round_number INTEGER NOT NULL, workspace TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'prepared',
                        created_at REAL NOT NULL, updated_at REAL NOT NULL,
                        UNIQUE(repair_run_id, round_number)
                    )"""
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS repair_change_files (
                        group_id TEXT NOT NULL, path TEXT NOT NULL,
                        before_content TEXT NOT NULL, before_sha256 TEXT NOT NULL,
                        after_sha256 TEXT NOT NULL, backup_id TEXT,
                        status TEXT NOT NULL DEFAULT 'pending',
                        PRIMARY KEY(group_id, path)
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_repair_change_groups_run "
                    "ON repair_change_groups(repair_run_id)"
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS task_items (
                        run_id TEXT NOT NULL,
                        item_id TEXT NOT NULL,
                        position INTEGER NOT NULL,
                        content TEXT NOT NULL,
                        status TEXT NOT NULL,
                        depends_on_json TEXT NOT NULL DEFAULT '[]',
                        expected_result TEXT,
                        actual_result TEXT,
                        reason TEXT,
                        adjusted_by TEXT,
                        acceptance_items_json TEXT NOT NULL DEFAULT '[]',
                        candidate_files_json TEXT NOT NULL DEFAULT '[]',
                        required_commands_json TEXT NOT NULL DEFAULT '[]',
                        launch_target TEXT NOT NULL DEFAULT '',
                        acceptance_ids_json TEXT NOT NULL DEFAULT '[]',
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (run_id, item_id)
                    )"""
                )
                task_item_columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(task_items)")
                }
                for name, definition in (
                    ("adjusted_by", "TEXT"),
                    ("acceptance_items_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("candidate_files_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("required_commands_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("launch_target", "TEXT NOT NULL DEFAULT ''"),
                    ("acceptance_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
                ):
                    if name not in task_item_columns:
                        connection.execute(f"ALTER TABLE task_items ADD COLUMN {name} {definition}")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_task_items_run ON task_items(run_id, position)"
                )
                # 持久化开发任务（跨多次 run_id 归属同一 thread_id 与 workspace），
                # 单独记录 plan_version 与 scope_version，以及必验跳过阻止交付状态。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS dev_tasks (
                        task_id TEXT PRIMARY KEY,
                        thread_id TEXT NOT NULL,
                        workspace TEXT NOT NULL DEFAULT '',
                        title TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'planning',
                        latest_run_id TEXT,
                        plan_version INTEGER NOT NULL DEFAULT 0,
                        scope_version INTEGER NOT NULL DEFAULT 0,
                        authorized_scope_version INTEGER NOT NULL DEFAULT 0,
                        authorized_scope_json TEXT,
                        delivery_blocked INTEGER NOT NULL DEFAULT 0,
                        delivery_block_reason TEXT NOT NULL DEFAULT '',
                        skipped_required_json TEXT NOT NULL DEFAULT '[]',
                        used_model_calls INTEGER NOT NULL DEFAULT 0,
                        used_tool_calls INTEGER NOT NULL DEFAULT 0,
                        used_tokens INTEGER,
                        used_duration_ms INTEGER NOT NULL DEFAULT 0,
                        used_cost_usd REAL,
                        cost_known INTEGER NOT NULL DEFAULT 0,
                        budget_limits_json TEXT NOT NULL DEFAULT '{}',
                        budget_exhausted INTEGER NOT NULL DEFAULT 0,
                        budget_exhausted_reason TEXT NOT NULL DEFAULT '',
                        milestones_json TEXT NOT NULL DEFAULT '[]',
                        notes_json TEXT NOT NULL DEFAULT '{}',
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    )"""
                )
                dev_task_columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(dev_tasks)")
                }
                for name, definition in (
                    ("used_model_calls", "INTEGER NOT NULL DEFAULT 0"),
                    ("used_tool_calls", "INTEGER NOT NULL DEFAULT 0"),
                    ("used_tokens", "INTEGER"),
                    ("used_duration_ms", "INTEGER NOT NULL DEFAULT 0"),
                    ("used_cost_usd", "REAL"),
                    ("cost_known", "INTEGER NOT NULL DEFAULT 0"),
                    ("budget_limits_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ("budget_exhausted", "INTEGER NOT NULL DEFAULT 0"),
                    ("budget_exhausted_reason", "TEXT NOT NULL DEFAULT ''"),
                    ("milestones_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("notes_json", "TEXT NOT NULL DEFAULT '{}'"),
                ):
                    if name not in dev_task_columns:
                        connection.execute(f"ALTER TABLE dev_tasks ADD COLUMN {name} {definition}")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_dev_tasks_thread_ws "
                    "ON dev_tasks(thread_id, workspace, updated_at DESC)"
                )
                # 持久化每一次计划版本快照；plan_version 随进度频繁递增，scope_version 仅在范围变更时递增。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS plan_versions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task_id TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        plan_version INTEGER NOT NULL,
                        scope_version INTEGER NOT NULL,
                        actor TEXT NOT NULL,
                        action TEXT NOT NULL,
                        summary TEXT NOT NULL DEFAULT '',
                        todos_json TEXT NOT NULL,
                        permission_preview_json TEXT NOT NULL DEFAULT '{}',
                        skipped_required_json TEXT NOT NULL DEFAULT '[]',
                        delivery_blocked INTEGER NOT NULL DEFAULT 0,
                        delivery_block_reason TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL,
                        UNIQUE(task_id, plan_version)
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_plan_versions_task "
                    "ON plan_versions(task_id, plan_version DESC)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_plan_versions_run "
                    "ON plan_versions(run_id, plan_version DESC)"
                )
                # P3.1 任务级计划授权记录：绑定任务、原工作区、范围版本、读写路径、命令及脚本摘要、目标实例与预算。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS plan_authorizations (
                        authorization_id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        thread_id TEXT NOT NULL,
                        workspace TEXT NOT NULL DEFAULT '',
                        scope_version INTEGER NOT NULL,
                        plan_version INTEGER NOT NULL,
                        write_paths_json TEXT NOT NULL DEFAULT '[]',
                        commands_json TEXT NOT NULL DEFAULT '[]',
                        acceptance_targets_json TEXT NOT NULL DEFAULT '[]',
                        budget_json TEXT NOT NULL DEFAULT '{}',
                        copy_root TEXT NOT NULL DEFAULT '',
                        source_baseline_json TEXT NOT NULL DEFAULT '{}',
                        status TEXT NOT NULL DEFAULT 'active',
                        approved_at REAL NOT NULL,
                        revoked_at REAL
                    )"""
                )
                auth_columns = {
                    row["name"] for row in connection.execute("PRAGMA table_info(plan_authorizations)")
                }
                if "copy_root" not in auth_columns:
                    connection.execute("ALTER TABLE plan_authorizations ADD COLUMN copy_root TEXT NOT NULL DEFAULT ''")
                if "source_baseline_json" not in auth_columns:
                    connection.execute("ALTER TABLE plan_authorizations ADD COLUMN source_baseline_json TEXT NOT NULL DEFAULT '{}'")
                if "revoke_reason" not in auth_columns:
                    connection.execute("ALTER TABLE plan_authorizations ADD COLUMN revoke_reason TEXT NOT NULL DEFAULT ''")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_plan_authorizations_task "
                    "ON plan_authorizations(task_id, approved_at DESC)"
                )
                # P4：同一开发任务跨工具、跨运行保存实际磁盘差异；摘要用于写后复核。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS dev_file_changes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task_id TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        call_id TEXT NOT NULL,
                        tool_name TEXT NOT NULL,
                        path TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        before_sha256 TEXT,
                        after_sha256 TEXT,
                        baseline_sha256 TEXT,
                        classification TEXT NOT NULL,
                        step_ids_json TEXT NOT NULL DEFAULT '[]',
                        acceptance_ids_json TEXT NOT NULL DEFAULT '[]',
                        diff TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_dev_file_changes_task "
                    "ON dev_file_changes(task_id, id DESC)"
                )
                # P5.1 / P5.2：按验收项单独记录每次检查的代码摘要、执行目录、命令、退出码、状态与失效标记。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS acceptance_checks (
                        check_id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        run_id TEXT NOT NULL,
                        call_id TEXT NOT NULL DEFAULT '',
                        acceptance_id TEXT NOT NULL,
                        step_id TEXT NOT NULL DEFAULT '',
                        required INTEGER NOT NULL DEFAULT 0,
                        code_digest TEXT NOT NULL DEFAULT '',
                        cwd TEXT NOT NULL DEFAULT '.',
                        argv_json TEXT NOT NULL DEFAULT '[]',
                        exit_code INTEGER,
                        status TEXT NOT NULL,
                        effective_passed INTEGER NOT NULL DEFAULT 0,
                        summary TEXT NOT NULL DEFAULT '',
                        checked_at REAL NOT NULL,
                        UNIQUE(task_id, acceptance_id, cwd, argv_json)
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_acceptance_checks_task "
                    "ON acceptance_checks(task_id, checked_at DESC)"
                )
                # P5.3：按任务、稳定验收项、失败行为与测试标识持久化问题修复轮次（换报错与重启不重置）。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS task_issues (
                        issue_id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        workspace TEXT NOT NULL DEFAULT '',
                        acceptance_id TEXT NOT NULL DEFAULT 'general',
                        failure_behavior TEXT NOT NULL DEFAULT '',
                        test_id TEXT NOT NULL DEFAULT '',
                        rounds_used INTEGER NOT NULL DEFAULT 0,
                        active_round INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'open',
                        last_error_summary TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_task_issues_task "
                    "ON task_issues(task_id, updated_at DESC)"
                )
                # P7.2：归档截图证据（独立于测试副本目录保存，清理副本后仍可回看）。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS task_screenshots (
                        shot_id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        run_id TEXT NOT NULL DEFAULT '',
                        workspace TEXT NOT NULL DEFAULT '',
                        acceptance_id TEXT NOT NULL DEFAULT 'general',
                        phase TEXT NOT NULL DEFAULT 'verify',
                        label TEXT NOT NULL DEFAULT '',
                        window_scope TEXT NOT NULL DEFAULT 'target_test_window',
                        status TEXT NOT NULL DEFAULT 'archived',
                        needs_recapture INTEGER NOT NULL DEFAULT 0,
                        sensitive_flagged INTEGER NOT NULL DEFAULT 0,
                        source_path TEXT NOT NULL DEFAULT '',
                        archived_path TEXT NOT NULL DEFAULT '',
                        sha256 TEXT NOT NULL DEFAULT '',
                        size_bytes INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_task_screenshots_task "
                    "ON task_screenshots(task_id, created_at DESC)"
                )
                # P7.2 / P7.4：归档交付报告（按原工作区与任务编号访问，区分验收通过、同步受阻和已交付）。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS task_reports (
                        task_id TEXT PRIMARY KEY,
                        workspace TEXT NOT NULL DEFAULT '',
                        title TEXT NOT NULL DEFAULT '',
                        plan_version INTEGER NOT NULL DEFAULT 0,
                        scope_version INTEGER NOT NULL DEFAULT 0,
                        sync_state TEXT NOT NULL DEFAULT 'not_synced',
                        sync_block_reason TEXT NOT NULL DEFAULT '',
                        report_json TEXT NOT NULL DEFAULT '{}',
                        report_md_path TEXT NOT NULL DEFAULT '',
                        updated_at REAL NOT NULL
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_task_reports_ws "
                    "ON task_reports(workspace, updated_at DESC)"
                )
                # P7.3 / P7.4：同步批次与逐文件写入前后状态记录（支持写后核对、中断恢复与补记）。
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS sync_batches (
                        sync_id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        workspace TEXT NOT NULL DEFAULT '',
                        copy_root TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'pending',
                        source_git_before_json TEXT NOT NULL DEFAULT '{}',
                        source_git_after_json TEXT NOT NULL DEFAULT '{}',
                        conflicts_json TEXT NOT NULL DEFAULT '[]',
                        error_message TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sync_batches_task "
                    "ON sync_batches(task_id, created_at DESC)"
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS sync_file_records (
                        sync_id TEXT NOT NULL,
                        path TEXT NOT NULL,
                        task_id TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        source_before_sha256 TEXT,
                        source_before_content TEXT,
                        target_after_sha256 TEXT,
                        actual_after_sha256 TEXT,
                        status TEXT NOT NULL DEFAULT 'pending',
                        error_message TEXT NOT NULL DEFAULT '',
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (sync_id, path)
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sync_file_records_task "
                    "ON sync_file_records(task_id, updated_at DESC)"
                )
                connection.execute(
                    "INSERT INTO runtime_metadata(key, value) VALUES ('schema_version', '3.4') "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
                )
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS artifacts (
                        artifact_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        thread_id TEXT NOT NULL,
                        workspace TEXT NOT NULL,
                        task_name TEXT NOT NULL,
                        path TEXT NOT NULL,
                        relative_path TEXT NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'verified_report',
                        size_bytes INTEGER,
                        sha256 TEXT,
                        created_at REAL NOT NULL,
                        UNIQUE(run_id, path)
                    )"""
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS idx_artifacts_workspace ON artifacts(workspace, created_at DESC)"
                )

            # 指令和输出可能包含用户数据；POSIX 下数据库文件仅允许当前用户读写。
            if os.name != "nt":
                self.path.chmod(0o600)

            # 只有 schema 与权限设置全部成功后才开放快速路径。
            self._initialized = True

    def load_or_seed_tasks(self, defaults: list[dict]) -> list[dict]:
        """读取任务表；数据库首次初始化时将代码默认任务写入表中。

        参数：
            defaults：由 `ScheduledTask` 转成的普通字典列表。

        返回：
            按首次插入顺序排列的任务字典列表。
        """
        self.initialize()
        with self._connect() as connection:
            # 用写事务保护「检查初始化标记 → 插入默认任务」这一对操作。
            connection.execute("BEGIN IMMEDIATE")
            initialized = connection.execute(
                "SELECT value FROM runtime_metadata WHERE key = 'scheduled_tasks_initialized'"
            ).fetchone()
            if initialized is None:
                # 只在新数据库第一次读任务时种入默认列表，不覆盖用户后续编辑。
                connection.executemany(
                    """
                    INSERT INTO scheduled_tasks(name, cron, instruction, allow_write, allow_external_read, enabled)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            task["name"],
                            task["cron"],
                            task["instruction"],
                            int(task["allow_write"]),
                            int(bool(task.get("allow_external_read", False))),
                            int(task["enabled"]),
                        )
                        for task in defaults
                    ],
                )
                # 即使默认列表为空也记录初始化完成，避免未来启动时误认为是新数据库。
                connection.execute(
                    "INSERT INTO runtime_metadata(key, value) VALUES (?, ?)",
                    ("scheduled_tasks_initialized", "1"),
                )

            # rowid 保留任务首次进入注册表的顺序，方便 UI 保持稳定排序。
            rows = connection.execute(
                "SELECT name, cron, instruction, allow_write, allow_external_read, enabled "
                "FROM scheduled_tasks ORDER BY rowid"
            ).fetchall()
        # SQLite 的 0/1 整数转换回 Python bool，避免向业务层泄露存储细节。
        return [
            {
                "name": row["name"],
                "cron": row["cron"],
                "instruction": row["instruction"],
                "allow_write": bool(row["allow_write"]),
                "allow_external_read": bool(row["allow_external_read"]),
                "enabled": bool(row["enabled"]),
            }
            for row in rows
        ]

    def save_task(self, task: dict) -> None:
        """插入或覆盖一个任务定义。

        参数：
            task：含 `name`、`cron`、`instruction`、`allow_write`、`allow_external_read`、`enabled` 的字典。
        """
        self.initialize()
        with self._connect() as connection:
            # 以任务名为唯一键；同名 POST 更新已有定义，不生成重复任务。
            connection.execute(
                """
                INSERT INTO scheduled_tasks(name, cron, instruction, allow_write, allow_external_read, enabled)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    cron = excluded.cron,
                    instruction = excluded.instruction,
                    allow_write = excluded.allow_write,
                    allow_external_read = excluded.allow_external_read,
                    enabled = excluded.enabled
                """,
                (
                    task["name"], task["cron"], task["instruction"],
                    int(task["allow_write"]),
                    int(bool(task.get("allow_external_read", False))),
                    int(task["enabled"]),
                ),
            )

    def delete_task(self, name: str) -> None:
        """按任务名删除持久定义；不存在时保持幂等。"""
        self.initialize()
        with self._connect() as connection:
            connection.execute("DELETE FROM scheduled_tasks WHERE name = ?", (name,))

    def start_run(
        self,
        *,
        run_id: str,
        thread_id: str,
        task_name: str,
        trigger: str,
        instruction: str,
        started_at: float | None = None,
        workspace: str | None = None,
        repair_source_run_id: str | None = None,
        repair_source_call_id: str | None = None,
        resume_source_run_id: str | None = None,
        dev_task_id: str | None = None,
        model_provider: str | None = None,
        model_name: str | None = None,
    ) -> None:
        """登记一次 Agent 运行。

        该行先以 `running` 状态写入，执行终态由 `finish_run()` 更新。
        进程在两步之间退出时，下一次服务启动会将其标记为 `interrupted`。
        """
        self.initialize()
        with self._connect() as connection:
            if workspace is not None:
                # 归属和首条运行在同一事务内提交。两次启动即使来自不同进程，
                # 也只会有一个目录取得这个会话，失败的一方不会留下运行记录。
                connection.execute(
                    "INSERT INTO thread_workspaces(thread_id, workspace) VALUES (?, ?) "
                    "ON CONFLICT(thread_id) DO NOTHING", (thread_id, workspace),
                )
                owner = connection.execute(
                    "SELECT workspace FROM thread_workspaces WHERE thread_id = ?", (thread_id,),
                ).fetchone()["workspace"]
                if owner != workspace:
                    raise ThreadWorkspaceConflict("此会话属于其他工作目录，请先切换目录。")
            if repair_source_run_id or repair_source_call_id:
                source_valid = connection.execute(
                    "SELECT 1 FROM agent_runs r JOIN command_executions c ON c.run_id = r.run_id "
                    "JOIN thread_workspaces tw ON tw.thread_id = r.thread_id "
                    "WHERE r.run_id = ? AND r.thread_id = ? AND r.status != 'running' "
                    "AND c.call_id = ? AND c.status = 'failed' AND c.workspace = ? "
                    "AND tw.workspace = ? LIMIT 1",
                    (repair_source_run_id, thread_id, repair_source_call_id, workspace, workspace),
                ).fetchone()
                if source_valid is None:
                    raise ThreadWorkspaceConflict("失败检查已变化或不属于当前工作目录，不能启动修复。")
            if resume_source_run_id:
                source = connection.execute(
                    "SELECT rowid, status, thread_id FROM agent_runs WHERE run_id = ?",
                    (resume_source_run_id,),
                ).fetchone()
                newer = source is not None and connection.execute(
                    "SELECT 1 FROM agent_runs WHERE thread_id = ? AND rowid > ? LIMIT 1",
                    (thread_id, source["rowid"]),
                ).fetchone()
                if source is None or source["status"] not in {"interrupted", "paused"} or source["thread_id"] != thread_id or newer:
                    raise ThreadWorkspaceConflict("暂停/中断记录已变化或会话已有后续运行，不能续跑。")
            connection.execute(
                """
                INSERT INTO agent_runs(
                    run_id, thread_id, task_name, trigger_source, instruction,
                    status, started_at, resume_source_run_id, dev_task_id, model_provider, model_name
                ) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)
                """,
                (
                    run_id, thread_id, redact_sensitive_text(task_name), trigger,
                    redact_sensitive_text(instruction),
                    started_at if started_at is not None else time.time(), resume_source_run_id,
                    dev_task_id,
                    redact_sensitive_text(model_provider) if model_provider is not None else None,
                    redact_sensitive_text(model_name) if model_name is not None else None,
                ),
            )
            if dev_task_id:
                connection.execute(
                    "UPDATE dev_tasks SET latest_run_id = ?, updated_at = ? WHERE task_id = ?",
                    (run_id, started_at if started_at is not None else time.time(), dev_task_id),
                )
            if repair_source_run_id and repair_source_call_id:
                connection.execute(
                    "INSERT INTO repair_sessions(repair_run_id, source_run_id, source_call_id, thread_id, workspace, started_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (run_id, repair_source_run_id, repair_source_call_id, thread_id, workspace,
                     started_at if started_at is not None else time.time()),
                )

    def record_run_event(self, run_id: str, sequence: int, event_type: str, payload: dict[str, Any]) -> None:
        """持久化单次运行的关键事件（脱敏），供断线重连按序号补发。"""
        if not run_id or sequence <= 0:
            return
        self.initialize()
        serialized = redact_sensitive_text(json.dumps(payload, ensure_ascii=False, default=str))
        with self._connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO run_events(run_id, sequence, event_type, payload_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (run_id, sequence, event_type, serialized, time.time()),
            )

    def list_run_events(
        self, run_id: str, *, after_sequence: int = 0, workspace: str | None = None,
    ) -> list[dict[str, Any]] | None:
        """按序号增量读取一次运行的持久化事件；无权限或不存在时返回 None。"""
        if self.get_run(run_id, workspace=workspace) is None:
            return None
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM run_events "
                "WHERE run_id = ? AND sequence > ? ORDER BY sequence ASC",
                (run_id, max(after_sequence, 0)),
            ).fetchall()
        events: list[dict[str, Any]] = []
        for row in rows:
            try:
                parsed = json.loads(row["payload_json"])
            except ValueError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
        return events

    def record_run_call(self, record: dict) -> None:
        """即时保存一次模型或工具调用的最小元数据。"""
        kind = record.get("kind")
        status = record.get("status")
        if kind not in {"model", "tool"} or status not in {"succeeded", "failed"}:
            raise ValueError("调用轨迹类型或状态无效")
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO run_call_records "
                "(run_id, call_id, kind, name, status, duration_ms, error_type, "
                "input_tokens, output_tokens, total_tokens, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (record["run_id"], record["call_id"], kind,
                 redact_sensitive_text(record.get("name", "")), status,
                 record["duration_ms"], record.get("error_type"),
                 record.get("input_tokens"), record.get("output_tokens"),
                 record.get("total_tokens"), time.time()),
            )

    def get_run_calls(self, run_id: str, *, workspace: str | None = None) -> list[dict] | None:
        """先核对运行归属，再按完成顺序返回可展示的调用轨迹。"""
        self.initialize()
        scope, params = self._run_scope(workspace)
        with self._connect() as connection:
            owner = connection.execute(
                f"SELECT 1 FROM agent_runs WHERE run_id = ? AND {scope}",
                (run_id, *params),
            ).fetchone()
            if owner is None:
                return None
            rows = connection.execute(
                "SELECT call_id, kind, name, status, duration_ms, error_type, "
                "input_tokens, output_tokens, total_tokens, finished_at "
                "FROM run_call_records WHERE run_id = ? ORDER BY id", (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def finish_run(
        self,
        run_id: str,
        *,
        status: str,
        output: str = "",
        error: str | None = None,
        duration_ms: int | None = None,
        message_count: int | None = None,
        finished_at: float | None = None,
        verified_report_path: str | None = None,
        metrics: dict[str, int | None] | None = None,
        context_debug: dict | None = None,
    ) -> bool:
        """更新运行终态与结果。

        参数：
            status：内部状态之一，如 `succeeded`、`failed`、`cancelled`。
            output：最终回答；没有成功输出时为空字符串。
            error：失败或取消说明；正常完成时为 None。
            duration_ms：运行耗时；未知时为 None。
            message_count：Agent 最终消息数；未知时为 None。

        返回：
            True 表示本次调用完成了从 running 到终态的转换；False 表示
            记录不存在或已经是终态。终态一经写入不能被迟到的错误覆盖。
        """
        self.initialize()
        metrics = metrics or {}
        completed_at = finished_at if finished_at is not None else time.time()
        debug_json = json.dumps(context_debug, ensure_ascii=False) if context_debug else None
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE agent_runs
                SET status = ?, output = ?, error = ?,
                    duration_ms = COALESCE(?, MAX(0, CAST((? - started_at) * 1000 AS INTEGER))),
                    message_count = ?, finished_at = ?, verified_report_path = ?,
                    model_calls = ?, model_errors = ?, model_duration_ms = ?,
                    input_tokens = ?, output_tokens = ?, total_tokens = ?,
                    tool_calls = ?, tool_errors = ?, tool_duration_ms = ?,
                    context_debug_json = COALESCE(?, context_debug_json)
                WHERE run_id = ?
                  AND status = 'running'
                """,
                (
                    status, redact_sensitive_text(output),
                    redact_sensitive_text(error) if error is not None else None,
                    duration_ms, completed_at, message_count, completed_at,
                    verified_report_path if status == "succeeded" else None,
                    *(metrics.get(key) for key in (
                        "model_calls", "model_errors", "model_duration_ms", "input_tokens",
                        "output_tokens", "total_tokens", "tool_calls", "tool_errors", "tool_duration_ms",
                    )),
                    debug_json,
                    run_id,
                ),
            )
            return cursor.rowcount > 0

    def record_approval(
        self, run_id: str, call_id: str, tool_name: str, risk_level: str,
        outcome: str, decided_at: float, *, basis: str = "", scope_version: int = 0,
    ) -> None:
        """在放行工具前保存一次审批决定及批准依据；重复 call_id 不能覆盖旧决定。"""
        if outcome not in {"approved", "rejected", "timed_out", "cancelled", "failed"}:
            raise ValueError("审批结果无效")
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO approval_decisions "
                "(run_id, call_id, tool_name, risk_level, outcome, decided_at, approval_basis, scope_version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, call_id, tool_name, risk_level, outcome, decided_at, basis or "", int(scope_version or 0)),
            )

    def record_approved_tool_result(
        self, run_id: str, call_id: str, *, status: str,
        duration_ms: int | None = None, backup_ids: list[str] | None = None,
    ) -> None:
        """只更新已批准调用的执行结果；没有审批记录时不推断授权。"""
        if status not in {"running", "succeeded", "failed"}:
            raise ValueError("工具执行状态无效")
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                "UPDATE approval_decisions SET execution_status = ?, "
                "execution_duration_ms = COALESCE(?, execution_duration_ms), "
                "backup_ids = CASE WHEN ? IS NULL THEN backup_ids ELSE ? END "
                "WHERE run_id = ? AND call_id = ? AND outcome = 'approved'",
                (
                    status, duration_ms,
                    None if backup_ids is None else 1,
                    json.dumps(backup_ids, ensure_ascii=False) if backup_ids is not None else None,
                    run_id, call_id,
                ),
            )

    def get_run_approvals(self, run_id: str, *, workspace: str | None = None) -> list[dict] | None:
        """读取一次运行的审批、执行状态及同 call_id 的命令结果。"""
        self.initialize()
        scope, params = self._run_scope(workspace)
        with self._connect() as connection:
            owner = connection.execute(
                f"SELECT 1 FROM agent_runs WHERE run_id = ? AND {scope}",
                (run_id, *params),
            ).fetchone()
            if owner is None:
                return None
            rows = connection.execute(
                "SELECT a.call_id, a.tool_name, a.risk_level, a.outcome, a.decided_at, "
                "a.execution_status, a.execution_duration_ms, a.backup_ids, "
                "a.approval_basis, a.scope_version, "
                "c.category AS command_category, c.status AS command_status, c.exit_code "
                "FROM approval_decisions a LEFT JOIN command_executions c "
                "ON c.run_id = a.run_id AND c.call_id = a.call_id "
                "WHERE a.run_id = ? ORDER BY a.decided_at, a.rowid",
                (run_id,),
            ).fetchall()
        results = []
        for row in rows:
            item = dict(row)
            item["backup_ids"] = self._safe_json_string_list(item["backup_ids"])
            results.append(item)
        return results

    def start_command_execution(
        self,
        *,
        run_id: str,
        call_id: str,
        category: str,
        argv: str,
        cwd: str,
        timeout_seconds: int,
        started_at: float | None = None,
        workspace: str | None = None,
        repair_run_id: str | None = None,
        repair_source_run_id: str | None = None,
        repair_source_call_id: str | None = None,
        repair_round: int | None = None,
    ) -> int:
        """写入一条待完成的开发命令审计记录并返回其主键。"""
        self.initialize()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO command_executions(
                    run_id, call_id, category, argv, cwd, timeout_seconds, status, started_at,
                    workspace, repair_run_id, repair_source_run_id, repair_source_call_id, repair_round
                ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id, call_id, category, redact_sensitive_text(argv), cwd,
                    timeout_seconds, started_at if started_at is not None else time.time(),
                    workspace, repair_run_id, repair_source_run_id, repair_source_call_id, repair_round,
                ),
            )
            return int(cursor.lastrowid)

    def finish_command_execution(
        self,
        execution_id: int,
        *,
        status: str,
        exit_code: int | None,
        output_summary: str,
        finished_at: float | None = None,
    ) -> None:
        """收敛命令审计终态；仅允许首次从 running 写入。"""
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE command_executions
                SET status = ?, exit_code = ?, output_summary = ?, finished_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (
                    status, exit_code, redact_sensitive_text(output_summary),
                    finished_at if finished_at is not None else time.time(), execution_id,
                ),
            )

    def get_failed_command_for_thread(self, *, run_id: str, call_id: str, thread_id: str, workspace: str | None = None) -> dict | None:
        """读取同一会话内可用于修复的失败命令审计记录。"""
        self.initialize()
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT c.argv, c.cwd, c.timeout_seconds, c.output_summary, c.workspace
                FROM command_executions AS c
                JOIN agent_runs AS r ON r.run_id = c.run_id
                WHERE c.run_id = ? AND c.call_id = ? AND r.thread_id = ?
                  AND c.status = 'failed' AND r.status != 'running' AND c.workspace IS NOT NULL
                  AND c.workspace = ? AND c.workspace = (
                    SELECT workspace FROM thread_workspaces WHERE thread_id = ?
                  )
                LIMIT 1
                """,
                (run_id, call_id, thread_id, workspace, thread_id),
            ).fetchone()
        if row is None:
            return None
        try:
            argv = json.loads(row["argv"])
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(argv, list) or not all(isinstance(item, str) for item in argv):
            return None
        return {"argv": argv, "cwd": row["cwd"], "timeout_seconds": row["timeout_seconds"], "output_summary": row["output_summary"]}

    def update_repair_session(self, repair_run_id: str, *, status: str | None = None, attempts: int | None = None, backup_id: str | None = None) -> None:
        """保存修复轮次、终态和可恢复备份标识。"""
        self.initialize()
        with self._connect() as connection:
            row = connection.execute("SELECT backup_ids FROM repair_sessions WHERE repair_run_id = ?", (repair_run_id,)).fetchone()
            if row is None:
                return
            backups = self._safe_json_string_list(row["backup_ids"])
            if backup_id and backup_id not in backups:
                backups.append(backup_id)
            connection.execute(
                "UPDATE repair_sessions SET status = COALESCE(?, status), attempts = COALESCE(?, attempts), "
                "backup_ids = ?, finished_at = CASE WHEN ? IS NULL OR ? = 'running' THEN finished_at ELSE ? END "
                "WHERE repair_run_id = ?",
                (status, attempts, json.dumps(backups), status, status, time.time(), repair_run_id),
            )

    def create_repair_change_group(
        self, group_id: str, repair_run_id: str, round_number: int,
        workspace: str, files: list[dict],
    ) -> None:
        """原子保存已批准的整组写前内容；记录提交后才可开始写文件。

        files 各项包含工作区相对路径、写前原文、写前及预期写后 SHA-256。
        同一轮只能有一组；失败时事务回滚，不留下半组记录。
        """
        if not files or round_number < 1:
            raise ValueError("整组修复需要文件和有效轮次。")
        paths = [item["path"] for item in files]
        if len(paths) != len(set(paths)):
            raise ValueError("整组修复中不能重复列出同一文件。")
        for item in files:
            path = item["path"]
            if (not isinstance(path, str) or not path or Path(path).is_absolute()
                    or ".." in Path(path).parts or path in {".", "./"}):
                raise ValueError("整组文件路径必须位于工作区内。")
            before = item["before_content"]
            if (not isinstance(before, str)
                    or hashlib.sha256(before.encode("utf-8")).hexdigest() != item["before_sha256"]):
                raise ValueError("整组文件写前内容摘要不匹配。")
            after_sha256 = item["after_sha256"]
            if not isinstance(after_sha256, str) or len(after_sha256) != 64 or any(
                digit not in "0123456789abcdef" for digit in after_sha256
            ):
                raise ValueError("整组文件写后摘要无效。")
        self.initialize()
        with self._connect() as connection:
            session = connection.execute(
                "SELECT 1 FROM repair_sessions rs JOIN agent_runs r ON r.run_id = rs.repair_run_id "
                "WHERE rs.repair_run_id = ? AND rs.workspace = ? AND r.status = 'running'",
                (repair_run_id, workspace),
            ).fetchone()
            if session is None:
                raise ValueError("修复任务不存在、已结束或工作区不匹配。")
            now = time.time()
            connection.execute(
                "INSERT INTO repair_change_groups(group_id, repair_run_id, round_number, workspace, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (group_id, repair_run_id, round_number, workspace, now, now),
            )
            connection.executemany(
                "INSERT INTO repair_change_files(group_id, path, before_content, before_sha256, after_sha256) "
                "VALUES (?, ?, ?, ?, ?)",
                [(group_id, item["path"], item["before_content"], item["before_sha256"],
                  item["after_sha256"]) for item in files],
            )

    def update_repair_change_file(
        self, group_id: str, path: str, *, status: str, backup_id: str | None = None,
    ) -> None:
        """持久化单文件备份或写入进度，保留已记录的备份 ID。"""
        if status not in {"backed_up", "written", "rolled_back", "conflict"}:
            raise ValueError("无效的整组文件状态。")
        self.initialize()
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE repair_change_files SET status = ?, backup_id = COALESCE(?, backup_id) "
                "WHERE group_id = ? AND path = ?",
                (status, backup_id, group_id, path),
            )
            if cursor.rowcount != 1:
                raise ValueError("整组文件记录不存在。")
            connection.execute(
                "UPDATE repair_change_groups SET updated_at = ? WHERE group_id = ?",
                (time.time(), group_id),
            )

    def update_repair_change_group(self, group_id: str, *, status: str) -> None:
        """保存整组终态或恢复状态。"""
        if status not in {"applying", "applied", "pending_check", "rolled_back", "conflict", "verified"}:
            raise ValueError("无效的整组状态。")
        self.initialize()
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE repair_change_groups SET status = ?, updated_at = ? WHERE group_id = ?",
                (status, time.time(), group_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("整组修复记录不存在。")

    def mark_repair_change_group_checked(self, repair_run_id: str, round_number: int) -> None:
        """原命令产生复验结果后，结束对应轮次的待验证状态。"""
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                "UPDATE repair_change_groups SET status = 'verified', updated_at = ? "
                "WHERE repair_run_id = ? AND round_number = ? AND status = 'applied'",
                (time.time(), repair_run_id, round_number),
            )

    def get_repair_change_group(self, group_id: str, *, workspace: str) -> dict | None:
        """按工作区读取整组记录和各文件原文，供恢复流程核对摘要。"""
        self.initialize()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM repair_change_groups WHERE group_id = ? AND workspace = ?",
                (group_id, workspace),
            ).fetchone()
            if row is None:
                return None
            files = connection.execute(
                "SELECT * FROM repair_change_files WHERE group_id = ? ORDER BY rowid",
                (group_id,),
            ).fetchall()
        return {**dict(row), "files": [dict(item) for item in files]}

    def unfinished_repair_change_groups(self, workspace: str) -> list[str]:
        """列出当前工作区待核对的整组 ID，供重启和切换工作区时恢复。"""
        self.initialize()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT group_id FROM repair_change_groups WHERE workspace = ? "
                "AND status IN ('prepared', 'applying', 'applied', 'conflict') "
                "ORDER BY created_at, rowid",
                (workspace,),
            ).fetchall()
        return [row["group_id"] for row in rows]

    def recoverable_repair_change_groups(self, workspace: str) -> list[str]:
        """仅列出所属运行已结束的组；当前进程仍在写入的组不得恢复。"""
        self.initialize()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT g.group_id FROM repair_change_groups g "
                "JOIN agent_runs r ON r.run_id = g.repair_run_id "
                "WHERE g.workspace = ? AND r.status != 'running' "
                "AND g.status IN ('prepared', 'applying', 'applied') "
                "ORDER BY g.created_at, g.rowid",
                (workspace,),
            ).fetchall()
        return [row["group_id"] for row in rows]

    def protected_repair_backup_ids(self, workspace: str) -> set[str]:
        """列出未完成整组引用的备份，供备份清理流程保留。"""
        self.initialize()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT f.backup_id FROM repair_change_files f "
                "JOIN repair_change_groups g ON g.group_id = f.group_id "
                "WHERE g.workspace = ? AND g.status NOT IN ('rolled_back', 'verified') "
                "AND f.backup_id IS NOT NULL",
                (workspace,),
            ).fetchall()
        return {row["backup_id"] for row in rows}

    def get_run_checks(self, run_id: str, *, workspace: str | None = None) -> list[dict] | None:
        """读取运行命令审计和关联修复记录；workspace 不匹配时返回 None。"""
        self.initialize()
        scope, params = self._run_scope(workspace)
        with self._connect() as connection:
            owner = connection.execute(f"SELECT 1 FROM agent_runs WHERE run_id = ? AND {scope}", (run_id, *params)).fetchone()
            if owner is None:
                return None
            rows = connection.execute(
                "SELECT c.*, r.thread_id, r.status AS run_status, tw.workspace AS thread_workspace, "
                "rs.status AS repair_status, rs.attempts AS repair_attempts, rs.backup_ids "
                "FROM command_executions c LEFT JOIN repair_sessions rs "
                "ON rs.repair_run_id = c.repair_run_id JOIN agent_runs r ON r.run_id = c.run_id "
                "LEFT JOIN thread_workspaces tw ON tw.thread_id = r.thread_id "
                "WHERE c.run_id = ? ORDER BY c.id", (run_id,),
            ).fetchall()
            related = connection.execute(
                "SELECT * FROM repair_sessions WHERE source_run_id = ? ORDER BY started_at", (run_id,),
            ).fetchall()
        related_by_call: dict[str, list[dict]] = {}
        for session in related:
            related_by_call.setdefault(session["source_call_id"], []).append(dict(session))
        result = []
        for row in rows:
            item = dict(row)
            item["argv"] = self._safe_json_string_list(item["argv"])
            item["repair_backup_ids"] = self._safe_json_string_list(item.pop("backup_ids"))
            sessions = related_by_call.get(item["call_id"], [])
            if sessions:
                item["repair_rounds"] = sum(session["attempts"] for session in sessions)
            else:
                item["repair_rounds"] = item["repair_attempts"] or item["repair_round"] or 0
            item["repair_sessions"] = [
                {"status": session["status"], "attempts": session["attempts"],
                 "backup_ids": self._safe_json_string_list(session["backup_ids"])}
                for session in sessions
            ]
            if not sessions and item["repair_status"] is not None:
                item["repair_sessions"] = [{
                    "status": item["repair_status"],
                    "attempts": item["repair_attempts"] or 0,
                    "backup_ids": item["repair_backup_ids"],
                }]
            item["repair_backup_ids"] = list(dict.fromkeys(
                [*item["repair_backup_ids"], *(backup for session in item["repair_sessions"] for backup in session["backup_ids"])]
            ))
            item["repairable"] = bool(
                item["status"] == "failed" and item["run_status"] != "running" and item["workspace"] is not None
                and item["workspace"] == item["thread_workspace"]
                and item["cwd"] is not None and item["argv"]
            )
            result.append(item)
        return result

    @staticmethod
    def _safe_json_string_list(value: str | None) -> list[str]:
        """解析可能来自旧数据库的字符串列表；损坏或不完整数据按空列表展示。"""
        try:
            decoded = json.loads(value or "[]")
        except (TypeError, json.JSONDecodeError):
            return []
        return decoded if isinstance(decoded, list) and all(isinstance(item, str) for item in decoded) else []

    def mark_interrupted_runs(self) -> int:
        """将服务上次退出时未结束的运行改为 `interrupted`。

        返回：
            被更新的记录数。
        """
        self.initialize()
        with self._connect() as connection:
            now = time.time()
            connection.execute(
                "UPDATE command_executions SET status = 'interrupted', finished_at = ? "
                "WHERE status = 'running'", (now,),
            )
            connection.execute(
                "UPDATE approval_decisions SET execution_status = 'interrupted' "
                "WHERE execution_status = 'running' AND run_id IN "
                "(SELECT run_id FROM agent_runs WHERE status = 'running')"
            )
            connection.execute(
                "UPDATE repair_sessions SET status = 'interrupted', finished_at = ? "
                "WHERE status = 'running' AND repair_run_id IN "
                "(SELECT run_id FROM agent_runs WHERE status = 'running')", (now,),
            )
            cursor = connection.execute(
                """
                UPDATE agent_runs
                SET status = 'interrupted',
                    error = '服务重启时任务仍在运行',
                    finished_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            return cursor.rowcount

    def thread_workspaces(self, thread_id: str | None = None) -> dict[str, str]:
        """读取会话归属索引；列出检查点时一次取回，恢复或删除时只查指定会话。"""
        self.initialize()
        with self._connect() as connection:
            sql = "SELECT thread_id, workspace FROM thread_workspaces"
            params = ()
            if thread_id is not None:
                sql += " WHERE thread_id = ?"
                params = (thread_id,)
            rows = connection.execute(sql, params)
            return {row["thread_id"]: row["workspace"] for row in rows}

    def get_thread_index(self, thread_ids: list[str]) -> dict[str, dict]:
        """批量读取会话列表轻量化元数据缓存。"""
        if not thread_ids:
            return {}
        self.initialize()
        result: dict[str, dict] = {}
        with self._connect() as connection:
            for index in range(0, len(thread_ids), 400):
                batch = thread_ids[index : index + 400]
                placeholders = ",".join("?" for _ in batch)
                rows = connection.execute(
                    f"SELECT thread_id, checkpoint_id, title, preview, message_count, has_user_message "
                    f"FROM thread_index WHERE thread_id IN ({placeholders})",
                    batch,
                ).fetchall()
                for row in rows:
                    result[row["thread_id"]] = {
                        "checkpoint_id": row["checkpoint_id"],
                        "title": row["title"],
                        "preview": row["preview"],
                        "message_count": int(row["message_count"]),
                        "has_user_message": bool(row["has_user_message"]),
                    }
        return result

    def upsert_thread_index(self, entries: list[dict]) -> None:
        """批量写入或更新会话列表轻量化元数据缓存。"""
        if not entries:
            return
        self.initialize()
        now = time.time()
        with self._connect() as connection:
            connection.executemany(
                """
                INSERT INTO thread_index(
                    thread_id, checkpoint_id, title, preview, message_count, has_user_message, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    checkpoint_id = excluded.checkpoint_id,
                    title = excluded.title,
                    preview = excluded.preview,
                    message_count = excluded.message_count,
                    has_user_message = excluded.has_user_message,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        entry["thread_id"],
                        entry["checkpoint_id"],
                        entry["title"],
                        entry["preview"],
                        int(entry["message_count"]),
                        1 if entry.get("has_user_message", True) else 0,
                        now,
                    )
                    for entry in entries
                ],
            )
            try:
                for entry in entries:
                    if not entry.get("has_user_message", True):
                        continue
                    tid = entry["thread_id"]
                    search_text = " ".join(
                        part for part in (entry.get("title", ""), entry.get("preview", "")) if part
                    ).strip()
                    connection.execute("DELETE FROM thread_search_fts WHERE thread_id = ?", (tid,))
                    if search_text:
                        connection.execute(
                            "INSERT INTO thread_search_fts(thread_id, content) VALUES (?, ?)",
                            (tid, search_text),
                        )
            except sqlite3.OperationalError:
                pass

    def get_thread_meta(self, thread_ids: list[str]) -> dict[str, dict]:
        """批量读取会话自定义标题与置顶状态。"""
        if not thread_ids:
            return {}
        self.initialize()
        result: dict[str, dict] = {}
        with self._connect() as connection:
            for index in range(0, len(thread_ids), 400):
                batch = thread_ids[index : index + 400]
                placeholders = ",".join("?" for _ in batch)
                rows = connection.execute(
                    f"SELECT thread_id, title, pinned, updated_at FROM thread_meta "
                    f"WHERE thread_id IN ({placeholders})",
                    batch,
                ).fetchall()
                for row in rows:
                    result[row["thread_id"]] = {
                        "title": row["title"],
                        "pinned": bool(row["pinned"]),
                        "updated_at": float(row["updated_at"]),
                    }
        return result

    def update_thread_meta(
        self,
        thread_id: str,
        *,
        title: str | None = None,
        pinned: bool | None = None,
    ) -> dict:
        """更新会话自定义标题或置顶状态，并返回最新元数据。"""
        self.initialize()
        now = time.time()
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT title, pinned FROM thread_meta WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            new_title = (existing["title"] if existing else "") if title is None else title.strip()
            new_pinned = (bool(existing["pinned"]) if existing else False) if pinned is None else bool(pinned)
            connection.execute(
                """
                INSERT INTO thread_meta(thread_id, title, pinned, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    title = excluded.title,
                    pinned = excluded.pinned,
                    updated_at = excluded.updated_at
                """,
                (thread_id, new_title, 1 if new_pinned else 0, now),
            )
        return {
            "thread_id": thread_id,
            "title": new_title,
            "pinned": new_pinned,
            "updated_at": now,
        }

    def upsert_thread_search(self, thread_id: str, content: str) -> None:
        """更新会话 FTS5 搜索文本（如 instruction、最终回复）。"""
        self.initialize()
        text = content.strip()
        with self._connect() as connection:
            try:
                connection.execute("DELETE FROM thread_search_fts WHERE thread_id = ?", (thread_id,))
                if text:
                    connection.execute(
                        "INSERT INTO thread_search_fts(thread_id, content) VALUES (?, ?)",
                        (thread_id, text),
                    )
            except sqlite3.OperationalError:
                pass

    def search_threads(
        self,
        query: str,
        *,
        workspace: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """按关键字检索会话标题、instruction 与最终回复；优先使用 FTS5。"""
        self.initialize()
        keyword = query.strip()
        if not keyword:
            return []
        scope, scope_params = self._run_scope(workspace)
        matched_ids: set[str] = set()
        with self._connect() as connection:
            # 1. 优先查 FTS5（对任意用户字符做双引号短语转义防语法错误）
            escaped = '"' + keyword.replace('"', '""') + '"'
            try:
                rows = connection.execute(
                    "SELECT DISTINCT thread_id FROM thread_search_fts WHERE thread_search_fts MATCH ? LIMIT ?",
                    (escaped, limit * 2),
                ).fetchall()
                matched_ids.update(row["thread_id"] for row in rows)
            except sqlite3.OperationalError:
                pass

            like_pat = f"%{keyword}%"
            # 2. 同时匹配自定义标题、索引摘要以及 agent_runs 的 instruction 与 output
            for sql in (
                "SELECT thread_id FROM thread_meta WHERE title LIKE ? LIMIT ?",
                "SELECT thread_id FROM thread_index WHERE (title LIKE ? OR preview LIKE ?) AND has_user_message = 1 LIMIT ?",
                f"SELECT DISTINCT thread_id FROM agent_runs WHERE {scope} AND (instruction LIKE ? OR output LIKE ?) LIMIT ?",
            ):
                if "thread_meta" in sql:
                    rows = connection.execute(sql, (like_pat, limit * 2)).fetchall()
                elif "thread_index" in sql:
                    rows = connection.execute(sql, (like_pat, like_pat, limit * 2)).fetchall()
                else:
                    rows = connection.execute(sql, (*scope_params, like_pat, like_pat, limit * 2)).fetchall()
                matched_ids.update(row["thread_id"] for row in rows)

            if not matched_ids:
                return []

            # 工作区隔离过滤
            if workspace is not None:
                owners = self.thread_workspaces()
                matched_ids = {tid for tid in matched_ids if owners.get(tid, "") == workspace}
                if not matched_ids:
                    return []

            ids_list = list(matched_ids)[:limit * 2]
            placeholders = ",".join("?" for _ in ids_list)
            idx_rows = connection.execute(
                f"SELECT thread_id, title, preview, message_count, updated_at FROM thread_index "
                f"WHERE thread_id IN ({placeholders})",
                ids_list,
            ).fetchall()
            idx_map = {row["thread_id"]: dict(row) for row in idx_rows}
            meta_map = self.get_thread_meta(ids_list)

            # 对仅存在 agent_runs 但尚未写入 thread_index 的会话补齐展示字段
            missing = [tid for tid in ids_list if tid not in idx_map]
            run_map: dict[str, dict] = {}
            if missing:
                mp = ",".join("?" for _ in missing)
                rrows = connection.execute(
                    f"SELECT thread_id, task_name, instruction, output, started_at FROM agent_runs "
                    f"WHERE thread_id IN ({mp}) ORDER BY rowid DESC",
                    missing,
                ).fetchall()
                for rr in rrows:
                    tid = rr["thread_id"]
                    if tid not in run_map:
                        run_map[tid] = {
                            "title": (rr["task_name"] or rr["instruction"] or "未命名会话")[:60],
                            "preview": (rr["output"] or rr["instruction"] or "")[:140],
                            "message_count": 0,
                            "updated_at": float(rr["started_at"] or 0),
                        }

        results: list[dict] = []
        for tid in ids_list:
            idx = idx_map.get(tid) or run_map.get(tid) or {
                "title": "未命名会话", "preview": "", "message_count": 0, "updated_at": 0.0,
            }
            meta = meta_map.get(tid, {})
            custom_title = meta.get("title", "")
            results.append({
                "thread_id": tid,
                "title": custom_title or idx["title"] or "未命名会话",
                "preview": idx["preview"],
                "message_count": int(idx["message_count"]),
                "pinned": bool(meta.get("pinned", False)),
                "updated_at": float(meta.get("updated_at") or idx.get("updated_at") or 0.0),
            })
        results.sort(key=lambda item: (not item["pinned"], -item["updated_at"]))
        return results[:limit]

    @staticmethod
    def _run_scope(workspace: str | None) -> tuple[str, tuple]:
        """None 保留独立服务的全库视图，空串查旧版未归档记录，路径查对应目录。"""
        if workspace is None:
            return "1", ()
        if workspace == "":
            return "thread_id NOT IN (SELECT thread_id FROM thread_workspaces)", ()
        return "thread_id IN (SELECT thread_id FROM thread_workspaces WHERE workspace = ?)", (workspace,)

    _RUN_SELECT_COLUMNS = (
        "run_id, thread_id, task_name, trigger_source, instruction, "
        "status, output, error, started_at, finished_at, "
        "duration_ms, message_count, resume_source_run_id, dev_task_id, "
        "model_calls, model_errors, model_duration_ms, input_tokens, "
        "output_tokens, total_tokens, tool_calls, tool_errors, tool_duration_ms, "
        "model_provider, model_name"
    )

    def list_runs(
        self, *, limit: int = 50, offset: int = 0, workspace: str | None = None,
        started_after: float | None = None, started_before: float | None = None,
    ) -> list[dict]:
        """按开始时间倒序分页读取运行历史。

        参数：
            limit：最多读取多少条；HTTP 层限制在 1 到 100。
            offset：跳过日期和工作区筛选后的最新记录数。
            started_after：可选的 UTC Unix 起点，包含边界。
            started_before：可选的 UTC Unix 终点，不包含边界。

        返回：
            JSON 可序列化的运行记录列表，时间字段使用 UTC ISO 格式。
        """
        self.initialize()
        scope, params = self._run_scope(workspace)
        conditions = [scope]
        values: list[Any] = list(params)
        if started_after is not None:
            conditions.append("started_at >= ?")
            values.append(started_after)
        if started_before is not None:
            conditions.append("started_at < ?")
            values.append(started_before)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT {self._RUN_SELECT_COLUMNS}
                FROM agent_runs
                WHERE {' AND '.join(conditions)}
                ORDER BY started_at DESC, rowid DESC
                LIMIT ? OFFSET ?
                """,
                (*values, limit, offset),
            ).fetchall()
        return [self._serialize_run(row) for row in rows]

    def summarize_runs(
        self, *, workspace: str | None = None, thread_id: str | None = None,
        started_after: float | None = None, started_before: float | None = None,
    ) -> dict[str, int | None]:
        """对同一批已结束记录按工作区、会话及开始时间复算指标。"""
        self.initialize()
        scope, params = self._run_scope(workspace)
        conditions = [scope, "status != 'running'"]
        values: list = list(params)
        if thread_id is not None:
            conditions.append("thread_id = ?")
            values.append(thread_id)
        if started_after is not None:
            conditions.append("started_at >= ?")
            values.append(started_after)
        if started_before is not None:
            conditions.append("started_at < ?")
            values.append(started_before)
        fields = (
            "duration_ms", "model_calls", "model_errors", "model_duration_ms",
            "input_tokens", "output_tokens", "total_tokens", "tool_calls",
            "tool_errors", "tool_duration_ms",
        )
        sums = ", ".join(f"SUM({field}) AS {field}, COUNT({field}) AS {field}_known"
                          for field in fields)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS runs, "
                "SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END) AS succeeded, "
                "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed, "
                f"{sums} FROM agent_runs WHERE {' AND '.join(conditions)}",
                values,
            ).fetchone()
            cost_rows = connection.execute(
                "SELECT model_provider, model_name, input_tokens, output_tokens "
                f"FROM agent_runs WHERE {' AND '.join(conditions)}",
                values,
            ).fetchall()
        count = row["runs"]
        result: dict[str, int | float | None] = {
            "runs": count, "succeeded": row["succeeded"] or 0,
            "failed": row["failed"] or 0, "estimated_cost": None,
        }
        for field in fields:
            # 老记录或供应商缺用量时整组显示未知，不把部分已知值当作总数。
            result[field] = row[field] if count and row[f"{field}_known"] == count else None
        if count and result["input_tokens"] is not None and result["output_tokens"] is not None:
            costs = [
                estimate_run_cost(
                    provider=item["model_provider"],
                    model=item["model_name"],
                    input_tokens=item["input_tokens"],
                    output_tokens=item["output_tokens"],
                )
                for item in cost_rows
            ]
            if all(cost is not None for cost in costs):
                result["estimated_cost"] = round(sum(costs), 6)  # type: ignore[arg-type]
        return result

    def get_run(self, run_id: str, *, workspace: str | None = None) -> dict | None:
        """按精确 run_id 查询终态；沿用历史列表的工作区隔离与脱敏序列化。"""
        self.initialize()
        scope, params = self._run_scope(workspace)
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT {self._RUN_SELECT_COLUMNS} FROM agent_runs WHERE run_id = ? AND {scope}",
                (run_id, *params),
            ).fetchone()
        return self._serialize_run(row) if row is not None else None

    def get_run_context_debug(self, run_id: str, *, workspace: str | None = None) -> dict | None:
        """读取单次运行的上下文调试快照。"""
        self.initialize()
        scope, params = self._run_scope(workspace)
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT context_debug_json FROM agent_runs WHERE run_id = ? AND {scope}",
                (run_id, *params),
            ).fetchone()
        if row is None or not row["context_debug_json"]:
            return None
        try:
            parsed = json.loads(row["context_debug_json"])
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None

    def list_verified_reports(self, *, workspace: str, limit: int = 50, offset: int = 0) -> list[dict]:
        """只列当前工作目录内已通过系统核验的报告来源。"""
        self.initialize()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT r.run_id, r.task_name, r.verified_report_path "
                "FROM agent_runs r JOIN thread_workspaces tw ON tw.thread_id = r.thread_id "
                "WHERE tw.workspace = ? AND r.status = 'succeeded' "
                "AND r.verified_report_path IS NOT NULL "
                "ORDER BY r.finished_at DESC, r.rowid DESC LIMIT ? OFFSET ?",
                (workspace, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]

    def has_repair_session(self, run_id: str) -> bool:
        """修复轮次依赖进程内上下文，重启后不得按普通任务续跑。"""
        self.initialize()
        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM repair_sessions WHERE repair_run_id = ? LIMIT 1", (run_id,),
            ).fetchone() is not None

    def has_pending_repair_group(self, run_id: str) -> bool:
        """检查该运行是否仍有未恢复/未核验的整组写入记录。"""
        self.initialize()
        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM repair_change_groups WHERE repair_run_id = ? "
                "AND status IN ('prepared', 'partial', 'applied', 'pending_check') LIMIT 1",
                (run_id,),
            ).fetchone() is not None

    def is_latest_thread_run(self, run_id: str, thread_id: str) -> bool:
        """判断指定运行是否仍为该会话的最新记录。"""
        self.initialize()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT rowid FROM agent_runs WHERE run_id = ? AND thread_id = ?",
                (run_id, thread_id),
            ).fetchone()
            if row is None:
                return False
            newer = connection.execute(
                "SELECT 1 FROM agent_runs WHERE thread_id = ? AND rowid > ? LIMIT 1",
                (thread_id, row["rowid"]),
            ).fetchone()
            return newer is None

    def get_run_baseline_warnings(self, run_id: str, *, workspace: str | None = None) -> list[dict]:
        """核对来源运行期间修改的文件在磁盘上是否自结束以来发生外部变化。"""
        approvals = self.get_run_approvals(run_id, workspace=workspace)
        if not approvals:
            return []
        from pathlib import Path
        from agent.tools.edits import _load_backup
        from agent.workspace import workspace_scope

        backup_ids: list[str] = []
        for item in approvals:
            if item.get("execution_status") == "succeeded":
                for bid in item.get("backup_ids") or []:
                    if bid not in backup_ids:
                        backup_ids.append(bid)
        if not backup_ids:
            return []

        copy_root_dir: Path | None = None
        allowed_copy_roots: list[str] = []
        task = self.get_dev_task_for_run(run_id, workspace=workspace)
        if task is not None:
            latest_auth = self.get_latest_plan_authorization(task["task_id"], workspace=workspace)
            raw_copy_root = (latest_auth or {}).get("copy_root") or ""
            if raw_copy_root:
                allowed_copy_roots.append(raw_copy_root)
                if Path(raw_copy_root).is_dir():
                    copy_root_dir = Path(raw_copy_root)
            # 仅收集绑定到当前 task_id 且属于同一原工作目录的授权副本，避免跨任务/跨项目误放行备份。
            with self._connect() as connection:
                if workspace:
                    copy_rows = connection.execute(
                        """
                        SELECT copy_root FROM plan_authorizations
                        WHERE task_id = ? AND workspace = ? AND copy_root != ''
                        ORDER BY approved_at DESC
                        """,
                        (task["task_id"], workspace),
                    ).fetchall()
                else:
                    copy_rows = connection.execute(
                        """
                        SELECT copy_root FROM plan_authorizations
                        WHERE task_id = ? AND copy_root != ''
                        ORDER BY approved_at DESC
                        """,
                        (task["task_id"],),
                    ).fetchall()
            for r in copy_rows:
                val = str(r["copy_root"] or "")
                if val and val not in allowed_copy_roots:
                    allowed_copy_roots.append(val)
                if copy_root_dir is None and val and Path(val).is_dir():
                    copy_root_dir = Path(val)

        warnings: list[dict] = []
        ctx_mgr = workspace_scope(Path(workspace)) if workspace else None
        if ctx_mgr is not None:
            ctx_mgr.__enter__()
        try:
            for bid in backup_ids:
                record, err = _load_backup(bid, allowed_workspaces=allowed_copy_roots)
                if record is None:
                    warnings.append({"backup_id": bid, "path": "", "reason": err or "无法读取备份基线"})
                    continue
                raw_path = str(record.get("path") or "")
                target_path = Path(raw_path)
                expected_after = record.get("after")
                resolved_path: Path | None = None
                if target_path.is_absolute():
                    if target_path.exists():
                        resolved_path = target_path
                else:
                    candidates: list[Path] = []
                    if copy_root_dir is not None:
                        candidates.append(copy_root_dir / target_path)
                    if workspace:
                        candidates.append(Path(workspace) / target_path)
                    candidates.append(target_path)
                    resolved_path = next((c for c in candidates if c.exists()), None)
                if resolved_path is None:
                    warnings.append({"backup_id": bid, "path": raw_path, "reason": "目标文件在暂停/中断后已被删除"})
                    continue
                try:
                    current = resolved_path.read_text(encoding="utf-8")
                except OSError:
                    warnings.append({"backup_id": bid, "path": raw_path, "reason": "无法读取目标文件以校验基线"})
                    continue
                if expected_after is not None and current != expected_after:
                    warnings.append({"backup_id": bid, "path": raw_path, "reason": "文件自暂停/中断后已在外部被修改"})
        finally:
            if ctx_mgr is not None:
                ctx_mgr.__exit__(None, None, None)
        return warnings

    @staticmethod
    def _delete_run_children(connection: sqlite3.Connection, run_ids: list[str]) -> None:
        """按批清理运行记录关联的 6 张子表，避免触发 SQLite 变量数上限。"""
        for index in range(0, len(run_ids), 400):
            batch = run_ids[index : index + 400]
            placeholders = ",".join("?" for _ in batch)
            connection.execute(
                f"DELETE FROM repair_change_files WHERE group_id IN "
                f"(SELECT group_id FROM repair_change_groups WHERE repair_run_id IN ({placeholders}))",
                batch,
            )
            connection.execute(
                f"DELETE FROM repair_change_groups WHERE repair_run_id IN ({placeholders})", batch,
            )
            connection.execute(
                f"DELETE FROM command_executions WHERE run_id IN ({placeholders}) OR repair_source_run_id IN ({placeholders})",
                (*batch, *batch),
            )
            connection.execute(
                f"DELETE FROM approval_decisions WHERE run_id IN ({placeholders})", batch,
            )
            connection.execute(
                f"DELETE FROM run_call_records WHERE run_id IN ({placeholders})", batch,
            )
            connection.execute(
                f"DELETE FROM run_events WHERE run_id IN ({placeholders})", batch,
            )
            connection.execute(
                f"DELETE FROM task_items WHERE run_id IN ({placeholders})", batch,
            )
            connection.execute(
                f"DELETE FROM plan_versions WHERE run_id IN ({placeholders})", batch,
            )
            connection.execute(
                f"DELETE FROM plan_authorizations WHERE run_id IN ({placeholders})", batch,
            )
            connection.execute(
                f"DELETE FROM dev_tasks WHERE latest_run_id IN ({placeholders}) "
                f"AND task_id NOT IN (SELECT DISTINCT task_id FROM plan_versions)",
                batch,
            )
            connection.execute(
                f"DELETE FROM artifacts WHERE run_id IN ({placeholders})", batch,
            )
            connection.execute(
                f"DELETE FROM repair_sessions WHERE repair_run_id IN ({placeholders}) OR source_run_id IN ({placeholders})",
                (*batch, *batch),
            )

    def delete_run(self, run_id: str, *, workspace: str | None = None) -> bool:
        """删除一条运行记录，不修改它所属会话的 Checkpointer。"""
        self.initialize()
        scope, params = self._run_scope(workspace)
        with self._connect() as connection:
            exists = connection.execute(
                f"SELECT 1 FROM agent_runs WHERE run_id = ? AND status != 'running' AND {scope}",
                (run_id, *params),
            ).fetchone()
            if exists is None:
                return False
            active_repair = connection.execute(
                "SELECT 1 FROM repair_sessions rs JOIN agent_runs r ON r.run_id = rs.repair_run_id "
                "WHERE rs.source_run_id = ? AND r.status = 'running' LIMIT 1", (run_id,),
            ).fetchone()
            if active_repair is not None:
                return False
            self._delete_run_children(connection, [run_id])
            cursor = connection.execute(
                f"DELETE FROM agent_runs WHERE run_id = ? AND status != 'running' AND {scope}",
                (run_id, *params),
            )
            return cursor.rowcount > 0

    def is_run_running(self, run_id: str, *, workspace: str | None = None) -> bool:
        """判断运行记录是否仍处于执行态。"""
        self.initialize()
        scope, params = self._run_scope(workspace)
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT 1 FROM agent_runs WHERE run_id = ? AND status = 'running' AND {scope}",
                (run_id, *params),
            ).fetchone()
        return row is not None

    def has_running_run_for_thread(self, thread_id: str) -> bool:
        """判断会话是否有 WebSocket、CLI、API 或定时任务仍在执行。"""
        self.initialize()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM agent_runs WHERE thread_id = ? AND status = 'running' LIMIT 1",
                (thread_id,),
            ).fetchone()
        return row is not None

    def has_running_runs(self, *, workspace: str | None = None) -> bool:
        """判断是否存在运行中的持久化任务。"""
        self.initialize()
        scope, params = self._run_scope(workspace)
        with self._connect() as connection:
            row = connection.execute(
                f"SELECT 1 FROM agent_runs WHERE status = 'running' AND {scope} LIMIT 1", params,
            ).fetchone()
        return row is not None

    def delete_runs_for_thread(self, thread_id: str) -> int:
        """删除会话关联的全部运行记录；Checkpointer 由服务层单独清理。"""
        self.initialize()
        with self._connect() as connection:
            run_ids = [row["run_id"] for row in connection.execute(
                "SELECT run_id FROM agent_runs WHERE thread_id = ?", (thread_id,),
            )]
            if run_ids:
                self._delete_run_children(connection, run_ids)
            connection.execute(
                "DELETE FROM plan_versions WHERE task_id IN (SELECT task_id FROM dev_tasks WHERE thread_id = ?)",
                (thread_id,),
            )
            connection.execute(
                "DELETE FROM plan_authorizations WHERE thread_id = ?",
                (thread_id,),
            )
            connection.execute(
                "DELETE FROM acceptance_checks WHERE task_id IN (SELECT task_id FROM dev_tasks WHERE thread_id = ?)",
                (thread_id,),
            )
            connection.execute(
                "DELETE FROM task_issues WHERE task_id IN (SELECT task_id FROM dev_tasks WHERE thread_id = ?)",
                (thread_id,),
            )
            connection.execute("DELETE FROM dev_tasks WHERE thread_id = ?", (thread_id,))
            connection.execute("DELETE FROM thread_workspaces WHERE thread_id = ?", (thread_id,))
            connection.execute("DELETE FROM thread_index WHERE thread_id = ?", (thread_id,))
            connection.execute("DELETE FROM thread_meta WHERE thread_id = ?", (thread_id,))
            try:
                connection.execute("DELETE FROM thread_search_fts WHERE thread_id = ?", (thread_id,))
            except sqlite3.OperationalError:
                pass
            cursor = connection.execute(
                "DELETE FROM agent_runs WHERE thread_id = ?", (thread_id,)
            )
            return cursor.rowcount

    def clear_runs(self, *, workspace: str | None = None) -> int:
        """清空运行记录，保留任务定义与会话 Checkpointer，并跳过活跃修复来源记录。"""
        self.initialize()
        scope, params = self._run_scope(workspace)
        active_repair_guard = (
            "run_id NOT IN (SELECT rs.source_run_id FROM repair_sessions rs "
            "JOIN agent_runs rr ON rr.run_id = rs.repair_run_id WHERE rr.status = 'running')"
        )
        with self._connect() as connection:
            run_ids = [row["run_id"] for row in connection.execute(
                f"SELECT run_id FROM agent_runs WHERE status != 'running' AND {active_repair_guard} AND {scope}",
                params,
            )]
            if run_ids:
                self._delete_run_children(connection, run_ids)
                for index in range(0, len(run_ids), 400):
                    batch = run_ids[index : index + 400]
                    placeholders = ",".join("?" for _ in batch)
                    connection.execute(f"DELETE FROM agent_runs WHERE run_id IN ({placeholders})", batch)
            return len(run_ids)

    def cleanup_runs_older_than(self, days: int) -> int:
        """Phase 10：清理 N 天前的已结束运行记录（跳过活跃修复来源），返回删除条数。"""
        self.initialize()
        cutoff = time.time() - max(1, int(days)) * 86400
        active_repair_guard = (
            "run_id NOT IN (SELECT rs.source_run_id FROM repair_sessions rs "
            "JOIN agent_runs rr ON rr.run_id = rs.repair_run_id WHERE rr.status = 'running')"
        )
        with self._connect() as connection:
            run_ids = [row["run_id"] for row in connection.execute(
                f"SELECT run_id FROM agent_runs WHERE status != 'running' AND started_at < ? AND {active_repair_guard}",
                (cutoff,),
            )]
            if run_ids:
                self._delete_run_children(connection, run_ids)
                for index in range(0, len(run_ids), 400):
                    batch = run_ids[index : index + 400]
                    placeholders = ",".join("?" for _ in batch)
                    connection.execute(f"DELETE FROM agent_runs WHERE run_id IN ({placeholders})", batch)
            return len(run_ids)

    @staticmethod
    def _serialize_run(row: sqlite3.Row) -> dict:
        """把 SQLite 行转成 API 可直接返回的字典。"""
        result = dict(row)
        result["estimated_cost"] = estimate_run_cost(
            provider=result.get("model_provider"),
            model=result.get("model_name"),
            input_tokens=result.get("input_tokens"),
            output_tokens=result.get("output_tokens"),
        )

        # 避免 API 字段名暴露数据库内部命名。
        result["trigger"] = result.pop("trigger_source")
        for key in ("started_at", "finished_at"):
            timestamp = result[key]

            # 未结束的 run 没有 finished_at；其他时间戳统一返回带时区字符串。
            result[key] = (
                datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
                if timestamp is not None
                else None
            )
        return result

    def search_logs(
        self,
        *,
        workspace: str | None = None,
        run_id: str | None = None,
        thread_id: str | None = None,
        source: str | None = None,
        status: str | None = None,
        query: str | None = None,
        started_after: float | None = None,
        started_before: float | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """跨运行、调用、审批、命令与事件表按工作区隔离检索脱敏日志。"""
        valid_sources = {"run", "call", "approval", "command", "event"}
        if source is not None and source not in valid_sources:
            raise ValueError(f"不支持的日志来源：{source}")

        self.initialize()
        scope_sql, scope_params = self._run_scope(workspace)
        run_filters = [scope_sql]
        run_params: list[Any] = list(scope_params)
        if run_id:
            run_filters.append("run_id = ?")
            run_params.append(run_id)
        if thread_id:
            run_filters.append("thread_id = ?")
            run_params.append(thread_id)
        cte = f"WITH scoped_runs AS (SELECT run_id, thread_id FROM agent_runs WHERE {' AND '.join(run_filters)})"

        targets = [source] if source else ["run", "call", "approval", "command", "event"]
        items: list[dict[str, Any]] = []
        with self._connect() as connection:
            if "run" in targets:
                rows = connection.execute(
                    f"{cte} SELECT r.run_id, r.thread_id, r.status, r.started_at, r.task_name, r.instruction, r.error "
                    "FROM agent_runs r JOIN scoped_runs s ON r.run_id = s.run_id",
                    tuple(run_params),
                ).fetchall()
                for row in rows:
                    detail = f"[{row['task_name']}] {row['instruction']}"
                    if row["error"]:
                        detail += f" | error={row['error']}"
                    items.append({
                        "source": "run",
                        "timestamp": float(row["started_at"]),
                        "run_id": row["run_id"],
                        "thread_id": row["thread_id"],
                        "status": row["status"],
                        "summary": redact_sensitive_text(detail)[:500],
                    })

            if "call" in targets:
                rows = connection.execute(
                    f"{cte} SELECT c.run_id, s.thread_id, c.kind, c.name, c.status, c.duration_ms, c.error_type, c.finished_at "
                    "FROM run_call_records c JOIN scoped_runs s ON c.run_id = s.run_id",
                    tuple(run_params),
                ).fetchall()
                for row in rows:
                    detail = f"{row['kind']}:{row['name']} ({row['duration_ms']}ms)"
                    if row["error_type"]:
                        detail += f" error={row['error_type']}"
                    items.append({
                        "source": "call",
                        "timestamp": float(row["finished_at"]),
                        "run_id": row["run_id"],
                        "thread_id": row["thread_id"],
                        "status": row["status"],
                        "summary": redact_sensitive_text(detail)[:500],
                    })

            if "approval" in targets:
                rows = connection.execute(
                    f"{cte} SELECT a.run_id, s.thread_id, a.tool_name, a.risk_level, a.outcome, a.execution_status, a.decided_at "
                    "FROM approval_decisions a JOIN scoped_runs s ON a.run_id = s.run_id",
                    tuple(run_params),
                ).fetchall()
                for row in rows:
                    detail = f"{row['tool_name']} [{row['risk_level']}] -> {row['outcome']}"
                    if row["execution_status"]:
                        detail += f" (exec={row['execution_status']})"
                    items.append({
                        "source": "approval",
                        "timestamp": float(row["decided_at"]),
                        "run_id": row["run_id"],
                        "thread_id": row["thread_id"],
                        "status": row["outcome"],
                        "summary": redact_sensitive_text(detail)[:500],
                    })

            if "command" in targets:
                rows = connection.execute(
                    f"{cte} SELECT m.run_id, s.thread_id, m.category, m.argv, m.status, m.exit_code, m.output_summary, m.started_at "
                    "FROM command_executions m JOIN scoped_runs s ON m.run_id = s.run_id",
                    tuple(run_params),
                ).fetchall()
                for row in rows:
                    detail = f"[{row['category']}] {row['argv']} (code={row['exit_code']})"
                    if row["output_summary"]:
                        detail += f" | {row['output_summary'][:160]}"
                    items.append({
                        "source": "command",
                        "timestamp": float(row["started_at"]),
                        "run_id": row["run_id"],
                        "thread_id": row["thread_id"],
                        "status": row["status"],
                        "summary": redact_sensitive_text(detail)[:500],
                    })

            if "event" in targets:
                rows = connection.execute(
                    f"{cte} SELECT e.run_id, s.thread_id, e.sequence, e.event_type, e.payload_json, e.created_at "
                    "FROM run_events e JOIN scoped_runs s ON e.run_id = s.run_id",
                    tuple(run_params),
                ).fetchall()
                for row in rows:
                    detail = f"#{row['sequence']} {row['event_type']}: {row['payload_json'][:220]}"
                    items.append({
                        "source": "event",
                        "timestamp": float(row["created_at"]),
                        "run_id": row["run_id"],
                        "thread_id": row["thread_id"],
                        "status": row["event_type"],
                        "summary": redact_sensitive_text(detail)[:500],
                    })

        needle = (query or "").strip().lower()
        filtered: list[dict[str, Any]] = []
        for item in items:
            ts = item["timestamp"]
            if started_after is not None and ts < started_after:
                continue
            if started_before is not None and ts > started_before:
                continue
            if status and item["status"] != status:
                continue
            if needle:
                haystack = f"{item['source']} {item['run_id']} {item['thread_id']} {item['status']} {item['summary']}".lower()
                if needle not in haystack:
                    continue
            item["timestamp_iso"] = datetime.fromtimestamp(ts, timezone.utc).isoformat()
            filtered.append(item)

        filtered.sort(key=lambda x: x["timestamp"], reverse=True)
        total = len(filtered)
        page = filtered[offset:offset + limit]
        return {"total": total, "limit": limit, "offset": offset, "items": page}

    def replace_task_items(self, run_id: str, items: list[dict[str, Any]]) -> None:
        """同步保存指定运行的子任务列表（含 P2 验收项、候选文件、命令与跳过标记）。"""
        self.initialize()
        now = time.time()
        with self._connect() as connection:
            connection.execute("DELETE FROM task_items WHERE run_id = ?", (run_id,))
            rows = []
            for pos, item in enumerate(items):
                item_id = str(item.get("id") or f"item_{pos + 1}")
                depends_on = item.get("depends_on") or []
                acceptance_items = item.get("acceptance_items") or []
                candidate_files = item.get("candidate_files") or []
                required_commands = item.get("required_commands") or []
                acceptance_ids = item.get("acceptance_ids") or []
                rows.append((
                    run_id,
                    item_id,
                    pos,
                    str(item.get("content") or ""),
                    str(item.get("status") or "pending"),
                    json.dumps(depends_on, ensure_ascii=False),
                    item.get("expected_result"),
                    item.get("actual_result"),
                    item.get("reason"),
                    item.get("adjusted_by"),
                    json.dumps(acceptance_items, ensure_ascii=False),
                    json.dumps(candidate_files, ensure_ascii=False),
                    json.dumps(required_commands, ensure_ascii=False),
                    str(item.get("launch_target") or ""),
                    json.dumps(acceptance_ids, ensure_ascii=False),
                    now,
                ))
            if rows:
                connection.executemany(
                    """
                    INSERT INTO task_items(
                        run_id, item_id, position, content, status,
                        depends_on_json, expected_result, actual_result, reason,
                        adjusted_by, acceptance_items_json, candidate_files_json,
                        required_commands_json, launch_target, acceptance_ids_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )

    def list_task_items(self, run_id: str, *, workspace: str | None = None) -> list[dict[str, Any]]:
        """读取指定运行的子任务列表（受工作区作用域过滤；兼容旧库记录）。"""
        self.initialize()
        if self.get_run(run_id, workspace=workspace) is None:
            return []
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT run_id, item_id, position, content, status,
                       depends_on_json, expected_result, actual_result, reason,
                       adjusted_by, acceptance_items_json, candidate_files_json,
                       required_commands_json, launch_target, acceptance_ids_json, updated_at
                FROM task_items
                WHERE run_id = ?
                ORDER BY position ASC
                """,
                (run_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            def _load_list(raw: str | None) -> list[Any]:
                try:
                    parsed = json.loads(raw or "[]")
                    return parsed if isinstance(parsed, list) else []
                except ValueError:
                    return []

            item: dict[str, Any] = {
                "id": row["item_id"],
                "position": row["position"],
                "content": row["content"],
                "status": row["status"],
                "depends_on": _load_list(row["depends_on_json"]),
                "expected_result": row["expected_result"],
                "actual_result": row["actual_result"],
                "reason": row["reason"],
                "acceptance_items": _load_list(row["acceptance_items_json"]),
                "candidate_files": _load_list(row["candidate_files_json"]),
                "required_commands": _load_list(row["required_commands_json"]),
                "launch_target": row["launch_target"] or "",
                "acceptance_ids": _load_list(row["acceptance_ids_json"]),
                "updated_at": row["updated_at"],
            }
            if row["adjusted_by"]:
                item["adjusted_by"] = row["adjusted_by"]
            result.append(item)
        return result

    @staticmethod
    def _serialize_dev_task(row: sqlite3.Row) -> dict[str, Any]:
        """反序列化持久化开发任务记录。"""
        def _load_json(raw: str | None, fallback: Any) -> Any:
            if not raw:
                return fallback
            try:
                return json.loads(raw)
            except ValueError:
                return fallback

        def _opt_col(col: str, default: Any = None) -> Any:
            return row[col] if col in row.keys() else default

        return {
            "task_id": row["task_id"],
            "thread_id": row["thread_id"],
            "workspace": row["workspace"],
            "title": row["title"],
            "status": row["status"],
            "latest_run_id": row["latest_run_id"],
            "plan_version": row["plan_version"],
            "scope_version": row["scope_version"],
            "authorized_scope_version": row["authorized_scope_version"],
            "authorized_scope": _load_json(row["authorized_scope_json"], None),
            "delivery_blocked": bool(row["delivery_blocked"]),
            "delivery_block_reason": row["delivery_block_reason"] or "",
            "skipped_required_steps": _load_json(row["skipped_required_json"], []),
            "used_model_calls": int(_opt_col("used_model_calls", 0) or 0),
            "used_tool_calls": int(_opt_col("used_tool_calls", 0) or 0),
            "used_tokens": _opt_col("used_tokens", None),
            "used_duration_ms": int(_opt_col("used_duration_ms", 0) or 0),
            "used_cost_usd": _opt_col("used_cost_usd", None),
            "cost_known": bool(_opt_col("cost_known", 0)),
            "budget_limits": _load_json(_opt_col("budget_limits_json", "{}"), {}),
            "budget_exhausted": bool(_opt_col("budget_exhausted", 0)),
            "budget_exhausted_reason": _opt_col("budget_exhausted_reason", "") or "",
            "milestones": _load_json(_opt_col("milestones_json", "[]"), []),
            "notes": _load_json(_opt_col("notes_json", "{}"), {}),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _serialize_plan_version(row: sqlite3.Row) -> dict[str, Any]:
        """反序列化单条计划版本快照。"""
        def _load_json(raw: str | None, fallback: Any) -> Any:
            if not raw:
                return fallback
            try:
                return json.loads(raw)
            except ValueError:
                return fallback

        return {
            "task_id": row["task_id"],
            "run_id": row["run_id"],
            "plan_version": row["plan_version"],
            "scope_version": row["scope_version"],
            "actor": row["actor"],
            "action": row["action"],
            "summary": row["summary"] or "",
            "todos": _load_json(row["todos_json"], []),
            "permission_preview": _load_json(row["permission_preview_json"], {}),
            "skipped_required_steps": _load_json(row["skipped_required_json"], []),
            "delivery_blocked": bool(row["delivery_blocked"]),
            "delivery_block_reason": row["delivery_block_reason"] or "",
            "created_at": row["created_at"],
        }

    def record_plan_version(
        self,
        *,
        run_id: str,
        thread_id: str,
        workspace: str = "",
        title: str = "开发任务",
        plan_version: int,
        scope_version: int,
        actor: str,
        action: str,
        summary: str = "",
        todos: list[dict[str, Any]],
        permission_preview: dict[str, Any] | None = None,
        skipped_required_steps: list[dict[str, Any]] | None = None,
        delivery_blocked: bool = False,
        delivery_block_reason: str = "",
        authorized_scope_version: int = 0,
        authorized_scope: dict[str, Any] | None = None,
        task_id: str | None = None,
        status: str | None = None,
    ) -> str:
        """持久化任务与单次计划版本快照；严格分开保存 plan_version 与 scope_version。"""
        self.initialize()
        now = time.time()
        ws = workspace or ""
        with self._connect() as connection:
            resolved_task_id = task_id
            if not resolved_task_id and run_id:
                run_row = connection.execute(
                    "SELECT dev_task_id, thread_id FROM agent_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if run_row is not None:
                    if run_row["dev_task_id"]:
                        resolved_task_id = run_row["dev_task_id"]
                    if not thread_id:
                        thread_id = run_row["thread_id"]
            if not resolved_task_id and thread_id:
                existing = connection.execute(
                    "SELECT task_id FROM dev_tasks WHERE thread_id = ? AND workspace = ? "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (thread_id, ws),
                ).fetchone()
                if existing is not None:
                    resolved_task_id = existing["task_id"]
            if not resolved_task_id:
                resolved_task_id = f"task-{uuid.uuid4().hex[:8]}"

            task_status = status or ("blocked" if delivery_blocked else "planning")
            auth_scope_json = (
                json.dumps(authorized_scope, ensure_ascii=False, sort_keys=True)
                if authorized_scope is not None
                else None
            )
            skipped_json = json.dumps(skipped_required_steps or [], ensure_ascii=False)
            connection.execute(
                """
                INSERT INTO dev_tasks(
                    task_id, thread_id, workspace, title, status, latest_run_id,
                    plan_version, scope_version, authorized_scope_version, authorized_scope_json,
                    delivery_blocked, delivery_block_reason, skipped_required_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE dev_tasks.title END,
                    status = excluded.status,
                    latest_run_id = excluded.latest_run_id,
                    plan_version = excluded.plan_version,
                    scope_version = excluded.scope_version,
                    authorized_scope_version = CASE
                        WHEN excluded.authorized_scope_version > 0 THEN excluded.authorized_scope_version
                        ELSE dev_tasks.authorized_scope_version
                    END,
                    authorized_scope_json = COALESCE(excluded.authorized_scope_json, dev_tasks.authorized_scope_json),
                    delivery_blocked = excluded.delivery_blocked,
                    delivery_block_reason = excluded.delivery_block_reason,
                    skipped_required_json = excluded.skipped_required_json,
                    updated_at = excluded.updated_at
                """,
                (
                    resolved_task_id,
                    thread_id,
                    ws,
                    redact_sensitive_text(title or "开发任务"),
                    task_status,
                    run_id,
                    plan_version,
                    scope_version,
                    authorized_scope_version,
                    auth_scope_json,
                    int(bool(delivery_blocked)),
                    delivery_block_reason or "",
                    skipped_json,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO plan_versions(
                    task_id, run_id, plan_version, scope_version, actor, action, summary,
                    todos_json, permission_preview_json, skipped_required_json,
                    delivery_blocked, delivery_block_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, plan_version) DO UPDATE SET
                    run_id = excluded.run_id,
                    scope_version = excluded.scope_version,
                    actor = excluded.actor,
                    action = excluded.action,
                    summary = excluded.summary,
                    todos_json = excluded.todos_json,
                    permission_preview_json = excluded.permission_preview_json,
                    skipped_required_json = excluded.skipped_required_json,
                    delivery_blocked = excluded.delivery_blocked,
                    delivery_block_reason = excluded.delivery_block_reason,
                    created_at = excluded.created_at
                """,
                (
                    resolved_task_id,
                    run_id,
                    plan_version,
                    scope_version,
                    actor,
                    action,
                    redact_sensitive_text(summary or ""),
                    json.dumps(todos, ensure_ascii=False),
                    json.dumps(permission_preview or {}, ensure_ascii=False),
                    skipped_json,
                    int(bool(delivery_blocked)),
                    delivery_block_reason or "",
                    now,
                ),
            )
            if run_id:
                connection.execute(
                    "UPDATE agent_runs SET dev_task_id = ? WHERE run_id = ?",
                    (resolved_task_id, run_id),
                )
        return resolved_task_id

    def update_dev_task_status(
        self,
        task_id: str,
        *,
        status: str,
        delivery_blocked: bool | None = None,
        delivery_block_reason: str | None = None,
    ) -> None:
        """更新持久化开发任务的状态（交付阻塞时不允许覆盖为可交付终态）。"""
        if not task_id:
            return
        self.initialize()
        with self._connect() as connection:
            if delivery_blocked is None:
                connection.execute(
                    "UPDATE dev_tasks SET status = ?, updated_at = ? WHERE task_id = ?",
                    (status, time.time(), task_id),
                )
            else:
                connection.execute(
                    "UPDATE dev_tasks SET status = ?, delivery_blocked = ?, "
                    "delivery_block_reason = ?, updated_at = ? WHERE task_id = ?",
                    (
                        status,
                        int(bool(delivery_blocked)),
                        delivery_block_reason or "",
                        time.time(),
                        task_id,
                    ),
                )

    def get_dev_task_notes(self, task_id: str) -> dict[str, list[str]]:
        """Phase 12.1：读取开发任务的结构化笔记（设计决策、接口约定、踩坑记录）。"""
        task = self.get_dev_task(task_id)
        raw = (task or {}).get("notes") if isinstance((task or {}).get("notes"), dict) else {}
        return {
            key: [str(item) for item in (raw.get(key) or []) if isinstance(item, str) and item.strip()]
            for key in ("decisions", "contracts", "pitfalls")
        }

    def update_dev_task_notes(
        self,
        task_id: str,
        *,
        decisions: list[str] | None = None,
        contracts: list[str] | None = None,
        pitfalls: list[str] | None = None,
        replace: bool = False,
    ) -> dict[str, list[str]]:
        """Phase 12.1：追加或替换开发任务的结构化笔记，写入前执行脱敏与条数/长度上限裁剪。"""
        if not task_id:
            raise ValueError("task_id 不能为空。")
        current = {"decisions": [], "contracts": [], "pitfalls": []} if replace else self.get_dev_task_notes(task_id)
        updates = {"decisions": decisions, "contracts": contracts, "pitfalls": pitfalls}
        for key, items in updates.items():
            if items is None:
                continue
            merged = list(current[key])
            for raw in items:
                if not isinstance(raw, str):
                    continue
                cleaned = redact_sensitive_text(raw.strip())[:400]
                if cleaned and cleaned not in merged:
                    merged.append(cleaned)
            current[key] = merged[-20:]
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                "UPDATE dev_tasks SET notes_json = ?, updated_at = ? WHERE task_id = ?",
                (json.dumps(current, ensure_ascii=False), time.time(), task_id),
            )
        return current

    def list_dev_task_milestones(self, task_id: str) -> list[dict[str, Any]]:
        """Phase 12.1：读取开发任务的里程碑列表。"""
        task = self.get_dev_task(task_id)
        raw = (task or {}).get("milestones")
        return list(raw) if isinstance(raw, list) else []

    def upsert_dev_task_milestones(
        self,
        task_id: str,
        milestones: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Phase 12.1：按 id 合并或新增里程碑，保留独立状态与授权/验证边界。"""
        if not task_id:
            raise ValueError("task_id 不能为空。")
        valid_statuses = {"pending", "authorized", "in_progress", "verified", "delivered", "blocked"}
        now = time.time()
        existing = {
            str(item.get("id")): dict(item)
            for item in self.list_dev_task_milestones(task_id)
            if isinstance(item, dict) and item.get("id")
        }
        order = list(existing.keys())
        for item in milestones:
            if not isinstance(item, dict):
                raise ValueError("里程碑项必须是对象。")
            mid = str(item.get("id") or "").strip()
            title = redact_sensitive_text(str(item.get("title") or "").strip())[:160]
            if not mid or not title:
                raise ValueError("每个里程碑必须包含非空 id 与 title。")
            status = str(item.get("status") or "pending").strip().lower()
            if status not in valid_statuses:
                raise ValueError(f"不支持的里程碑状态：{status}")
            summary = redact_sensitive_text(str(item.get("summary") or "").strip())[:400]
            scope_paths = [
                str(p).strip() for p in (item.get("scope_paths") or [])
                if isinstance(p, str) and p.strip()
            ][:50]
            entry = {
                "id": mid,
                "title": title,
                "status": status,
                "summary": summary,
                "scope_paths": scope_paths,
                "updated_at": now,
            }
            if mid not in existing:
                order.append(mid)
            existing[mid] = entry
        result = [existing[mid] for mid in order[:30]]
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                "UPDATE dev_tasks SET milestones_json = ?, updated_at = ? WHERE task_id = ?",
                (json.dumps(result, ensure_ascii=False), now, task_id),
            )
        return result

    def get_dev_task(self, task_id: str, *, workspace: str | None = None) -> dict[str, Any] | None:
        """按 task_id 读取持久化开发任务（支持工作区隔离）。"""
        self.initialize()
        with self._connect() as connection:
            if workspace is not None:
                row = connection.execute(
                    "SELECT * FROM dev_tasks WHERE task_id = ? AND workspace = ?",
                    (task_id, workspace),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM dev_tasks WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
        return self._serialize_dev_task(row) if row is not None else None

    def get_dev_task_for_run(self, run_id: str, *, workspace: str | None = None) -> dict[str, Any] | None:
        """按 run_id 读取关联的持久化开发任务（旧运行无关联时返回 None）。"""
        self.initialize()
        run = self.get_run(run_id, workspace=workspace)
        if run is None:
            return None
        task_id = run.get("dev_task_id")
        if task_id:
            return self.get_dev_task(task_id, workspace=workspace)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT task_id FROM plan_versions WHERE run_id = ? ORDER BY plan_version DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return self.get_dev_task(row["task_id"], workspace=workspace)

    def get_latest_plan_version(
        self,
        *,
        task_id: str | None = None,
        run_id: str | None = None,
        thread_id: str | None = None,
        workspace: str | None = None,
    ) -> dict[str, Any] | None:
        """读取最新持久化的计划版本快照；未命中返回 None（旧会话可平滑降级）。"""
        self.initialize()
        resolved_task_id = task_id
        if not resolved_task_id and run_id:
            task = self.get_dev_task_for_run(run_id, workspace=workspace)
            if task is not None:
                resolved_task_id = task["task_id"]
        if not resolved_task_id and thread_id:
            with self._connect() as connection:
                if workspace is not None:
                    row = connection.execute(
                        "SELECT task_id FROM dev_tasks WHERE thread_id = ? AND workspace = ? "
                        "ORDER BY updated_at DESC LIMIT 1",
                        (thread_id, workspace),
                    ).fetchone()
                else:
                    row = connection.execute(
                        "SELECT task_id FROM dev_tasks WHERE thread_id = ? ORDER BY updated_at DESC LIMIT 1",
                        (thread_id,),
                    ).fetchone()
                if row is not None:
                    resolved_task_id = row["task_id"]
        if not resolved_task_id:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM plan_versions WHERE task_id = ? ORDER BY plan_version DESC LIMIT 1",
                (resolved_task_id,),
            ).fetchone()
        return self._serialize_plan_version(row) if row is not None else None

    def list_thread_plan_snapshots(
        self,
        *,
        thread_id: str,
        workspace: str | None = None,
    ) -> list[dict[str, Any]]:
        """按轮次（run_id）升序返回会话中每一轮的最新计划快照，供历史会话按轮次内联还原。"""
        self.initialize()
        ws_filter = " AND dt.workspace = ?" if workspace is not None else ""
        ws_filter_sub = " AND dt2.workspace = ?" if workspace is not None else ""
        params: tuple[Any, ...] = (
            (thread_id, workspace, thread_id, workspace)
            if workspace is not None
            else (thread_id, thread_id)
        )
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT pv.*, ar.instruction AS run_instruction
                FROM plan_versions pv
                JOIN dev_tasks dt ON dt.task_id = pv.task_id
                LEFT JOIN agent_runs ar ON ar.run_id = pv.run_id
                WHERE dt.thread_id = ?{ws_filter}
                  AND pv.rowid IN (
                      SELECT MAX(pv2.rowid)
                      FROM plan_versions pv2
                      JOIN dev_tasks dt2 ON dt2.task_id = pv2.task_id
                      WHERE dt2.thread_id = ?{ws_filter_sub}
                      GROUP BY COALESCE(NULLIF(pv2.run_id, ''), pv2.task_id)
                  )
                ORDER BY pv.created_at ASC, pv.plan_version ASC
                """,
                params,
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            serialized = self._serialize_plan_version(row)
            serialized["run_instruction"] = row["run_instruction"] or ""
            items.append(serialized)
        return items

    def list_plan_versions(
        self,
        *,
        task_id: str | None = None,
        run_id: str | None = None,
        workspace: str | None = None,
    ) -> list[dict[str, Any]]:
        """按 plan_version 升序返回任务或运行的全部持久化计划版本。"""
        self.initialize()
        resolved_task_id = task_id
        if not resolved_task_id and run_id:
            task = self.get_dev_task_for_run(run_id, workspace=workspace)
            if task is None:
                return []
            resolved_task_id = task["task_id"]
        elif resolved_task_id and workspace is not None:
            if self.get_dev_task(resolved_task_id, workspace=workspace) is None:
                return []
        if not resolved_task_id:
            return []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM plan_versions WHERE task_id = ? ORDER BY plan_version ASC",
                (resolved_task_id,),
            ).fetchall()
        return [self._serialize_plan_version(row) for row in rows]

    def record_plan_authorization(
        self,
        *,
        authorization_id: str,
        task_id: str,
        run_id: str,
        thread_id: str,
        workspace: str,
        scope_version: int,
        plan_version: int,
        write_paths: list[str],
        commands: list[dict[str, Any]],
        acceptance_targets: list[str],
        budget: dict[str, Any],
        copy_root: str = "",
        source_baseline: dict[str, Any] | None = None,
        approved_at: float | None = None,
    ) -> dict[str, Any]:
        """持久化一次开发计划授权（含隔离副本路径与原目录基线摘要），并同步更新 dev_tasks。"""
        self.initialize()
        now = approved_at if approved_at is not None else time.time()
        auth_scope = {
            "write_paths": list(write_paths),
            "required_commands": [
                {"argv": list(cmd["argv"]), "cwd": str(cmd["cwd"])}
                for cmd in commands
                if isinstance(cmd, dict) and isinstance(cmd.get("argv"), list)
            ],
            "acceptance_targets": list(acceptance_targets),
        }
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO plan_authorizations(
                    authorization_id, task_id, run_id, thread_id, workspace,
                    scope_version, plan_version, write_paths_json, commands_json,
                    acceptance_targets_json, budget_json, copy_root, source_baseline_json,
                    status, approved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    authorization_id,
                    task_id,
                    run_id,
                    thread_id,
                    workspace or "",
                    scope_version,
                    plan_version,
                    json.dumps(write_paths, ensure_ascii=False),
                    json.dumps(commands, ensure_ascii=False),
                    json.dumps(acceptance_targets, ensure_ascii=False),
                    json.dumps(budget, ensure_ascii=False),
                    copy_root or "",
                    json.dumps(source_baseline or {}, ensure_ascii=False),
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE dev_tasks
                SET status = 'authorized',
                    authorized_scope_version = ?,
                    authorized_scope_json = ?,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (
                    scope_version,
                    json.dumps(auth_scope, ensure_ascii=False, sort_keys=True),
                    now,
                    task_id,
                ),
            )
        return self.get_plan_authorization(authorization_id) or {}

    def get_plan_authorization(
        self,
        authorization_id: str,
        *,
        workspace: str | None = None,
    ) -> dict[str, Any] | None:
        """读取单条持久化计划授权记录。"""
        self.initialize()
        with self._connect() as connection:
            if workspace is not None:
                row = connection.execute(
                    "SELECT * FROM plan_authorizations WHERE authorization_id = ? AND workspace = ?",
                    (authorization_id, workspace),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM plan_authorizations WHERE authorization_id = ?",
                    (authorization_id,),
                ).fetchone()
        if row is None:
            return None

        def _load(raw: str | None, fallback: Any) -> Any:
            try:
                return json.loads(raw) if raw else fallback
            except ValueError:
                return fallback

        return {
            "authorization_id": row["authorization_id"],
            "task_id": row["task_id"],
            "run_id": row["run_id"],
            "thread_id": row["thread_id"],
            "workspace": row["workspace"],
            "scope_version": row["scope_version"],
            "plan_version": row["plan_version"],
            "write_paths": _load(row["write_paths_json"], []),
            "commands": _load(row["commands_json"], []),
            "acceptance_targets": _load(row["acceptance_targets_json"], []),
            "budget": _load(row["budget_json"], {}),
            "copy_root": row["copy_root"] or "",
            "source_baseline": _load(row["source_baseline_json"], {}),
            "status": row["status"],
            "approved_at": row["approved_at"],
            "revoked_at": row["revoked_at"],
            "revoke_reason": row["revoke_reason"] if "revoke_reason" in row.keys() else "",
        }

    def revoke_plan_authorization(
        self,
        authorization_id: str,
        *,
        status: str = "revoked",
        reason: str = "",
        revoked_at: float | None = None,
    ) -> bool:
        """P3.4：将指定计划授权标记为撤销/失效/取消并记录原因与时间戳。"""
        if not authorization_id:
            return False
        self.initialize()
        now = revoked_at if revoked_at is not None else time.time()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT task_id, status FROM plan_authorizations WHERE authorization_id = ?",
                (authorization_id,),
            ).fetchone()
            if row is None or row["status"] != "active":
                return False
            connection.execute(
                """
                UPDATE plan_authorizations
                SET status = ?, revoked_at = ?, revoke_reason = ?
                WHERE authorization_id = ? AND status = 'active'
                """,
                (status, now, reason or "", authorization_id),
            )
            # 本轮正常结束导致的授权自然过期（expired）不应把已成功的开发任务改写为 paused。
            if status in {"cancelled", "revoked"}:
                task_status = "cancelled" if status == "cancelled" else "paused"
                connection.execute(
                    """
                    UPDATE dev_tasks
                    SET status = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (task_status, now, row["task_id"]),
                )
            return True

    def record_dev_file_change(
        self, *, task_id: str, run_id: str, call_id: str, tool_name: str,
        path: str, kind: str, before_sha256: str | None, after_sha256: str | None,
        baseline_sha256: str | None, classification: str,
        step_ids: list[str], acceptance_ids: list[str], diff: str,
    ) -> None:
        """保存一次写后回读结果；同一路径多批编辑按 id 保留完整顺序。"""
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                """INSERT INTO dev_file_changes(
                    task_id, run_id, call_id, tool_name, path, kind,
                    before_sha256, after_sha256, baseline_sha256, classification,
                    step_ids_json, acceptance_ids_json, diff, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (task_id, run_id, call_id, tool_name, path, kind,
                 before_sha256, after_sha256, baseline_sha256, classification,
                 json.dumps(step_ids, ensure_ascii=False),
                 json.dumps(acceptance_ids, ensure_ascii=False), diff, time.time()),
            )

    def list_dev_file_changes(self, task_id: str) -> list[dict[str, Any]]:
        """返回任务账本，保留多批历史；调用方可按路径取最后一条。"""
        self.initialize()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM dev_file_changes WHERE task_id = ? ORDER BY id", (task_id,),
            ).fetchall()
        return [dict(row) | {
            "step_ids": json.loads(row["step_ids_json"]),
            "acceptance_ids": json.loads(row["acceptance_ids_json"]),
        } for row in rows]

    def record_acceptance_check(
        self,
        *,
        task_id: str,
        run_id: str,
        call_id: str = "",
        acceptance_id: str,
        step_id: str = "",
        required: bool = False,
        code_digest: str = "",
        cwd: str = ".",
        argv: list[str],
        exit_code: int | None,
        status: str,
        summary: str = "",
        checked_at: float | None = None,
    ) -> dict[str, Any]:
        """P5.1/P5.2：按验收项保存单次检查证据（含代码摘要、目录、命令、退出码、状态与时间）。"""
        self.initialize()
        now = checked_at if checked_at is not None else time.time()
        norm_cwd = (cwd or ".").strip() or "."
        argv_json = json.dumps(list(argv), ensure_ascii=False)
        effective_passed = 1 if status == "passed" else 0
        check_id = f"chk-{uuid.uuid4().hex[:10]}"
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO acceptance_checks(
                    check_id, task_id, run_id, call_id, acceptance_id, step_id,
                    required, code_digest, cwd, argv_json, exit_code, status,
                    effective_passed, summary, checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, acceptance_id, cwd, argv_json) DO UPDATE SET
                    run_id = excluded.run_id,
                    call_id = excluded.call_id,
                    step_id = excluded.step_id,
                    required = MAX(acceptance_checks.required, excluded.required),
                    code_digest = excluded.code_digest,
                    exit_code = excluded.exit_code,
                    status = excluded.status,
                    effective_passed = excluded.effective_passed,
                    summary = excluded.summary,
                    checked_at = excluded.checked_at
                """,
                (
                    check_id, task_id, run_id, call_id, acceptance_id, step_id,
                    int(bool(required)), code_digest, norm_cwd, argv_json, exit_code,
                    status, effective_passed, redact_sensitive_text(summary or ""), now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM acceptance_checks WHERE task_id = ? AND acceptance_id = ? AND cwd = ? AND argv_json = ?",
                (task_id, acceptance_id, norm_cwd, argv_json),
            ).fetchone()
        return self._serialize_acceptance_check(row) if row is not None else {}

    def mark_acceptance_checks_stale(
        self,
        task_id: str,
        *,
        acceptance_ids: list[str] | None = None,
        all_required: bool = False,
        reason: str = "源码或关键配置已修改，原验证结果已失效，须重新验证。",
    ) -> int:
        """P5.2：代码变更后将相关或全部必验项证据置为待复验（stale）。"""
        if not task_id:
            return 0
        self.initialize()
        with self._connect() as connection:
            if all_required or not acceptance_ids:
                cursor = connection.execute(
                    """
                    UPDATE acceptance_checks
                    SET status = 'stale', effective_passed = 0, summary = ?
                    WHERE task_id = ? AND status = 'passed'
                    """,
                    (redact_sensitive_text(reason), task_id),
                )
            else:
                placeholders = ",".join("?" for _ in acceptance_ids)
                cursor = connection.execute(
                    f"""
                    UPDATE acceptance_checks
                    SET status = 'stale', effective_passed = 0, summary = ?
                    WHERE task_id = ? AND acceptance_id IN ({placeholders}) AND status = 'passed'
                    """,
                    (redact_sensitive_text(reason), task_id, *acceptance_ids),
                )
            return cursor.rowcount

    def list_acceptance_checks(
        self,
        task_id: str,
        *,
        workspace: str | None = None,
    ) -> list[dict[str, Any]]:
        """读取任务下按验收项记录的全部检查证据。"""
        if not task_id:
            return []
        self.initialize()
        if workspace is not None and self.get_dev_task(task_id, workspace=workspace) is None:
            return []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM acceptance_checks WHERE task_id = ? ORDER BY checked_at DESC",
                (task_id,),
            ).fetchall()
        return [self._serialize_acceptance_check(row) for row in rows]

    @staticmethod
    def _serialize_acceptance_check(row: sqlite3.Row) -> dict[str, Any]:
        try:
            argv = json.loads(row["argv_json"] or "[]")
        except ValueError:
            argv = []
        return {
            "check_id": row["check_id"],
            "task_id": row["task_id"],
            "run_id": row["run_id"],
            "call_id": row["call_id"],
            "acceptance_id": row["acceptance_id"],
            "step_id": row["step_id"],
            "required": bool(row["required"]),
            "code_digest": row["code_digest"],
            "cwd": row["cwd"],
            "argv": argv,
            "exit_code": row["exit_code"],
            "status": row["status"],
            "effective_passed": bool(row["effective_passed"]),
            "summary": row["summary"] or "",
            "checked_at": row["checked_at"],
        }

    def record_task_issue_discovery(
        self,
        *,
        task_id: str,
        workspace: str = "",
        acceptance_id: str = "general",
        failure_behavior: str = "check_failure",
        test_id: str = "unknown",
        error_summary: str = "",
    ) -> dict[str, Any]:
        """P5.3：首次发现问题时登记（不计修复轮次）；若已存在则保留既有轮次，换报错不重置。"""
        from agent.verification import build_issue_id

        self.initialize()
        issue_id = build_issue_id(
            task_id=task_id,
            acceptance_id=acceptance_id,
            failure_behavior=failure_behavior,
            test_id=test_id,
        )
        now = time.time()
        summary = redact_sensitive_text(error_summary or "")[:500]
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT * FROM task_issues WHERE issue_id = ?",
                (issue_id,),
            ).fetchone()
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO task_issues(
                        issue_id, task_id, workspace, acceptance_id, failure_behavior,
                        test_id, rounds_used, active_round, status, last_error_summary,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 'open', ?, ?, ?)
                    """,
                    (issue_id, task_id, workspace or "", acceptance_id or "general",
                     failure_behavior or "check_failure", test_id or "unknown", summary, now, now),
                )
            else:
                # 若之前已解决后再次复发，重新打开但保留累计 rounds_used；换报错不重置。
                next_status = existing["status"]
                if next_status == "resolved":
                    next_status = "exhausted" if int(existing["rounds_used"]) >= 3 else "open"
                connection.execute(
                    """
                    UPDATE task_issues
                    SET status = ?, last_error_summary = ?, updated_at = ?
                    WHERE issue_id = ?
                    """,
                    (next_status, summary, now, issue_id),
                )
            row = connection.execute(
                "SELECT * FROM task_issues WHERE issue_id = ?", (issue_id,),
            ).fetchone()
        return dict(row) if row is not None else {}

    def begin_task_issue_fix(
        self,
        task_id: str,
        *,
        acceptance_ids: list[str] | None = None,
    ) -> tuple[bool, str, list[dict[str, Any]]]:
        """P5.3：开始修改时登记修复轮次；若任一关联问题已满 3 轮则禁止第四轮自动写入。"""
        if not task_id:
            return True, "", []
        self.initialize()
        now = time.time()
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM task_issues WHERE task_id = ? AND status != 'resolved' ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
            if not rows:
                return True, "", []
            targets = rows
            if acceptance_ids:
                scoped = [r for r in rows if r["acceptance_id"] in acceptance_ids]
                if scoped:
                    targets = scoped
            exhausted = [
                r for r in targets
                if r["status"] == "exhausted" or int(r["rounds_used"]) >= 3
            ]
            if exhausted:
                first = exhausted[0]
                return (
                    False,
                    f"问题（验收项 {first['acceptance_id']} / {first['test_id']}）已累计 3 轮修复仍未通过，"
                    "已暂停任务并禁止第 4 轮自动写入；请人工接管处理。",
                    [dict(r) for r in exhausted],
                )
            updated: list[dict[str, Any]] = []
            for row in targets:
                if row["status"] == "fixing" and int(row["active_round"]) > 0:
                    updated.append(dict(row))
                    continue
                next_round = int(row["rounds_used"]) + 1
                connection.execute(
                    """
                    UPDATE task_issues
                    SET active_round = ?, status = 'fixing', updated_at = ?
                    WHERE issue_id = ?
                    """,
                    (next_round, now, row["issue_id"]),
                )
                refreshed = connection.execute(
                    "SELECT * FROM task_issues WHERE issue_id = ?", (row["issue_id"],),
                ).fetchone()
                if refreshed is not None:
                    updated.append(dict(refreshed))
            return True, "", updated

    def complete_task_issue_verification(
        self,
        task_id: str,
        *,
        acceptance_id: str,
        passed: bool,
        failed_test_ids: list[str] | None = None,
        error_summary: str = "",
    ) -> tuple[list[dict[str, Any]], bool]:
        """P5.3：复验使用同一轮；通过则标记 resolved，失败则结算本轮并检查是否达 3 轮上限。

        返回：(更新后的问题列表, 是否有问题达到 3 轮上限需要暂停)。
        """
        if not task_id:
            return [], False
        self.initialize()
        now = time.time()
        summary = redact_sensitive_text(error_summary or "")[:500]
        hit_limit = False
        updated: list[dict[str, Any]] = []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM task_issues WHERE task_id = ? AND acceptance_id = ? AND status != 'resolved'",
                (task_id, acceptance_id or "general"),
            ).fetchall()
            for row in rows:
                active = int(row["active_round"] or 0)
                rounds_used = int(row["rounds_used"] or 0)
                if passed:
                    final_rounds = max(rounds_used, active)
                    connection.execute(
                        """
                        UPDATE task_issues
                        SET rounds_used = ?, active_round = 0, status = 'resolved', updated_at = ?
                        WHERE issue_id = ?
                        """,
                        (final_rounds, now, row["issue_id"]),
                    )
                else:
                    # 只有本轮实际开始过修改（active > 0）才结算该轮；首次发现或未修改的失败不额外加轮
                    if failed_test_ids and row["test_id"] not in failed_test_ids:
                        continue
                    final_rounds = max(rounds_used, active) if active > 0 else rounds_used
                    if final_rounds >= 3:
                        next_status = "exhausted"
                        hit_limit = True
                    elif active > 0:
                        next_status = "verified_failed"
                    else:
                        next_status = row["status"]
                    connection.execute(
                        """
                        UPDATE task_issues
                        SET rounds_used = ?, active_round = 0, status = ?,
                            last_error_summary = CASE WHEN ? != '' THEN ? ELSE last_error_summary END,
                            updated_at = ?
                        WHERE issue_id = ?
                        """,
                        (final_rounds, next_status, summary, summary, now, row["issue_id"]),
                    )
                refreshed = connection.execute(
                    "SELECT * FROM task_issues WHERE issue_id = ?", (row["issue_id"],),
                ).fetchone()
                if refreshed is not None:
                    updated.append(dict(refreshed))
        return updated, hit_limit

    def list_task_issues(
        self,
        task_id: str,
        *,
        workspace: str | None = None,
    ) -> list[dict[str, Any]]:
        """列出任务下全部问题及其累计修复轮次。"""
        if not task_id:
            return []
        self.initialize()
        if workspace is not None and self.get_dev_task(task_id, workspace=workspace) is None:
            return []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM task_issues WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def accumulate_dev_task_usage(
        self,
        task_id: str,
        *,
        model_calls: int = 0,
        tool_calls: int = 0,
        tokens: int | None = None,
        duration_ms: int = 0,
        cost_usd: float | None = None,
        cost_known: bool = False,
        budget_limits: dict[str, Any] | None = None,
        exhausted: bool = False,
        exhausted_reason: str = "",
    ) -> dict[str, Any] | None:
        """P5.4：跨探索与续跑累计任务级运行时间、模型/工具调用、Token 与费用。"""
        if not task_id:
            return None
        self.initialize()
        now = time.time()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM dev_tasks WHERE task_id = ?", (task_id,),
            ).fetchone()
            if row is None:
                return None
            prev_tokens = row["used_tokens"]
            if prev_tokens is None and int(row["used_model_calls"] or 0) > 0:
                next_tokens = None
            elif tokens is None and model_calls > 0:
                next_tokens = None
            else:
                next_tokens = int(prev_tokens or 0) + int(tokens or 0)

            prev_cost = row["used_cost_usd"]
            prev_known = bool(row["cost_known"])
            if int(row["used_model_calls"] or 0) == 0 and prev_cost is None:
                next_cost = float(cost_usd) if cost_known and cost_usd is not None else None
                next_known = bool(cost_known and cost_usd is not None)
            elif prev_known and cost_known and prev_cost is not None and cost_usd is not None:
                next_cost = float(prev_cost) + float(cost_usd)
                next_known = True
            else:
                next_cost = None
                next_known = False

            limits_json = (
                json.dumps(budget_limits, ensure_ascii=False, sort_keys=True)
                if budget_limits is not None
                else (row["budget_limits_json"] or "{}")
            )
            connection.execute(
                """
                UPDATE dev_tasks
                SET used_model_calls = used_model_calls + ?,
                    used_tool_calls = used_tool_calls + ?,
                    used_tokens = ?,
                    used_duration_ms = used_duration_ms + ?,
                    used_cost_usd = ?,
                    cost_known = ?,
                    budget_limits_json = ?,
                    budget_exhausted = CASE WHEN ? = 1 THEN 1 ELSE budget_exhausted END,
                    budget_exhausted_reason = CASE WHEN ? != '' THEN ? ELSE budget_exhausted_reason END,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (
                    int(model_calls),
                    int(tool_calls),
                    next_tokens,
                    int(duration_ms),
                    next_cost,
                    int(next_known),
                    limits_json,
                    int(bool(exhausted)),
                    exhausted_reason,
                    exhausted_reason,
                    now,
                    task_id,
                ),
            )
        return self.get_dev_task(task_id)

    def record_artifact(
        self,
        *,
        run_id: str,
        thread_id: str,
        workspace: str,
        task_name: str,
        path: str,
        relative_path: str,
        kind: str = "verified_report",
        size_bytes: int | None = None,
        sha256: str | None = None,
    ) -> dict[str, Any]:
        """写入或更新独立成果实体记录。"""
        self.initialize()
        now = time.time()
        artifact_id = f"art_{uuid.uuid4().hex}"
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO artifacts(
                    artifact_id, run_id, thread_id, workspace, task_name,
                    path, relative_path, kind, size_bytes, sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, path) DO UPDATE SET
                    relative_path = excluded.relative_path,
                    kind = excluded.kind,
                    size_bytes = excluded.size_bytes,
                    sha256 = excluded.sha256
                """,
                (artifact_id, run_id, thread_id, workspace, task_name, path, relative_path, kind, size_bytes, sha256, now),
            )
            row = connection.execute(
                "SELECT * FROM artifacts WHERE run_id = ? AND path = ?",
                (run_id, path),
            ).fetchone()
        return dict(row) if row is not None else {}

    def list_artifacts(self, *, workspace: str, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        """按工作区列出已记录的成果实体。"""
        self.initialize()
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT artifact_id, run_id, thread_id, workspace, task_name,
                       path, relative_path, kind, size_bytes, sha256, created_at
                FROM artifacts
                WHERE workspace = ?
                ORDER BY created_at DESC
                LIMIT ? OFFSET ?
                """,
                (workspace, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------- P7：恢复、归档证据与安全同步存储方法 ----------

    def list_dev_tasks(
        self,
        *,
        workspace: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """按工作区列出开发任务（按更新时间倒序）。"""
        self.initialize()
        with self._connect() as connection:
            if workspace is not None:
                rows = connection.execute(
                    "SELECT * FROM dev_tasks WHERE workspace = ? ORDER BY updated_at DESC LIMIT ?",
                    (workspace, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM dev_tasks ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._serialize_dev_task(row) for row in rows]

    def get_latest_plan_authorization(
        self,
        task_id: str,
        *,
        workspace: str | None = None,
    ) -> dict[str, Any] | None:
        """读取任务最新一条计划授权记录。"""
        if not task_id:
            return None
        self.initialize()
        with self._connect() as connection:
            if workspace is not None:
                row = connection.execute(
                    "SELECT * FROM plan_authorizations WHERE task_id = ? AND workspace = ? "
                    "ORDER BY approved_at DESC LIMIT 1",
                    (task_id, workspace),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM plan_authorizations WHERE task_id = ? "
                    "ORDER BY approved_at DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
        if row is None:
            return None
        return self.get_plan_authorization(row["authorization_id"], workspace=workspace)

    def list_commands_for_task(self, task_id: str) -> list[dict[str, Any]]:
        """读取任务关联的全部命令执行审计记录（按时间升序）。"""
        if not task_id:
            return []
        self.initialize()
        with self._connect() as connection:
            run_rows = connection.execute(
                "SELECT run_id FROM agent_runs WHERE dev_task_id = ?",
                (task_id,),
            ).fetchall()
            run_ids = [r["run_id"] for r in run_rows]
            if not run_ids:
                return []
            placeholders = ",".join("?" for _ in run_ids)
            rows = connection.execute(
                f"SELECT * FROM command_executions WHERE run_id IN ({placeholders}) ORDER BY id ASC",
                tuple(run_ids),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                argv = json.loads(row["argv"] or "[]")
            except ValueError:
                argv = []
            result.append({
                "run_id": row["run_id"],
                "call_id": row["call_id"],
                "category": row["category"],
                "argv": argv,
                "cwd": row["cwd"],
                "status": row["status"],
                "exit_code": row["exit_code"],
                "output_summary": row["output_summary"] or "",
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
            })
        return result

    def record_task_screenshot(
        self,
        *,
        shot_id: str,
        task_id: str,
        run_id: str = "",
        workspace: str = "",
        acceptance_id: str = "general",
        phase: str = "verify",
        label: str = "",
        window_scope: str = "target_test_window",
        status: str = "archived",
        needs_recapture: bool = False,
        sensitive_flagged: bool = False,
        source_path: str = "",
        archived_path: str = "",
        sha256: str = "",
        size_bytes: int = 0,
    ) -> dict[str, Any]:
        """P7.2：保存或更新归档截图元数据。"""
        self.initialize()
        now = time.time()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO task_screenshots(
                    shot_id, task_id, run_id, workspace, acceptance_id, phase, label,
                    window_scope, status, needs_recapture, sensitive_flagged,
                    source_path, archived_path, sha256, size_bytes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shot_id) DO UPDATE SET
                    run_id = excluded.run_id,
                    acceptance_id = excluded.acceptance_id,
                    phase = excluded.phase,
                    label = excluded.label,
                    window_scope = excluded.window_scope,
                    status = excluded.status,
                    needs_recapture = excluded.needs_recapture,
                    sensitive_flagged = excluded.sensitive_flagged,
                    source_path = excluded.source_path,
                    archived_path = excluded.archived_path,
                    sha256 = excluded.sha256,
                    size_bytes = excluded.size_bytes,
                    created_at = excluded.created_at
                """,
                (
                    shot_id, task_id, run_id, workspace or "", acceptance_id or "general",
                    phase or "verify", redact_sensitive_text(label or ""),
                    window_scope or "target_test_window", status,
                    int(bool(needs_recapture)), int(bool(sensitive_flagged)),
                    source_path, archived_path, sha256, int(size_bytes), now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM task_screenshots WHERE shot_id = ?", (shot_id,),
            ).fetchone()
        return self._serialize_task_screenshot(row) if row is not None else {}

    @staticmethod
    def _serialize_task_screenshot(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "shot_id": row["shot_id"],
            "task_id": row["task_id"],
            "run_id": row["run_id"],
            "workspace": row["workspace"],
            "acceptance_id": row["acceptance_id"],
            "phase": row["phase"],
            "label": row["label"],
            "window_scope": row["window_scope"],
            "status": row["status"],
            "needs_recapture": bool(row["needs_recapture"]),
            "sensitive_flagged": bool(row["sensitive_flagged"]),
            "source_path": row["source_path"],
            "archived_path": row["archived_path"],
            "sha256": row["sha256"],
            "size_bytes": int(row["size_bytes"] or 0),
            "created_at": row["created_at"],
        }

    def list_task_screenshots(
        self,
        task_id: str,
        *,
        workspace: str | None = None,
    ) -> list[dict[str, Any]]:
        """按任务列出归档截图（支持工作区隔离）。"""
        if not task_id:
            return []
        self.initialize()
        if workspace is not None and self.get_dev_task(task_id, workspace=workspace) is None:
            return []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM task_screenshots WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
        return [self._serialize_task_screenshot(row) for row in rows]

    def get_task_screenshot(
        self,
        task_id: str,
        shot_id: str,
        *,
        workspace: str | None = None,
    ) -> dict[str, Any] | None:
        """读取单条归档截图元数据。"""
        self.initialize()
        if workspace is not None and self.get_dev_task(task_id, workspace=workspace) is None:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM task_screenshots WHERE task_id = ? AND shot_id = ?",
                (task_id, shot_id),
            ).fetchone()
        return self._serialize_task_screenshot(row) if row is not None else None

    def upsert_task_report(
        self,
        *,
        task_id: str,
        workspace: str,
        title: str,
        plan_version: int,
        scope_version: int,
        sync_state: str,
        sync_block_reason: str = "",
        report: dict[str, Any],
        report_md_path: str = "",
    ) -> dict[str, Any]:
        """P7.2 / P7.4：持久化归档任务报告。"""
        self.initialize()
        now = time.time()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO task_reports(
                    task_id, workspace, title, plan_version, scope_version,
                    sync_state, sync_block_reason, report_json, report_md_path, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    workspace = excluded.workspace,
                    title = excluded.title,
                    plan_version = excluded.plan_version,
                    scope_version = excluded.scope_version,
                    sync_state = excluded.sync_state,
                    sync_block_reason = excluded.sync_block_reason,
                    report_json = excluded.report_json,
                    report_md_path = excluded.report_md_path,
                    updated_at = excluded.updated_at
                """,
                (
                    task_id,
                    workspace or "",
                    redact_sensitive_text(title or "开发任务"),
                    int(plan_version),
                    int(scope_version),
                    sync_state,
                    redact_sensitive_text(sync_block_reason or ""),
                    json.dumps(report, ensure_ascii=False),
                    report_md_path,
                    now,
                ),
            )
        return self.get_task_report(task_id, workspace=workspace) or {}

    def get_task_report(
        self,
        task_id: str,
        *,
        workspace: str | None = None,
    ) -> dict[str, Any] | None:
        """按原工作区与任务编号读取归档报告。"""
        self.initialize()
        with self._connect() as connection:
            if workspace is not None:
                row = connection.execute(
                    "SELECT * FROM task_reports WHERE task_id = ? AND workspace = ?",
                    (task_id, workspace),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM task_reports WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
        if row is None:
            return None
        try:
            report_data = json.loads(row["report_json"] or "{}")
        except ValueError:
            report_data = {}
        return {
            "task_id": row["task_id"],
            "workspace": row["workspace"],
            "title": row["title"],
            "plan_version": row["plan_version"],
            "scope_version": row["scope_version"],
            "sync_state": row["sync_state"],
            "sync_block_reason": row["sync_block_reason"] or "",
            "report": report_data,
            "report_md_path": row["report_md_path"] or "",
            "updated_at": row["updated_at"],
        }

    def create_sync_batch(
        self,
        *,
        sync_id: str,
        task_id: str,
        workspace: str,
        copy_root: str,
        source_git_before: dict[str, Any],
        files: list[dict[str, Any]],
        status: str = "applying",
    ) -> None:
        """P7.4：创建同步批次并先记录每个文件的写前状态。"""
        self.initialize()
        now = time.time()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO sync_batches(
                    sync_id, task_id, workspace, copy_root, status,
                    source_git_before_json, source_git_after_json, conflicts_json,
                    error_message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, '{}', '[]', '', ?, ?)
                """,
                (
                    sync_id, task_id, workspace or "", copy_root or "", status,
                    json.dumps(source_git_before, ensure_ascii=False), now, now,
                ),
            )
            for item in files:
                connection.execute(
                    """
                    INSERT INTO sync_file_records(
                        sync_id, path, task_id, kind, source_before_sha256,
                        source_before_content, target_after_sha256, actual_after_sha256,
                        status, error_message, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'pending', '', ?)
                    """,
                    (
                        sync_id,
                        item["path"],
                        task_id,
                        item["kind"],
                        item.get("source_before_sha256"),
                        item.get("source_before_content"),
                        item.get("target_after_sha256"),
                        now,
                    ),
                )

    def update_sync_file_record(
        self,
        sync_id: str,
        path: str,
        *,
        status: str,
        actual_after_sha256: str | None = None,
        error_message: str = "",
    ) -> None:
        """P7.4：更新同步批次中单文件的写入/核对/回滚状态。"""
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE sync_file_records
                SET status = ?,
                    actual_after_sha256 = COALESCE(?, actual_after_sha256),
                    error_message = ?,
                    updated_at = ?
                WHERE sync_id = ? AND path = ?
                """,
                (status, actual_after_sha256, error_message, time.time(), sync_id, path),
            )

    def update_sync_batch(
        self,
        sync_id: str,
        *,
        status: str,
        source_git_after: dict[str, Any] | None = None,
        conflicts: list[dict[str, Any]] | None = None,
        error_message: str = "",
    ) -> None:
        """P7.4：更新同步批次状态与写后暂存区核对结果。"""
        self.initialize()
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE sync_batches
                SET status = ?,
                    source_git_after_json = COALESCE(?, source_git_after_json),
                    conflicts_json = COALESCE(?, conflicts_json),
                    error_message = ?,
                    updated_at = ?
                WHERE sync_id = ?
                """,
                (
                    status,
                    json.dumps(source_git_after, ensure_ascii=False) if source_git_after is not None else None,
                    json.dumps(conflicts, ensure_ascii=False) if conflicts is not None else None,
                    redact_sensitive_text(error_message or ""),
                    time.time(),
                    sync_id,
                ),
            )

    def get_sync_batch(self, sync_id: str) -> dict[str, Any] | None:
        """读取单次同步批次及其全部文件状态。"""
        self.initialize()
        with self._connect() as connection:
            batch = connection.execute(
                "SELECT * FROM sync_batches WHERE sync_id = ?", (sync_id,),
            ).fetchone()
            if batch is None:
                return None
            files = connection.execute(
                "SELECT * FROM sync_file_records WHERE sync_id = ? ORDER BY path ASC",
                (sync_id,),
            ).fetchall()
        return self._serialize_sync_batch(batch, files)

    def list_sync_batches(
        self,
        *,
        task_id: str | None = None,
        workspace: str | None = None,
        statuses: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """按任务、工作区或状态列出同步批次。"""
        self.initialize()
        clauses: list[str] = []
        params: list[Any] = []
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if workspace is not None:
            clauses.append("workspace = ?")
            params.append(workspace)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as connection:
            batches = connection.execute(
                f"SELECT * FROM sync_batches {where} ORDER BY created_at DESC",
                tuple(params),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for batch in batches:
                files = connection.execute(
                    "SELECT * FROM sync_file_records WHERE sync_id = ? ORDER BY path ASC",
                    (batch["sync_id"],),
                ).fetchall()
                result.append(self._serialize_sync_batch(batch, files))
        return result

    @staticmethod
    def _serialize_sync_batch(batch: sqlite3.Row, files: list[sqlite3.Row]) -> dict[str, Any]:
        def _load(raw: str | None, fallback: Any) -> Any:
            try:
                return json.loads(raw) if raw else fallback
            except ValueError:
                return fallback

        return {
            "sync_id": batch["sync_id"],
            "task_id": batch["task_id"],
            "workspace": batch["workspace"],
            "copy_root": batch["copy_root"],
            "status": batch["status"],
            "source_git_before": _load(batch["source_git_before_json"], {}),
            "source_git_after": _load(batch["source_git_after_json"], {}),
            "conflicts": _load(batch["conflicts_json"], []),
            "error_message": batch["error_message"] or "",
            "created_at": batch["created_at"],
            "updated_at": batch["updated_at"],
            "files": [
                {
                    "path": f["path"],
                    "kind": f["kind"],
                    "source_before_sha256": f["source_before_sha256"],
                    "source_before_content": f["source_before_content"],
                    "target_after_sha256": f["target_after_sha256"],
                    "actual_after_sha256": f["actual_after_sha256"],
                    "status": f["status"],
                    "error_message": f["error_message"] or "",
                    "updated_at": f["updated_at"],
                }
                for f in files
            ],
        }


# ============================================================
# 2. 进程级共享存储实例
# ============================================================

# 服务、同步 runner 与定时任务共用同一个轻量存储对象；每次 SQL 仍各自开关连接。
_store: RuntimeStore | None = None

# 双重检查锁只保护惰性创建，不把数据库连接本身跨线程共享。
_store_lock = threading.Lock()


def get_runtime_store() -> RuntimeStore:
    """获取进程级运行数据存储。

    数据库放在 LangGraph Checkpointer 同目录，并使用独立文件名与连接。
    """
    global _store
    if _store is None:
        with _store_lock:
            if _store is None:
                path = RUNTIME.sqlite_path.expanduser().resolve().with_name("runtime.sqlite3")
                _store = RuntimeStore(path)
    return _store
