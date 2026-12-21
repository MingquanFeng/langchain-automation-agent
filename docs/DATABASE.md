# 数据库设计

## 20. 数据库设计需求

### 20.1 核心数据表

当前采用三份本地 SQLite 数据库：LangGraph Checkpointer 保存会话状态，SQLite Store 保存长期记忆，`runtime.sqlite3` 保存运行记录和调度数据。运行库现有 `scheduled_tasks`、`agent_runs`、`thread_workspaces`、`thread_index`、`thread_meta`、`thread_search_fts`（FTS5，缺失时降级 LIKE）、`command_executions`、`approval_decisions`、`run_call_records`、`repair_sessions`、`repair_change_groups`、`repair_change_files`、`task_items`、`dev_tasks`、`plan_versions`、`plan_authorizations`、`artifacts` 等表。`approval_decisions` 以 `run_id` 和 `call_id` 关联审批与执行结果，仅保存工具名、风险级别、决定、批准依据（`approval_basis`）、范围版本（`scope_version`）、执行状态、耗时及适用时的备份 ID；`plan_authorizations` 保存已批准开发计划的任务级边界、脚本摘要、隔离副本路径（`copy_root`）、原目录及暂存区基线摘要（`source_baseline_json`，含 `runtime_env` 隔离运行环境摘要）以及授权生命周期状态（`status`：`active`/`revoked`/`expired`/`cancelled`、`revoked_at`、`revoke_reason`）；`run_call_records` 保存模型和工具的逐次调用状态、耗时、错误类型及可得 Token，不保存输入输出。`dev_tasks` 与 `plan_versions` 按工作区与会话归属持久化开发任务及每次计划版本快照，严格区分频繁递增的 `plan_version` 与授权范围变更才递增的 `scope_version`，并保留用户跳过必验步骤的阻塞记录与已授权范围摘要；`agent_runs.dev_task_id` 与 `task_items` 扩展列均通过幂等 `ALTER TABLE` 增量升级，旧库与旧会话完整可读。旧记录不回填推测结果。删除运行、会话或历史时同步级联清理。

`run_call_records.id` 唯一区分每次执行尝试；只读工具重试沿用同一 `call_id`，两次尝试都保留原 ID 以关联工具调用。旧版轨迹表曾以 `(run_id, kind, call_id)` 限制唯一，启动时在同一 SQLite 事务内迁移并保留原记录与顺序；后续重试不会丢失第二条轨迹。

P9 的运行历史日期范围使用现有 `agent_runs.started_at` 和工作区字段查询。筛选在排序与 `LIMIT/OFFSET` 前执行，时间区间采用 UTC Unix 秒的左闭右开边界；没有新增列或迁移，旧库保持可读。

下表是目标数据模型，列出的表不代表当前已经建成。新增实体应优先沿用现有数据库和兼容迁移机制；LangGraph 管理的表继续由对应持久化组件维护。

| 数据表 | 用途 |
|---|---|
| sessions | 会话信息 |
| messages | 消息展示记录 |
| workspaces | 工作空间 |
| runs | 任务运行实例 |
| task_items | 子任务记录 |
| tool_calls | 工具调用记录；当前由 `run_call_records` 保存最小元数据 |
| model_calls | 模型调用记录；当前由 `run_call_records` 保存最小元数据 |
| approvals | 人工审批记录；当前由 `approval_decisions` 保存最小可追溯字段 |
| memories | 长期记忆 |
| schedules | 定时任务配置 |
| schedule_runs | 定时任务执行记录 |
| artifacts | 任务生成成果 |
| events | 必要的业务事件记录 |
| model_configs | 模型非敏感配置 |
| mcp_servers | MCP 服务配置 |
| skills | 技能配置 |
| settings | 应用设置 |
| eval_cases | 评估测试用例 |
| eval_runs | 评估运行结果 |

LangGraph Checkpointer 所需的数据结构由对应持久化组件管理。

应用层消息展示记录与 Agent 状态应明确数据来源，避免形成两个相互冲突的状态系统。

### 20.2 核心实体关系

- 一个工作空间可以关联多个会话。
- 一个会话可以包含多条消息。
- 一个会话可以产生多个任务运行实例。
- 一个任务可以包含多个子任务。
- 一个任务可以包含多次模型调用。
- 一个任务可以包含多次工具调用。
- 一个任务可以产生多个成果文件。
- 一个定时任务可以产生多次执行记录。

### 20.3 数据管理

支持：

- 数据库版本迁移。
- 数据备份。
- 数据恢复。
- 历史记录清理。
- 日志保留周期。
- 孤立数据清理。
- 用户主动删除数据。

---
