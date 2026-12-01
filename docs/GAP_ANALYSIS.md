# 需求与实现差距

基线为 2026-12-01 当前工作区。状态定义见 [PROJECT_AUDIT.md](PROJECT_AUDIT.md)。表内“已完成”只表示列出的范围有实现和回归证据；未测的真实任务和指标单列为“部分完成”。优先级按 MVP 单 Agent 闭环排序。

## 1. MVP 必选项逐项对照

| MVP 功能 | 状态 | 当前代码证据与差距 | 优先级 |
|---|---|---|---|
| 桌面客户端 | 部分完成 | `desktop/src-tauri/src/lib.rs`、`desktop/web/workbench.html`；macOS 打包链存在，本次未做 App 实机或跨平台验收 | P0 |
| 模型配置 | 部分完成 | `agent/config.py` 支持供应商/模型/Base URL；Rust 只提供 Key 录入和重启，没有完整 UI/连接测试 | P1 |
| 多轮对话、历史会话 | 已完成 | `agent/graph.py` Checkpointer；`runtime/server.py:/threads`、`/threads/messages`；工作台可恢复 | — |
| 工作目录管理 | 部分完成 | Rust 维护目录清单；`runtime/workspaces.py` 核验；项目规则、细粒度目录授权与配置未做 | P1 |
| ReAct 工具调用 | 已完成 | `agent/graph.py:build_agent` 使用 `create_agent`，`ALL_TOOLS` 注册 | — |
| 基础文件工具 | 部分完成 | `agent/tools/files.py` 有列举、搜索、读写、JSON；`docs/TOOLS.md` 的移动、复制、删除、file_info 等未做 | P1/P2 |
| 实时事件流、工具状态展示 | 已完成 | `runtime/events.py`、`consumer.py`、`server.py:/ws`、工作台工具卡 | — |
| 基础任务规划 | 部分完成 | `ObservableTodoListMiddleware` 与工作台清单；缺依赖、结果、失败原因等结构化子任务字段 | P1 |
| 权限控制、危险操作审批 | 部分完成 | `agent/tools/risk.py`、`TaskGateMiddleware`、`EventBridgeMiddleware`、`ApprovalBroker` 逐次审批；会话级授权、参数修改、审批持久历史未做；命令非 OS 沙箱 | P0/P1 |
| 任务取消、异常处理 | 部分完成 | `runtime/runs.py`、`consumer.py`、`commands.py`；同步模型/文件调用不能硬中断，当前行为是等待完成后停止 | P0 |
| SQLite 持久化 | 已完成 | Checkpointer、Store、`runtime/storage.py` 三库；目标实体表未全覆盖 | — |
| 基础结果校验 | 部分完成 | 修复路径可复跑原开发检查；通用文档报告没有机器校验门槛 | P0 |
| 基础运行日志 | 已完成 | `runtime/storage.py` 保存 run 状态、结果、错误；日志脱敏在 `runtime/redaction.py` | — |

**标准业务闭环**：`docs/MVP.md:24.3` 的 10 步里，目录选择、扫描/读取、写报告、事件、审批、取消都有支撑。目录全部 Markdown 的完整覆盖、主题归类质量、原件未改、成果内容/路径核验和失败后准确汇报，尚无固定隔离样本的一次端到端证据。因此整体标记 **部分完成**，不能仅因 288 项假模型测试通过就写“完成”。

## 2. 其余需求逐项对照

| 文档/需求组 | 状态 | 已有实现与剩余差距 |
|---|---|---|
| `PRD.md` 产品范围与个人场景 | 部分完成 | 文件与代码修复可用；CSV/Excel、PDF/Word、网页研究、知识整理等场景没有专用能力或验收。企业多租户等明确不在初期范围。 |
| `ARCHITECTURE.md` 分层与技术栈 | 部分完成 | 七层对应现有 Tauri/FastAPI/Agent/SQLite；服务和事件中间件职责偏多，细粒度指标未测。macOS 当前目标，Windows/Linux 未完成。 |
| `AGENT_RUNTIME.md` 循环、模型与执行模式 | 部分完成 | `create_agent`、限次、重试、流式输出可用；对话/自动/计划/后台模式未形成统一可选协议；成本/总时限、能力检测、连接测试未做。 |
| `AGENT_RUNTIME.md` 规划、状态、结果校验 | 部分完成 | Todo 和修复轮次有状态；通用任务的依赖、调整、验证、等待输入、暂停/恢复没有完整模型和 UI。 |
| `AGENT_RUNTIME.md` 工作空间、人机协同 | 部分完成 | 目录切换、隔离、单次允许/拒绝、取消可用；细粒度工作区规则、会话级授权、参数修改、用户接管未做。修复组可恢复，不等于任意任务中断恢复。 |
| `AGENT_RUNTIME.md` 调度与并发 | 部分完成 | APScheduler + SQLite `scheduled_tasks` 供独立服务；桌面托管服务禁用调度，单次定时、后台任务队列、全局并发策略和离线补执行未做。 |
| `CONTEXT_ENGINEERING.md` | 部分完成 | `ContextInjectionMiddleware` 注入运行信息，LangChain `ContextEditingMiddleware` 清理旧工具结果；无按任务检索/分类预算、历史摘要、调试视图。 |
| `MEMORY.md` | 部分完成 | Checkpointer、长期 SQLite Store、用户/项目隔离、CRUD、过期和修订已做；没有相关性检索/FTS、禁用/全清、任务经验治理；当前不应把全量记忆自动注入。 |
| `TOOLS.md` | 部分完成 | `ALL_TOOLS` 与风险登记完整覆盖现有 19 工具；移动/复制/删除、通用文档/数据、网络工具未见登记；统一返回结构和副作用重试策略待补。 |
| `MCP.md` | 未完成 | 未见 MCP 客户端、Server 配置、连接和工具映射。属 MVP 后。 |
| `SKILLS.md` | 未完成 | 未见项目运行时的 SKILL.md 发现、按需加载或管理入口。属 MVP 后。 |
| `SECURITY.md` | 部分完成 | 路径规范化、敏感文件过滤、逐次审批、loopback 鉴权和基础脱敏已做；受控命令仍执行项目代码，无 OS 沙箱；Key 文件保存和 Prompt Injection 评测待加强。 |
| `EVENTS.md` 事件 | 部分完成 | 11 类事件及版本字段存在；无序号、持久事件、重连补发；断线会取消本次交互任务。 |
| `EVENTS.md` 可观测 | 部分完成 | run_id、工具状态/时长、命令记录、TimingMiddleware；缺每次模型调用、价格/成本、审批持久记录、日志查询导出。 |
| `EVALUATION.md` | 部分完成 | 288 项隔离回归；`evals/run_baseline.py` 仅 3 个小样本，非 EVAL-001 至 018 全集；没有可重复成功率、权限违规和性能统计。 |
| `UI.md` | 部分完成 | 对话、Markdown、工具卡、Todo、历史、记忆、目录选择与审批已有；浅色主题、完整设置、成果专用展示、上传/拖拽、代码高亮、公式、消息编辑/导出未见实现。 |
| `API.md` | 部分完成 | 所列当前路由在 `runtime/server.py`；WS/Pydantic 严格校验；没有统一 HTTP 业务错误码，暂停/查询工具/用量接口在计划中。 |
| `DATABASE.md` | 部分完成 | 三库和备份/恢复、运行/调度/修复表可查；目标 `task_items`、`model_calls`、`approvals`、`artifacts`、`events` 等尚未建表。不能以目标表清单当现状。 |
| `ROADMAP.md` 阶段一/二 | 部分完成 | 基础执行与桌面主链已建；仍缺 MVP 文档任务的实机验收、完整模型配置与专用成果展示。 |
| `ROADMAP.md` 阶段三/四 | 部分完成 | Todo、审批、记忆、工具清理已有；通用计划状态、结果校验、恢复和上下文预算不足。 |
| `ROADMAP.md` 阶段五/六 | 部分完成 | 定时、受控开发检查、日志和少量评测已有；MCP、Skills、通用文档工具、成本统计和全面评测缺。 |
| `ROADMAP.md` 阶段七 | 未完成 | 子 Agent、多 Agent、浏览器/桌面自动化、智能路由等未见实现；按路线留到单 Agent 稳定后。 |

## 3. 需局部重构的项

1. **副作用重试边界**：`agent/graph.py` 的统一 `ToolRetryMiddleware` 对写文件、通知、记忆和命令均可包裹。应确认异常后的幂等性或按风险分类限制重试。关联 `agent/tools/risk.py`、`tests/test_reliability.py`。
2. **命令权限说明与隔离**：`agent/tools/commands.py` 的脚本白名单是输入约束，不是可执行代码隔离。保留单次审批，先测试项目脚本可触及的范围，再决定是否引入更强隔离；不扩大命令集。
3. **热点模块职责**：`runtime/server.py` 和 `agent/middleware/events.py` 承担多类业务；`events.py` 的编辑待审批状态赋值及注释在同一函数中重复。只在实际修改相关功能时做小范围提取。

上述“需要重构”不覆盖整个系统。优先级与具体任务见 [DEVELOPMENT_PLAN.md](DEVELOPMENT_PLAN.md)。
