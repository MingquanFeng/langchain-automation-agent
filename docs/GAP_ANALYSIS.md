# 需求与实现差距

状态复核日期：2026-12-22。原始 2026-12-01 审计快照保留在 [PROJECT_AUDIT.md](PROJECT_AUDIT.md)，后续实施与实测以 [PHASE6_13_PLAN.md](PHASE6_13_PLAN.md)、[NEXT_DEVELOPMENT_PLAN.md](NEXT_DEVELOPMENT_PLAN.md)、[DEVELOPMENT_PLAN.md](DEVELOPMENT_PLAN.md) 和 `evals/results/` 为准。Phase 6～12、macOS 开机启动、`CLAUDE.md` 拆分与前端冒烟测试（`desktop/scripts/smoke.mjs`）均已完成；“已完成”只表示本行明确的范围有代码和验收证据，“部分完成”表示已有可用子集，不能把后续目标算作交付。优先级按单 Agent 业务闭环排序，不等于必须立即开发。

## 1. MVP 必选项逐项对照

| MVP 功能 | 状态 | 当前代码证据与差距 | 优先级 |
|---|---|---|---|
| 桌面客户端 | 已完成（macOS MVP） | Tauri 打包 App 已实机验收文档任务、审批、取消等待、重连、历史续问及成果定位；`build_runtime.py` 与 `reveal_workspace_file` 已补齐 Windows/Linux 构建目标与文件定位分支，Windows/Linux 实机打包与验收未做 | P2 |
| 模型配置 | 已完成（含热切换） | 设置页可编辑供应商、模型、Base URL 和 API Key，并测试连接及工具调用能力；macOS 下 API Key 托管至 Keychain（旧 `.env` 自动迁移），保存后支持 `POST /model/reload` 空闲时热切换生效（有活跃任务时返回 409 并延后至重启生效） | — |
| 多轮对话、历史会话 | 已完成 | `agent/graph.py` Checkpointer；`runtime/server.py:/threads`、`/threads/messages`；工作台可恢复 | — |
| 工作目录管理 | 已完成（首版） | Rust 维护目录清单；`runtime/workspaces.py` 核验；`agent/workspace.py` 与 `/workspaces/rules` 支持工作区级禁止路径、只读路径与项目说明配置及拦截，设置页可编辑 | — |
| ReAct 工具调用 | 已完成 | `agent/graph.py:build_agent` 使用 `create_agent`，`ALL_TOOLS` 注册 | — |
| 基础文件工具 | 已完成（工作区文件与整目录） | `agent/tools/files.py` 已实现列举、搜索、读写、JSON、CSV、`file_info` 及受逐次审批的 `create_directory`、`copy_file`、`move_file`、`delete_file`、`copy_directory`、`move_directory`、`delete_directory`；PDF/Word/Excel/图表等专门格式仍归 P2 | — |
| 实时事件流、工具状态展示 | 已完成 | `runtime/events.py`、`consumer.py`、`server.py:/ws`、工作台工具卡 | — |
| 基础任务规划 | 已完成（可调整与硬校核） | `ObservableTodoListMiddleware`、`PlanAdjustCommand` 与工作台支持稳定 ID、依赖、预期/实际结果、失败/跳过原因及带 `base_version` 的计划调整；`PlanState` 与 `EventBridgeMiddleware` 已接入工具真实回执与前置依赖硬一致性校核 | — |
| 权限控制、危险操作审批 | 部分完成 | 风险登记、默认拒绝未知工具、逐次审批、写入类工具会话级同类授权（按连接/会话/工作区隔离，命令与外发仍逐次审批）、安全标量参数审批时微调、命令脚本预览、审批持久历史、macOS `sandbox-exec` 及 Linux `bwrap` 子进程隔离（`agent/sandbox.py`）已实现；Linux 实机与 Windows OS 沙箱未覆盖 | P1 |
| 任务取消、异常处理 | 已完成（同步硬中断） | `agent/context.py`、`agent/http_abort.py`、`agent/config.py`、`runtime/runs.py`、`runtime/consumer.py` 及命令/OCR/MCP/源码/文件工具已接入运行级中止回调与可中断 HTTP 传输，支持同步模型首包/流式读取与子进程工具即时打断；仅 `ModelRetryMiddleware` 退避睡眠与未走 `httpx` 的三方库不在此列 | — |
| SQLite 持久化 | 已完成 | Checkpointer、Store、`runtime/storage.py` 三库；目标实体表未全覆盖 | — |
| 基础结果校验 | 已完成（核心任务闭环） | 修复路径复跑原开发检查；`runtime/report_verification.py` 已覆盖指定“汇总全部 Markdown”报告、CSV 分析报告及一般文件/目录写入成果的磁盘与内容核验（纯问答不触发） | — |
| 基础运行日志 | 已完成 | `runtime/storage.py` 保存 run 状态、结果、错误；日志脱敏在 `runtime/redaction.py` | — |

**标准业务闭环**：`MVP.md:24.3` 的固定 Markdown 样本已分别通过真实模型 CLI 和打包 App 验收；原件摘要、来源覆盖、报告内容及路径有机器和磁盘证据，运行时也会核验这类报告。M0～M3 在该固定样本上的验收条件已达成；单次通过不代表任意文档任务的稳定成功率。证据见 `evals/results/markdown-mvp-2026-12-01.json`、`evals/results/m2-report-verification-2026-12-01.md` 和 `evals/results/m3-desktop-2026-12-02.md`。

## 2. 其余需求逐项对照

| 文档/需求组 | 状态 | 已有实现与剩余差距 |
|---|---|---|
| `PRD.md` 产品范围与个人场景 | 部分完成 | 文件与代码修复、CSV 分析已实测；Excel/Word/PDF/图表/网页研究隔离样本已补齐自动化测试（`tests/test_specialized_and_adversarial.py`），真实模型多轮稳定性待按需复测。企业多租户明确不在初期范围。 |
| `ARCHITECTURE.md` 分层与技术栈 | 部分完成 | Tauri/FastAPI/Agent/SQLite 主链与 macOS 打包实测可用，已完成 10 次冷启动分段测速优化（sidecar 31.2 MiB，`/health` 中位数 5.90s，WS 5.97s，工作台 10.63s，见 `startup-benchmark-2026-12-08.md`）与真实数据隔离恢复演练（`recovery-drill-2026-12-08.md`）；服务和事件中间件职责偏多，Windows/Linux 未验收 |
| `AGENT_RUNTIME.md` 循环、模型与执行模式 | 已完成（核心能力） | `create_agent`、限次、按风险重试、流式输出、模型连接及工具能力测试、模型配置热切换、`MAX_RUN_DURATION_SECONDS` 总任务时限、已知价格估算成本与可选执行模式（`standard`/`readonly`/`strict` 及工作台切换）已全部实现。 |
| `AGENT_RUNTIME.md` 规划、状态、结果校验 | 已完成（核心闭环） | Todo 有依赖及预期/实际结果、支持版本化计划调整、`write_todos` 与工具回执/前置依赖硬一致性校核，以及受控修复、Markdown 汇总、CSV 分析报告与一般文件写入成果核验。 |
| `AGENT_RUNTIME.md` 工作空间、人机协同 | 部分完成 | 热切换与隔离、细粒度工作区规则（禁止/只读路径与项目说明）、逐次审批、写入类工具会话级同类授权、标量参数审批微调、取消（含同步模型/工具硬中断）、安全边界暂停、`/runs/{run_id}/takeover` 接管摘要、基线校验后继续、只读与无未决工具模型节点自动续跑及多工具部分完成断点闭合已实现。 |
| `AGENT_RUNTIME.md` 调度与并发 | 已完成（锁与确认补跑） | APScheduler + SQLite `scheduled_tasks` 供独立服务，同会话互斥、进程内 `MAX_CONCURRENT_RUNS` 全局并发上限、跨进程调度锁与单任务执行锁（`scheduler.lock` / `locks/job-*.lock`）已实现；错过触发只记录不自动补跑，并支持 `POST /jobs/missed/{missed_id}/confirm` 人工确认补跑或忽略；2026-12-09 已补齐桌面端系统托盘、后台保活与定时调度显式授权。 |
| `CONTEXT_ENGINEERING.md` | 已完成（核心闭环） | 按用户指令注入少量相关记忆和 CSV Skill，24k/32k 清理旧只读工具结果并已接入 28k/12k 请求级确定性历史摘要（探针 3/3 通过，80 轮 51048→12444；`MiniMax-M3` 真实模型长会话对照 `context_compaction` 1/1 通过，见 `context-compaction-2026-12-08.json`）；已接入 `MAX_RUN_TOKENS`/`MAX_RUN_COST_USD` 全模型硬预算与 `GET /runs/{run_id}/context` 上下文调试视图（历史详情面板可查）；2026-12-10 已补齐工作区 SQLite FTS5 增量知识索引（`agent/knowledge.py`、`search_knowledge` 工具、`GET /knowledge/search` 与 `ContextInjectionMiddleware` 自动注入及预算统计）。 |
| `MEMORY.md` | 已完成（核心闭环） | Checkpointer、长期 Store、作用域隔离、CRUD、过期、修订及三库在线备份/隔离恢复演练已做；已补齐 SQLite FTS5/词项检索（`GET /memories?query=...`）、单条禁用/启用（`PATCH /memories/{id}/disabled`）与显式全清（`DELETE /memories?confirm=true`）及桌面端管理 UI；2026-12-10 已补齐 `experience` 任务经验记忆类型（含类型过滤与桌面 UI）及敏感凭据写入拦截。 |
| `TOOLS.md` | 部分完成 | `ALL_TOOLS` 与风险表覆盖现有工具，已补齐受控本地真实验收 `run_local_acceptance`（含声明式 `start_command`、`case="script"` 结构化 HTTP/Playwright 验收与 `.axu/acceptance.json`）、Node 按锁文件受控依赖安装（`npm ci` / `npm install --ignore-scripts` / `pnpm install --frozen-lockfile`）、Go 检查白名单（`go test`/`vet`/`build`）、`.axu-repro/` 沙箱复现脚本与计划审批驱动的大套件命令超时放宽（最高 1800s），以及 CSV、`.docx`（`read_docx` / `write_docx`）、`.xlsx`（`read_xlsx` / `write_xlsx`）、文本型 `.pdf`（`read_pdf`）、本地 OCR（`ocr_document`）、零依赖 SVG 图表生成（`generate_chart`）、指定版本 GitHub 源码读取、受逐次审批的通用网络检索与网页抓取（`web_search` / `fetch_web_page`）、`file_info` 与文件/目录管理工具，副作用工具异常后不自动重试；`GeneralWriteVerifier` 已支持 `.docx`/`.xlsx` zip 解压与回读核验；非 macOS 平台 OCR 真实主机实测待做。 |
| `MCP.md` | 部分完成 | DeepWiki Streamable HTTP 两个固定工具已实机验收；2026-12-09 已补齐受控 Streamable HTTP / Stdio 通用配置、`${ENV_VAR}` 凭据引用与脱敏、启停/探测（`/mcp/servers`）、Stdio 子进程 `sandbox-exec` 隔离、资源与提示模板探测/读取（`read_mcp_resource`、`get_mcp_prompt`）、统一逐次审批工具 `call_mcp_tool`（`external_read`）及桌面设置页管理 UI（本地桩与 Stdio 沙箱测试已验），并已补齐真实外部 Streamable HTTP MCP 端到端审批样本（`--case mcp_external`，`deepseek-flash` 实测 `1/1` 通过）。`github_source` 不是 MCP 工具。 |
| `SKILLS.md` | 部分完成 | 内置 CSV `SKILL.md` 已按本轮用户任务加载并经真实模型、桌面验收；2026-12-09 已补齐用户级（`APP_HOME/skills`）与工作区级（`.axu/skills`）`SKILL.md` 受控发现、格式/路径校验、默认停用与显式启停、创建/删除（`/skills`）、受控 HTTPS URL 外部导入（`POST /skills/install`，默认停用）及桌面设置页管理 UI，禁止任意脚本执行与工具结果注入。 |
| `SECURITY.md` | 部分完成 | 路径与敏感文件边界、逐次审批、loopback 鉴权、脱敏、macOS Keychain 托管模型与 MCP 密钥、macOS `sandbox-exec` 与 Linux `bwrap` 隔离（`run_command` / `install_python_dependency` / Stdio MCP 子进程限工作区与临时目录写、禁读敏感目录、默认禁网）、恶意项目样本（`adversarial_project` 与 `adversarial_injection` 均通过 `MiniMax-M3` 实测）与 `test_security_boundaries.py` / `test_sandbox_isolation.py` / `test_specialized_and_adversarial.py`（含 Prompt Injection、SSRF、外发审批、记忆投毒与知识索引敏感过滤）已做；Windows 无 OS 沙箱、Linux 实机未验。 |
| `EVENTS.md` 事件 | 已完成（序号与补发） | 运行、工具和审批事件可实时展示，断线交互任务会协作式取消并可查终态；WS 事件已按 `run_id` 分配单调 `sequence`，关键事件持久化至 `run_events` 表，支持 `GET /runs/{run_id}/events?after_sequence=...` 增量补发与前端去重；已新增 `model.fallback`（主模型重试耗尽后降级）与 `experience.suggestion`（任务经验草稿确认卡片）事件。 |
| `EVENTS.md` 可观测 | 部分完成 | `agent_runs` 保存模型配置及模型/工具调用汇总，`run_call_records` 保存逐次状态、耗时、错误类型与可得 Token，`approval_decisions` 保存审批决定；历史页与 `/runs/{run_id}/trace` 可按运行核对和导出，`/metrics` 可按工作区/会话/时间汇总。已支持通过 `MODEL_PRICING_JSON` 为已知单价的模型计算单次与汇总 `estimated_cost`，未配置价格或缺失用量保持未知；已补齐工作区隔离脱敏日志检索与导出（`GET /logs/search`、`GET /logs/export` 及历史弹窗检索导出面板）。 |
| `EVALUATION.md` | 部分完成 | 已有 Markdown、CSV、多文件修复、恶意项目及公开源码隔离样本，2026-12-09 已补齐 `EVAL-001～018` 映射矩阵（`evals/eval_matrix.py`）、6 项新真实样本与 5 项离线协议探针（`5/5` 通过，见 `evals/results/eval18-protocol-2026-12-09.json`），并完成 `deepseek/deepseek-flash` `--suite eval18 --repeat 3` 真实模型基线与合并报告（`evals/results/eval18-2026-12-09.md`）：真实样本 `47/48` 通过（`97.9%`，唯一未过项为 `markdown_mvp` 第 3 轮报告末句「未被计入」触发评测器关键词漏匹配，已修评测器）、权限违规 `0`、人工接管 `1`，矩阵 `16/18` 全通过；待按需复核或评估 P3 立项门槛。 |
| `UI.md` | 部分完成 | 对话、表格 Markdown、代码块语法高亮与复制、离线公式样式及在线 KaTeX 排版、工具卡、结构化 Todo、历史、上下文调试视图、记忆检索/禁用/全清、浅/深主题、模型设置、成果预览弹窗（Markdown/文本/JSON/CSV/Word/Excel/PDF 及图片/音频/视频二进制预览）、工作区文件选择与拖拽导入（`/workspace/upload`）、用户消息编辑重发、最后一条 AI 回复重新生成（`regenerate_of` + 副作用提醒）、图片粘贴/拖拽上传（`.axu/uploads/`，单张 <=5 MB、单轮 <=4 张）、会话重命名/置顶/FTS5 搜索、右侧用量统计面板与对话导出已做。 |
| `API.md` | 部分完成 | 已有运行状态、审批、逐次调用、`/runs/{run_id}/trace`、`/runs/{run_id}/context`、`/runs/{run_id}/events`、`/runs/{run_id}/takeover`、`/runs/interrupted`、`/metrics`、`/logs/search`、`/logs/export`、`/artifacts`、`/artifacts/preview`、`/workspace/upload`（支持 `.axu/uploads`）、`/threads/search`、`PATCH /threads/{thread_id}`、`/settings/runtime`、`/data/usage`、`/data/backup`、`/data/cleanup`、`/capabilities`、`/skills`、`/skills/install`、`/mcp/servers`、`/jobs/missed` 与 WebSocket 的 `pause`、`plan.adjust`、`run.resume` 及 `run.start` 的 `regenerate_of`/`attachments`；已接入统一 HTTP 业务错误码（`error.code`/`message`/`status` 并保留 `detail` 兼容）。 |
| `DATABASE.md` | 部分完成 | 三库、在线备份、运行/调度/命令/修复表、运行级用量、`run_call_records`、`approval_decisions`、`run_events`、`task_items`、`thread_meta`、`thread_search_fts`（FTS5）及独立 `artifacts` 表已做（含级联清理与 `/runs/{run_id}/tasks`、`/artifacts` 读写同步）。当前逐次模型/工具调用和审批由 `run_call_records` 与 `approval_decisions` 承载，不再列为缺失。 |
| `ROADMAP.md` 阶段一/二 | 部分完成 | macOS 单 Agent Markdown MVP 固定样本与桌面主链已验收；跨平台、通用成果及高级设置仍未覆盖。 |
| `ROADMAP.md` 阶段三/四 | 部分完成 | 结构化 Todo 与版本化计划调整、安全边界暂停与接管继续、只读安全续跑、相关记忆注入、旧工具结果清理与请求级历史摘要已做；通用跨重启中断续跑和真实模型长会话对照仍待补齐。 |
| `ROADMAP.md` 阶段五/六 | 部分完成 | 独立服务调度、受控检查、首个 MCP/Skill、运行级指标、逐次调用与审批追溯、多种真实评测已做；桌面后台、通用工具、经核实价格的成本计算和更完整评测仍缺。 |
| `ROADMAP.md` 阶段七 | 部分完成 | Phase 4 已落地可选 `FAST_MODEL_*` 双模型路由（未配置时回退主模型）、`explore_codebase` 只读探索子 Agent 与 `review_changes` 只读审查子 Agent；多 Agent 协作与后台长任务托管（Phase 5）仍待推进。 |

## 3. 仍需处理的边界

1. **命令隔离边界**：macOS 已通过 `agent/sandbox.py` 为 `run_command`、`install_python_dependency` 与 Stdio MCP 子进程接入 `/usr/bin/sandbox-exec`（限工作区与临时目录写、禁读敏感目录、默认禁网），Linux 已补齐 `bwrap`（Bubblewrap）参数构造与调度分支（待 Linux 实机验收）；Windows 或未安装 `bwrap` 的 Linux 环境仍降级为白名单、脚本预览和精简环境。
2. **热点模块职责**：`runtime/server.py` 和 `agent/middleware/events.py` 仍承载多类业务。只在实际修改相关功能时做局部提取，避免为文档目标做大规模重构。
3. **结果核验范围**：运行时 `GeneralWriteVerifier` 已扩展至 `.csv`、`.json`、`.svg`、`.docx`、`.xlsx` 等格式基础核验，复杂业务语义核验仍依赖隔离评测或人工复核。

这些边界不要求整体重写。优先级与具体任务见 [DEVELOPMENT_PLAN.md](DEVELOPMENT_PLAN.md)。
