# 真实数据隔离恢复演练记录（2026-12-08）

- **执行日期**：2026-12-08
- **源数据目录（仅只读备份，未修改）**：`~/Library/Application Support/com.fmq.automationagent/data`
- **隔离演练目录（演练后已清理）**：`~/Documents/AXU/axu-recovery-drill-2026-12-08`
- **备份与恢复工具**：`uv run --frozen python -m runtime.data_backup`

## 1. 日用原库基线（演练前 / 演练后核对）

演练前先确认无活跃桌面应用进程，并停止了 12 月 7 日遗留的孤儿 sidecar 进程后记录原库基线：

| 文件名 | 大小（字节） | SHA-256（演练前） | 演练后核对 |
|---|---:|---|---|
| `memory.sqlite` | 579,563,520 | `745e34d57ac0d485e81c525fa778866ce9e8d90acac420c948ccf4b1c1683dac` | 完全一致 |
| `memory.sqlite-wal` | 4,812,192 | `37de970799c771d833f84532d5ca47afa18f7497ad690b7f9fc66ecab61bbe9a` | 完全一致 |
| `runtime.sqlite3` | 794,624 | `955c7b21ed1d15426a77e7fb6966135ab4d9a90871f857b34a35fed7cfe8c8d7` | 完全一致 |
| `runtime.sqlite3-wal` | 0 | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` | 完全一致 |
| `store.sqlite` | 4,096 | `97e8d54f8a7255106f66cf1b213c4a4d7b558d21310b1c2bfedc3d0d526dddda` | 完全一致 |
| `store.sqlite-wal` | 152,472 | `09e57acdd337db135445c165aeefc0645db42eea14f1be53488b6bc3f6417500` | 完全一致 |

> 说明：由于原库处于 WAL 模式，SQLite `mode=ro` 打开读取过程中会刷新 `-shm` 索引映射，三份主数据库文件与 WAL 日志文件的大小、mtime 及 SHA-256 演练前后完全一致。

## 2. 备份、完整性校验与隔离恢复

1. **执行备份**：
   ```bash
   uv run --frozen python -m runtime.data_backup backup \
     "$HOME/Library/Application Support/com.fmq.automationagent/data" \
     "$HOME/Documents/AXU/axu-recovery-drill-2026-12-08/backup"
   ```
   - 备份通过 SQLite 在线 backup API 合并了未 checkpoint 的 WAL 数据并转为 `DELETE` 模式，生成 `manifest.json`（权限 `0600`）：
     - `memory.sqlite`：580,702,208 字节，SHA-256 `1ad23d24feed440c1958ebb7bcd9909c07f7836520dcfa2bf4ddb79467e5562c`
     - `runtime.sqlite3`：794,624 字节，SHA-256 `59300a1fb4a73535cc6e8fcceb3e9189d8489ae53e0e2c8ddabd21ba9c13bdc1`
     - `store.sqlite`：24,576 字节，SHA-256 `e50b31aa5d6c13dcfd440e0c37d9ac5cd0636651b898e961cdd9eebd51d06968`
2. **只读完整性检查（`PRAGMA integrity_check`）**：
   - `memory.sqlite`：`ok`（`checkpoints`: 18,663 行，`writes`: 24,977 行）
   - `runtime.sqlite3`：`ok`（`agent_runs`: 251 行，`thread_workspaces`: 125 行，`command_executions`: 101 行，`approval_decisions`: 62 行，`run_call_records`: 484 行，`repair_sessions`: 13 行，`repair_change_groups`: 5 行，`repair_change_files`: 10 行，`scheduled_tasks`: 2 行，`runtime_metadata`: 1 行）
   - `store.sqlite`：`ok`（`store_migrations`: 5 行，`store`: 0 行）
3. **执行隔离恢复**：
   ```bash
   uv run --frozen python -m runtime.data_backup restore \
     "$HOME/Documents/AXU/axu-recovery-drill-2026-12-08/backup" \
     "$HOME/Documents/AXU/axu-recovery-drill-2026-12-08/restored/data"
   ```
   - 恢复目录中三份 SQLite 文件均以 `0600` 权限落盘且无 `-wal` 残留。

## 3. 隔离服务实例启动与可读性验证

在隔离目录 `~/Documents/AXU/axu-recovery-drill-2026-12-08/restored` 配置占位 `.env`（不含真实 API Key）及 `working-directory.txt` 后，以桌面托管鉴权模式启动隔离 `runtime` 实例（`127.0.0.1` 随机空闲端口，`--no-schedule`）：

1. **健康检查**：`GET /health` 返回 `200 OK`（`{"status": "ok", "scheduler": false}`）。
2. **工作区与全局运行历史可读性**：
   - 非桌面模式全量分页 `GET /runs?limit=100` 共读出 **251 条**运行记录（最新 `run-68fffc48`，状态 `succeeded`），与 `runtime.sqlite3` 原表行数一致。
   - 桌面托管模式（`X-Agent-Workspace` + `Bearer`）按工作区隔离查询正常：
     - `scope=legacy`：首页返回 31 条旧版未归档运行；
     - `/Users/fmq/Documents/workspace/Python/python3`：60 条运行、20 个会话（`run-833a9f9e`, `succeeded`）；
     - `/Users/fmq/Documents/workspace/Python/langchain1.2/automation_agent`：29 条运行、12 个会话（`run-8429d046`, `succeeded`）；
     - `/Users/fmq/Documents/AXU`：11 条运行、8 个会话（`run-68fffc48`, `succeeded`）；
     - `/Users/fmq/Documents/AXU/axu-tests/01-project-locate`：4 条运行、4 个会话（`run-5503857e`, `succeeded`）。
3. **会话检查点（`memory.sqlite`）可读性**：
   - 对上述 4 个工作区各抽样 `GET /threads/messages?thread_id=...&scope=current`，全部返回 `200 OK`：
     - `task-8ec40537`：39 条消息；
     - `task-1ea320a0`：12 条消息；
     - `task-c009df9b`：21 条消息；
     - `task-3e865563`：11 条消息。
4. **长期记忆（`store.sqlite`）可读性与读写闭环**：
   - 原库 `store` 表当前无用户已保存记录，`GET /memories?scope=user` 与 `GET /memories?scope=project` 均返回 `200 OK`（`items: []`）。
   - 在隔离副本上通过 `POST /memories` 写入 1 条带 `30_days` 过期的测试记录后再 `GET /memories?scope=project`，返回 `201` 与 `200 OK` 并正确读回该条目（`revision=1`），证明恢复后的 Store 索引与读写链路完整可用。

## 4. 清理与结论

- 隔离服务进程通过 `SIGTERM` 优雅停止；
- 临时演练目录 `~/Documents/AXU/axu-recovery-drill-2026-12-08` 已彻底删除；
- 日用原库主文件与 WAL 未发生任何修改；
- **结论**：通过——三份真实 SQLite 数据库（含未 checkpoint WAL 数据）可在新隔离目录完整备份、校验、恢复并提供工作区运行历史、会话检查点及长期记忆读写服务。
