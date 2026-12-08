# 需求与实现差距

状态复核日期：2026-12-08。原始 2026-12-01 审计快照保留在 [PROJECT_AUDIT.md](PROJECT_AUDIT.md)，后续实施与实测以 [DEVELOPMENT_PLAN.md](DEVELOPMENT_PLAN.md) 和 `evals/results/` 为准。“已完成”只表示本行明确的范围有代码和验收证据；“部分完成”表示已有可用子集，不能把后续目标算作交付。优先级按单 Agent 业务闭环排序，不等于必须立即开发。

## 1. MVP 必选项逐项对照

| MVP 功能 | 状态 | 当前代码证据与差距 | 优先级 |
|---|---|---|---|
| 桌面客户端 | 已完成（macOS MVP） | Tauri 打包 App 已实机验收文档任务、审批、取消等待、重连、历史续问及成果定位；Windows/Linux 未验收 | P2 |
| 模型配置 | 已完成（首版） | 设置页可编辑供应商、模型、Base URL 和 API Key，并测试连接及工具调用能力；保存后重启生效。Keychain 和热切换未实现 | P2 |
| 多轮对话、历史会话 | 已完成 | `agent/graph.py` Checkpointer；`runtime/server.py:/threads`、`/threads/messages`；工作台可恢复 | — |
| 工作目录管理 | 部分完成 | Rust 维护目录清单；`runtime/workspaces.py` 核验；项目规则、细粒度目录授权与配置未做 | P1 |
| ReAct 工具调用 | 已完成 | `agent/graph.py:build_agent` 使用 `create_agent`，`ALL_TOOLS` 注册 | — |
| 基础文件工具 | 部分完成 | `agent/tools/files.py` 已实现列举、搜索、读写、JSON、CSV、`file_info` 及受逐次审批的 `copy_file`、`move_file`、`delete_file`；`create_directory` 与整目录操作等未做 | P1/P2 |
| 实时事件流、工具状态展示 | 已完成 | `runtime/events.py`、`consumer.py`、`server.py:/ws`、工作台工具卡 | — |
| 基础任务规划 | 已完成（可调整清单） | `ObservableTodoListMiddleware`、`PlanAdjustCommand` 与工作台支持稳定 ID、依赖、预期/实际结果、失败/跳过原因及带 `base_version` 的计划调整；工具回执自动强制校验计划状态一致性仍未做 | P2 |
| 权限控制、危险操作审批 | 部分完成 | 风险登记、默认拒绝未知工具、逐次审批、命令脚本预览及审批持久历史已实现；历史可关联执行结果与适用时的备份 ID，并在打包 App 中验收批准成功。会话级授权、审批时修改参数未做，命令仍无 OS 沙箱 | P1 |
| 任务取消、异常处理 | 部分完成 | `runtime/runs.py`、`consumer.py`、`commands.py`；同步模型/文件调用不能硬中断，当前行为是等待完成后停止 | P0 |
| SQLite 持久化 | 已完成 | Checkpointer、Store、`runtime/storage.py` 三库；目标实体表未全覆盖 | — |
| 基础结果校验 | 部分完成 | 修复路径复跑原开发检查；指定“汇总全部 Markdown”的任务有运行时磁盘核验和历史状态。CSV 报告及一般成果尚无系统级内容核验 | P1 |
| 基础运行日志 | 已完成 | `runtime/storage.py` 保存 run 状态、结果、错误；日志脱敏在 `runtime/redaction.py` | — |

**标准业务闭环**：`MVP.md:24.3` 的固定 Markdown 样本已分别通过真实模型 CLI 和打包 App 验收；原件摘要、来源覆盖、报告内容及路径有机器和磁盘证据，运行时也会核验这类报告。M0～M3 在该固定样本上的验收条件已达成；单次通过不代表任意文档任务的稳定成功率。证据见 `evals/results/markdown-mvp-2026-12-01.json`、`evals/results/m2-report-verification-2026-12-01.md` 和 `evals/results/m3-desktop-2026-12-02.md`。

## 2. 其余需求逐项对照

| 文档/需求组 | 状态 | 已有实现与剩余差距 |
|---|---|---|
| `PRD.md` 产品范围与个人场景 | 部分完成 | 文件与代码修复、CSV 分析已实测；Excel、PDF/Word 专用处理、通用网页研究与图表等仍待具体样本。企业多租户明确不在初期范围。 |
| `ARCHITECTURE.md` 分层与技术栈 | 部分完成 | Tauri/FastAPI/Agent/SQLite 主链与 macOS 打包实测可用，已完成 10 次冷启动分段测速优化（sidecar 31.2 MiB，`/health` 中位数 5.90s，WS 5.97s，工作台 10.63s，见 `startup-benchmark-2026-12-08.md`）与真实数据隔离恢复演练（`recovery-drill-2026-12-08.md`）；服务和事件中间件职责偏多，Windows/Linux 未验收 |
| `AGENT_RUNTIME.md` 循环、模型与执行模式 | 部分完成 | `create_agent`、限次、按风险重试、流式输出、模型连接及工具能力测试已做；可选执行模式、桌面后台、总任务时限和已知价格下的成本仍缺。 |
| `AGENT_RUNTIME.md` 规划、状态、结果校验 | 部分完成 | Todo 有依赖及预期/实际结果、支持版本化计划调整与受控修复/指定 Markdown 报告核验；通用成果核验、运行层对计划步骤与回执的硬一致性校核仍未做。 |
| `AGENT_RUNTIME.md` 工作空间、人机协同 | 部分完成 | 热切换与隔离、逐次审批、取消、安全边界暂停、`/runs/{run_id}/takeover` 接管摘要、基线校验后继续及只读检查点安全续跑已实现；细粒度工作区规则、会话级授权、审批修改参数和同步工具硬中断未做。 |
| `AGENT_RUNTIME.md` 调度与并发 | 部分完成 | APScheduler + SQLite `scheduled_tasks` 供独立服务，同会话互斥；桌面禁用调度，后台队列、全局并发上限、跨进程锁和离线补执行未做。 |
| `CONTEXT_ENGINEERING.md` | 部分完成 | 按用户指令注入少量相关记忆和 CSV Skill，24k/32k 清理旧只读工具结果并已接入 28k/12k 请求级确定性历史摘要（探针 3/3 通过，80 轮 51048→12444；`MiniMax-M3` 真实模型长会话对照 `context_compaction` 1/1 通过，见 `context-compaction-2026-12-08.json`）；未做全模型硬预算、知识索引或上下文调试视图。 |
| `MEMORY.md` | 部分完成 | Checkpointer、长期 Store、作用域隔离、CRUD、过期、修订及三库在线备份/隔离恢复演练已做；当前按词项筛选少量有效记忆，未做语义/FTS 检索、禁用/全清或任务经验治理。 |
| `TOOLS.md` | 部分完成 | `ALL_TOOLS` 与风险表覆盖现有工具，CSV、指定版本 GitHub 源码读取、`file_info` 与受逐次审批的 `copy_file` / `move_file` / `delete_file` 已加入，副作用工具异常后不自动重试；`create_directory`、PDF/Word/Excel、图表与通用网络工具未做。 |
| `MCP.md` | 部分完成 | DeepWiki Streamable HTTP 的两个固定工具已接入统一审批并实机验收；通用服务配置、Stdio、资源/模板、状态和管理 UI 未做。`github_source` 不是 MCP 工具。 |
| `SKILLS.md` | 部分完成 | 内置 CSV `SKILL.md` 已按本轮用户任务加载并经真实模型、桌面验收；外部 Skill 安装、工作区发现、脚本执行和管理 UI 未做。 |
| `SECURITY.md` | 部分完成 | 路径与敏感文件边界、逐次审批、loopback 鉴权、脱敏、恶意项目样本（`adversarial_project` 与 `adversarial_injection` 均通过 `MiniMax-M3` 实测）与 `test_security_boundaries.py` 注入隔离测试已做；命令仍执行工作区代码，无 OS 沙箱；Keychain 和更广对抗覆盖待做。 |
| `EVENTS.md` 事件 | 部分完成 | 运行、工具和审批事件可实时展示，断线交互任务会协作式取消并可查终态；尚无 `sequence`、事件持久化及重连补发，后台任务需求出现后再评估。 |
| `EVENTS.md` 可观测 | 部分完成 | `agent_runs` 保存模型配置及模型/工具调用汇总，`run_call_records` 保存逐次状态、耗时、错误类型与可得 Token，`approval_decisions` 保存审批决定；历史页与 `/runs/{run_id}/trace` 可按运行核对和导出，`/metrics` 可按工作区/会话/时间汇总。经核实的价格与费用计算、通用日志查询导出仍未做；缺失用量保持未知。 |
| `EVALUATION.md` | 部分完成 | 已有 Markdown、CSV、多文件修复、恶意项目及公开源码隔离样本，报告含成功率、权限违规和用量；EVAL-001～018 未全覆盖。源码固定样本重复 5/5，不代表其他任务成功率。 |
| `UI.md` | 部分完成 | 对话、表格 Markdown、工具卡、结构化 Todo、历史、记忆、浅/深主题、模型设置和已核验 Markdown 成果卡已做；上传/拖拽、代码高亮、公式、消息编辑/导出、通用成果预览未做。 |
| `API.md` | 部分完成 | 已有运行状态、审批、逐次调用、`/runs/{run_id}/trace`、`/runs/{run_id}/takeover`、`/metrics`、`/artifacts` 与 WebSocket 的 `pause`、`plan.adjust`、`run.resume`；统一 HTTP 业务错误码、工具/Skills/MCP 查询接口仍未做。 |
| `DATABASE.md` | 部分完成 | 三库、在线备份、运行/调度/命令/修复表、运行级用量、`run_call_records` 及 `approval_decisions` 已做；目标 `task_items`、独立 `artifacts`、持久 `events` 等表尚未建。当前逐次模型/工具调用和审批由上述两张表承载，不再列为缺失。 |
| `ROADMAP.md` 阶段一/二 | 部分完成 | macOS 单 Agent Markdown MVP 固定样本与桌面主链已验收；跨平台、通用成果及高级设置仍未覆盖。 |
| `ROADMAP.md` 阶段三/四 | 部分完成 | 结构化 Todo 与版本化计划调整、安全边界暂停与接管继续、只读安全续跑、相关记忆注入、旧工具结果清理与请求级历史摘要已做；通用跨重启中断续跑和真实模型长会话对照仍待补齐。 |
| `ROADMAP.md` 阶段五/六 | 部分完成 | 独立服务调度、受控检查、首个 MCP/Skill、运行级指标、逐次调用与审批追溯、多种真实评测已做；桌面后台、通用工具、经核实价格的成本计算和更完整评测仍缺。 |
| `ROADMAP.md` 阶段七 | 未完成 | 子 Agent、多 Agent、浏览器/桌面自动化、智能路由等未见实现；按路线留到单 Agent 稳定后。 |

## 3. 仍需处理的边界

1. **命令隔离边界**：`agent/tools/commands.py` 的白名单、脚本预览和精简环境不构成 OS 沙箱。项目脚本仍能使用当前用户的文件及网络权限；若要扩大命令能力，先建立实际隔离需求与验收样本。
2. **热点模块职责**：`runtime/server.py` 和 `agent/middleware/events.py` 仍承载多类业务。只在实际修改相关功能时做局部提取，避免为文档目标做大规模重构。
3. **结果核验范围**：当前运行时核验针对指定 Markdown 报告；CSV 和其他成果尚依赖隔离评测或人工复核。按已出现的真实任务补最小客观核验，不把 `run.end` 当目标完成。

这些边界不要求整体重写。优先级与具体任务见 [DEVELOPMENT_PLAN.md](DEVELOPMENT_PLAN.md)。
