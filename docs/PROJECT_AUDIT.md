# 阿序项目现状审计

审计日期：2026-12-01。范围：工作区当前文件，而非仅 `main` 的提交 `302533c`。`AGENTS.md`、`docs/`、`evals/` 以及多处实现和测试已有未提交改动；本报告不把这些改动归为本次开发。只读检查：Python 测试 288 项通过；`desktop/npm run check` 通过。没有重新构建或运行真实桌面 App，也没有重跑真实模型评测。

## 1. 依据与判定方法

- 已阅读根目录 `AGENTS.md` 和 `docs/` 原有全部 16 份需求文档：`PRD.md`、`ARCHITECTURE.md`、`AGENT_RUNTIME.md`、`CONTEXT_ENGINEERING.md`、`MEMORY.md`、`TOOLS.md`、`MCP.md`、`SKILLS.md`、`SECURITY.md`、`EVENTS.md`、`EVALUATION.md`、`UI.md`、`API.md`、`DATABASE.md`、`MVP.md`、`ROADMAP.md`。
- 对照当前 `agent/`、`runtime/`、`desktop/`、`tests/`、`evals/`、依赖清单和原根目录 `PLAN.md`（现为 `docs/IMPLEMENTATION_HISTORY.md`）。历史验收记录只作背景，不替代当次运行证据。
- “已完成”表示代码和相应自动化证据存在；不等于全部真实任务或非功能指标已达标。“部分完成”表示有可用子集。“未完成”表示未见实现。“需要重构”仅用于具体的职责或安全问题，不要求大规模改架构。

## 2. 目录与技术栈

| 位置 | 职责与实际技术 | 审计结论 |
|---|---|---|
| `agent/config.py`、`context.py`、`workspace.py`、`graph.py` | Python 3.13；环境配置、每轮上下文、工作区绑定、LangChain `create_agent` 装配 | 单 Agent 装配中心已形成；配置在导入时固化，模型切换需重启 |
| `agent/middleware/` | LangChain 限次、重试、Todo、上下文清理、PII；自定义取消、权限闸门、事件、运行上下文与耗时 | 复用框架能力合理；权限跨两层配合，须以测试守住边界 |
| `agent/tools/` | 19 个登记工具：工作区文件与搜索、结构化编辑和恢复、长期记忆、受控命令、通知；风险表逐项登记 | 基础文件能力充分；不是通用 Shell、文档解析或网络搜索 |
| `runtime/` | FastAPI、Pydantic、WebSocket、APScheduler、SQLite；run 生命周期、审批、事件、持久化、备份 | 同步 Agent 流经工作线程送到有界事件队列；HTTP 与 WS 入口集中在 `server.py` |
| `desktop/web/` | 原生 HTML/CSS/JavaScript；连接页、对话工作台、历史、审批、记忆和任务清单 | 可用的单页工作台；完整设置、专用成果区和多媒体输入仍缺 |
| `desktop/src-tauri/` | Tauri 2/Rust；macOS 宿主、目录选择、sidecar 生命周期、凭证及模型 Key 入口 | 当前面向 macOS；未见 Windows/Linux 打包验收 |
| `desktop/scripts/` | PyInstaller sidecar 构建、语法检查、App 移动 | 打包链存在；本次仅运行语法检查 |
| `tests/`、`evals/` | pytest 假模型与隔离测试；真实模型基线脚本及 3 个样本结果 | 288 项回归通过；3/3 仅为一次 MiniMax-M3 小样本，不是稳定成功率 |
| `courseware/`、原 `LEARNING.md` 与 `KNOWLEDGE.md`（现合并为 `docs/LEARNING_GUIDE.md`） | 学习材料与源码索引 | 不属于运行时依赖 |
| `data/`、`desktop/build/`、`desktop/node_modules/`、`desktop/src-tauri/target/` | 本地数据和生成物 | 不计为源代码或新能力 |

依赖来源：`pyproject.toml`/`uv.lock`、`desktop/package.json`/`package-lock.json`、`desktop/src-tauri/Cargo.toml`/`Cargo.lock`。Python 主干包含 LangChain/LangGraph、FastAPI、SQLite Checkpointer、APScheduler；桌面端不使用前端框架。

## 3. 运行路径与模块依赖

```mermaid
flowchart LR
  UI[desktop/web/workbench.html] -->|HTTP 与 WS| API[runtime/server.py]
  HOST[desktop/src-tauri/src/lib.rs] -->|启动/停止、目录和凭证| API
  API --> RM[runtime/runs.py + approvals.py]
  RM --> C[runtime/consumer.py]
  C --> A[runtime/runner.py + agent/graph.py]
  A --> MW[agent/middleware/]
  MW --> T[agent/tools/]
  T --> W[agent/workspace.py + tools/files.py]
  A --> CP[LangGraph SQLite Checkpointer/Store]
  API --> DB[runtime/storage.py]
  C --> E[runtime/events.py]
  E --> UI
  S[runtime/scheduler.py] --> R[runtime/runner.py]
  R --> A
  B[runtime/data_backup.py] -->|SQLite 在线快照| DB
```

`runtime/runner.py` 为 Python/调度入口；WebSocket 由 `RunManager` 和 `StreamConsumer` 直接使用同一个 Agent 单例。`agent/tools/risk.py` 给出决策；`TaskGateMiddleware` 拦截模型调用，`EventBridgeMiddleware` 在实际工具调用前做逐次审批。`runtime/workspaces.py` 核验 Rust 维护的目录清单，`workspace_scope` 把本轮目录传给文件工具。运行库、Checkpointer、Store 分别持久化运行记录、会话、长期记忆；不宜新增一套平行会话状态。

## 4. 主要实现与质量

- **已完成的基础**：多轮检查点、流式文本/工具事件、取消与单终态、逐次审批、工作区边界、运行历史、长期记忆、受控代码检查、单/多文件编辑与备份恢复。证据分别见 `agent/graph.py`、`runtime/consumer.py`、`runtime/runs.py`、`runtime/approvals.py`、`agent/tools/`、`runtime/storage.py` 和对应 `tests/test_*.py`。
- **已完成的持久化子集**：`runtime/storage.py` 存 `scheduled_tasks`、`agent_runs`、`thread_workspaces`、`command_executions`、修复组；`agent/graph.py` 创建 SQLite Checkpointer/Store；`runtime/data_backup.py` 用 SQLite 在线备份并验证恢复到新目录。目标数据库表清单见 `docs/DATABASE.md`，多数尚未建立。
- **已完成的桌面子集**：Rust 启动 loopback sidecar，HTTP Bearer 和 WS 子协议凭证校验；工作台有对话、历史、Todo、审批、取消、记忆。`desktop/src-tauri/src/lib.rs` 目前只提供 API Key 录入，供应商/模型/Base URL 改动依赖 `.env`。
- **测试边界**：本次 `python -m pytest tests/ -q` 退出码 0，共 288 项；`npm run check` 退出码 0。该检查只验证 JavaScript 语法，不证明 UI 行为。`evals/results/baseline-2026-12-01.json` 记录一次 3/3；其中定位任务发生不必要的命令审批，修复回答出现替换字符，且原报告没有 Agent 自身复验的独立机器判定。

## 5. 架构与安全发现

| 优先级 | 发现与代码依据 | 处理原则 |
|---|---|---|
| P0 | `docs/MVP.md` 的“文档归类、生成报告、验证文件”未有固定任务评测。`agent/tools/files.py` 可读写，`runtime/events.py` 的 `run.end` 只代表循环结束；`workbench.html` 也注明不能直接当任务成功。 | 先用隔离 Markdown 样本建立客观验收，再补最小缺口。 |
| P0 | `agent/tools/commands.py:_validate_argv` 允许 `npm run test/lint/build/check` 和 pytest/Cargo；这些命令会执行项目代码。`_safe_environment` 过滤变量、进程组限时，但没有 OS 文件系统或网络隔离。 | 保持逐次审批，并在 UI 明示“执行工作区代码”；不得把白名单称为可靠沙箱。通用 Shell 继续禁用。 |
| P1 | `agent/graph.py` 对全部工具套 `ToolRetryMiddleware(max_retries=2)`。有副作用工具若执行后抛错，存在重复作用风险；现有工具常把失败转为返回值，但不能覆盖未来所有异常。 | 在现有装配层按工具副作用收紧重试，并做故障注入；不要再造通用执行框架。 |
| P1 | `runtime/runs.py:disconnect` 取消连接所属 run；`runtime/server.py:websocket_events` 断开即调用。与 `docs/ARCHITECTURE.md`“客户端断线不得直接导致后台任务丢失”不一致。 | 明确桌面交互任务为断线取消，或实现持久后台任务；后者排在 MVP 之后。 |
| P1 | `runtime/events.py:BaseEvent` 无 `event_id/sequence`，`runtime/storage.py` 无事件日志；断线后无法补发。 | 在后台任务需求成立时再新增序号和必要事件持久化。 |
| P1 | `desktop/src-tauri/src/lib.rs:save_model_api_key` 直接重写应用 `.env`，虽然设 `0600`，仍非系统安全凭据存储；没有连接测试。 | 先评估本机 Key 存储与原子写，再扩展模型设置。 |
| P2 | `runtime/server.py` 同时容纳历史、记忆、调度、修复和 WS 协议；`agent/middleware/events.py` 同时做事件桥接、审批及修复规则，且同段 `session.edit_pending`/注释重复一次。 | 仅在对应功能变更时做局部提取和去重，保持接口与测试；不启动全面重构。 |
| P2 | `runtime/redaction.py` 依赖正则识别常见凭据，不是完整 DLP；`docs/SECURITY.md` 的 Prompt Injection 与外传边界仍需恶意样本验收。 | 用恶意文件和虚构密钥做隔离测试；权限决策继续独立于提示词。 |
| P2 | `docs/ARCHITECTURE.md` 建议启动 3 秒、API/事件 P95 200ms，但仓库无对应可重复测量；当前仅有历史单次启动观察。 | 先采样建基线，不宣布已达标。 |

结论：现有分层基本合理，主要问题是业务验收证据、部分安全边界和后续能力缺口。未见必须整体重写的证据。`server.py` 和事件中间件有局部职责拥挤；`run_task` 与 WS 两条入口共享 Agent，属于必要适配，不算重复 Agent 引擎。
