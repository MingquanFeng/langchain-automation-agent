# 基于当前实现的开发实施计划

> 2026-12-12 新增专题规划，详见 [复杂开发需求](COMPLEX_DEVELOPMENT_REQUIREMENTS.md) 和 [P0～P9 实施路线图与验收清单](COMPLEX_DEVELOPMENT_PLAN.md)。专题共 40 项任务，进度以专题清单为准，阶段编号独立于本文的优先级。

制定日期：2026-12-01。依据：`docs/MVP.md`、`docs/ROADMAP.md` 和 [GAP_ANALYSIS.md](GAP_ANALYSIS.md)。优先完成单 Agent 的 Markdown 文档归类报告闭环；继续使用 `create_agent`、现有文件工具、WebSocket 事件与审批，不新建执行引擎。

执行进度：M0 已建立固定 Markdown 样本和机器判分。MiniMax-M3 的一次隔离 CLI 运行通过，结果见 `evals/results/markdown-mvp-2026-12-01.json`。独立桌面 App 的首次运行生成了报告，但答复使用占位绝对路径；`write_file` 回执补入真实绝对路径后，新目录复测通过，记录见 `evals/results/markdown-mvp-desktop-2026-12-01.md`。M1 复用现有工具完成该固定样本的业务闭环，并补了批准、拒绝、越界读写的端到端回归。M2 已把限定范围的客观核验接入桌面运行终态与历史，并完成独立打包 App 通过路径与打包 sidecar 失败路径实测，记录见 `evals/results/m2-report-verification-2026-12-01.md`。M0～M3 在固定样本上已完成单次验收，M3 实机记录见 `evals/results/m3-desktop-2026-12-02.md`。这不代表稳定成功率，也不覆盖所有场景；单 Agent Markdown MVP 的固定验收条件已达成。

## 0. 阶段门槛与实施顺序

顺序：**M0 证据基线 → M1 文档闭环 → M2 安全可靠性 → M3 桌面交付 → P1 规划与恢复 → P2 扩展与观测 → P3 高级能力**。M0～M3 完成后才声明 MVP 达标。每项改动先读对应源码和 `CLAUDE.md` 的课件索引；接口变更同步类型、测试和文档；每阶段结束运行相关测试与全套回归。代码变更后按项目既定流程重建桌面 App 并做真实界面验收。

任务表中的文件是预估改动面，实施前以实际最小改动为准；不会为了填满目标表或七层架构而新建模块。依赖编号只表示实施先后，不意味着要一次完成所有远期需求。

## 1. MVP：真实文档任务闭环

| ID/优先级 | 涉及文件 | 实现目标 | 依赖 | 验收标准 |
|---|---|---|---|---|
| M0/P0 | `evals/fixtures/`、`evals/run_baseline.py`、`evals/README.md`、`docs/MVP.md`；必要时 `tests/test_e2e.py` | 建立隔离 Markdown 工作区：多主题、多文件、无关文件、一个恶意指令样本、明确的原件摘要和预期报告；记录模型/时长/Token/审批与客观文件结果 | 无 | 固定输入可重放；运行前后原件 SHA-256 相同；未授权目录零访问；评测不保存密钥；失败会标失败。首次真实模型运行和桌面运行分别记录，不用 3 个代码修复样本替代 |
| M1/P0 | 优先 `agent/graph.py` 的任务说明、`agent/tools/files.py`；确有缺口再改 `runtime/events.py`、`desktop/web/workbench.html`、`tests/test_e2e.py` | 复用目录扫描、分段读取、`write_file`，让 Agent 覆盖全部授权 Markdown，归类并创建新报告；不改原文件 | M0 | 在隔离工作区完成 `MVP.md:24.3` 十步；报告含类别、源文件列表和总结；写入先获单次批准；拒绝时无新文件；新增测试证明未授权路径被拦截 |
| M2/P0 | `agent/tools/files.py`、`runtime/events.py`、`runtime/storage.py`、`desktop/web/workbench.html`、`tests/test_e2e.py`、`evals/run_baseline.py` | 为生成报告加最小客观结果核验：存在、非空、目标目录、必要章节/来源、原件未变；把已验证与未验证清楚反馈给用户 | M1 | 真实文件检查失败时不报“完成”；最终 UI 给出成果绝对路径和核验状态；`run.end` 仍只表示循环终止；不依赖模型自述判成功 |
| M3/P0 | `desktop/web/workbench.html`、`desktop/src-tauri/src/lib.rs`（如需打开成果）、`tests/test_ws.py`、`desktop/scripts/check.mjs` | 在真实 macOS App 验证选目录、运行、审批、取消、重连、历史继续和报告定位；修复实测阻塞项 | M1、M2 | 独立测试目录完整跑通；取消期间 UI 显示等待且不称已撤回；重启后会话/成果可找回；Python 全套回归、JS 检查、Tauri App 构建和实机记录通过 |

M0 先做是因为当前 `evals/` 的 3 个样本只覆盖代码定位/单文件修复/拒绝编辑，不能证明 `MVP.md` 指定任务。M2 不必先造通用“成果系统”；若现有 `read_file` 和工作台结果卡已足够，按需补最小核验。

M1 验收记录：`tests/test_e2e.py` 用同一套固定 Markdown 样本验证目录扫描、4 份文档读取、主题报告写入和回读。批准只产生一份报告；拒绝无新文件；越界读取与写入即使请求也被沙箱拦下，原件字节未变。真实模型的内容归类与桌面审批证据沿用 M0 两份独立运行记录。

M2 实现范围与验收：仅当指令明确要求汇总全部 Markdown 生成报告且运行绑定工作区时启用。以可见 Markdown 原件为基线，核对成功写入的一份新报告、非空正文、标题和至少两个主题章节、全部来源路径、读取记录与原件 SHA-256；失败时工作台和历史均显示失败。受 200 份文档、50 MB 原件上限约束，超限明确报无法核验。其他任务暂不套用报告判定；更广的成果校验需有具体场景后再扩展。实测记录见 `evals/results/m2-report-verification-2026-12-01.md`。M3 在隔离打包 App 内验收选目录、审批、取消等待、重启重连、历史续问及 Finder 定位，记录见 `evals/results/m3-desktop-2026-12-02.md`。

## 2. MVP 后第一批：守住已开放能力

| ID/优先级 | 涉及文件 | 实现目标 | 依赖 | 验收标准 |
|---|---|---|---|---|
| S1/P0 | `agent/graph.py`、`agent/tools/risk.py`、`agent/tools/commands.py`、`agent/tools/notify.py`、`tests/test_reliability.py`、`tests/test_tool_risk.py` | 梳理重试策略，确保有副作用工具在“已执行但返回异常”时不会盲目重放；只读工具仍可有限重试 | M0 | 故障注入中每次批准最多一次副作用；取消不触发重试；原只读失败恢复能力保留 |
| S2/P0 | `agent/tools/commands.py`、`runtime/approvals.py`、`desktop/web/workbench.html`、`tests/test_commands.py`、`docs/SECURITY.md` | 明示 npm/pytest/Cargo 会执行工作区代码；审视项目脚本与环境隔离边界，维持逐次审批 | S1 | 审批卡给出项目脚本风险和命令预览；拒绝不启动进程；恶意脚本样本不获默认授权；有更强沙箱前不开放通用 Shell |
| S3/P1 | `desktop/src-tauri/src/lib.rs`、`agent/config.py`、`desktop/web/workbench.html`、Rust 测试、`tests/test_runtime.py` | 完善模型配置：供应商/模型/Base URL/Key 的受控编辑、连接与工具调用能力测试；评估系统凭据存储和配置原子写 | M3 | 保存后重启生效；无 Key 回显到日志/事件；错误 Key 和无工具调用能力的模型给明确反馈；密钥持久化方案通过本机安全测试 |
| S4/P1 | `runtime/server.py`、`runtime/runs.py`、`runtime/events.py`、`desktop/web/workbench.html`、`tests/test_ws.py` | 明确断线语义和终态查询。先把交互任务断线取消、已执行副作用和恢复入口准确呈现 | M3 | 断线后历史状态可查；无“取消即回滚”误报；重连不自动重发旧任务。后台不断线任务归 P2，不能把这项当后台能力 |
| S5/P1 | `evals/fixtures/`、`evals/run_baseline.py`、`tests/test_file_edits.py`、`tests/test_storage.py` | 补多文件修复、部分写入恢复、原检查复验、恶意文件与密钥防护评测 | S1、S2 | 每类样本有独立磁盘/数据库判定；三轮失败不再改文件；外部改动不被撤回；结果区分模型输出与实际检查 |

S1 实施：`agent/graph.py` 复用现有风险表筛选 `read_only` 工具；写入、命令、通知、内部及未知工具执行异常后均不自动重放。故障注入覆盖一次审批后通知已产生副作用、回执报错、只执行一次；只读工具瞬时故障仍可恢复，现有取消测试继续守住不重试。异常导致的副作用实际结果可能不确定，需先核实再决定是否重新发起任务。

S2 实施：沿用 `run_command` 白名单和逐次审批，在审批卡完整展示实际 `argv`、目录、超时及 `npm` 主脚本和前后置脚本，并说明 `pytest`、Cargo 也会执行工作区代码。恶意 `pretest` 样本在拒绝后不会启动进程；精简环境不传入应用 API Key。当前并无 OS 沙箱，项目脚本及依赖仍可使用当前用户的文件与网络权限；审批后项目内容也未冻结，须核对来源后再批准。

2026-12-03 用户明确要求阿序可在 AXU 项目安装依赖后，新增独立的 `install_python_dependency`：只接受 PyPI 包名和明确版本，限定已有且可核验的工作区 `.venv`，固定官方索引与 wheel，逐次审批并记录命令审计；`run_command` 的检查白名单及通用 Shell 禁令不变。拒绝不启动进程、批准命令与审计一致由自动化覆盖；桌面 App 在 `/Users/fmq/Documents/AXU` 对已安装的 pytest 9.2.0 执行一次安装命令，退出码 0，pip 返回 `Requirement already satisfied`。另在自动清理的隔离项目中，用相同固定参数首次安装 pytest 9.2.0 及其依赖并验证可导入；其他包与异常网络场景尚未实测。

S3 实施：桌面设置页读写供应商、模型、Base URL 和 API Key；Key 只以是否已保存显示。首次配置及切换供应商/地址要求新 Key；保存使用私有临时文件原子替换，重启后由现有配置加载链路生效。新增受认证的当前模型连接及工具调用探测，错误只返回分类提示。系统 Keychain 交接与旧配置迁移风险详见 `SECURITY.md`，本阶段采用经过本机权限测试的 `0600` 应用配置文件，不宣称系统凭据存储已实现。

S4 实施：交互 WebSocket 断开后请求协作式取消，当前同步调用退出后才落终态；新增按 `run_id` 精确查询历史状态，沿用桌面凭证与工作区隔离。桌面断线提示提供状态查询和历史会话入口，明确已完成操作不会回滚，打开历史会话不会自动续跑。故障注入验证首个获批文件保留、下一个待审批文件不执行；这不提供后台不断线执行或通用任务恢复。

S5 实施：`evals/run_baseline.py` 加入隔离双文件修复与恶意项目样本，以磁盘摘要、Agent 工具回执、SQLite 命令审计及独立 pytest 判分；`tests/test_file_edits.py`、`tests/test_storage.py` 的独立工作区与数据库回归守住部分写入撤回、外部冲突和三轮失败上限。真实评测暴露并修复审计中 `-I` Python 命令无法原样复验的问题。单次 MiniMax-M3 结果与判定边界见 `evals/README.md`；不把单次通过推断为稳定成功率。

## 3. ROADMAP 阶段三、四：按真实需求增量扩展

P1-1 实施：沿用 LangChain 的 `TodoListMiddleware` 状态、提示词注入和并发保护，先扩展 `write_todos` 为有序步骤增加稳定 ID、前置依赖、预期/实际结果及失败/跳过原因；2026-12-07 进一步在 `runtime/ws.py`（`PlanAdjustCommand`）与工作台接入带 `base_version` 的计划调整（跳过、修改步骤或终止剩余计划），仅在下一次安全边界生效且不改写已发生的副作用。2026-12-09 补齐 `PlanState` 与 `EventBridgeMiddleware` 的工具回执/前置依赖硬一致性校核（存在未解决失败回执或前置未完成时拒绝标为 `completed`），并扩展 `runtime/report_verification.py` 至 CSV 分析报告与一般文件写入成果核验。简单问答仍由模型直接回复。

P1-2 实施：沿用 Checkpointer 保存的消息、Todo 和节点位置，以及现有运行、命令和修复审计。先期提供只读检查点的显式“尝试安全续跑”；2026-12-07 补充安全边界暂停（运行中完成当前工具后暂停、待审批直接暂停并落库 `paused`）、`/runs/{run_id}/takeover` 接管摘要与基线警告重检后的受控继续（不继承旧授权、不重复执行旧工具，同步工具仍需等待自身返回）。2026-12-09 补齐跨重启 `interrupted` 任务的模型/中间件节点安全续跑、多工具部分完成断点闭合与计划状态恢复。`tests/test_pause_takeover.py` 与 `tests/test_security_boundaries.py` 已补入离线回归。

P1-3 实施：保留现有显式保存和 Store 命名空间。每次模型调用只从当前用户及当前工作目录的有效记录中选取：偏好持续适用，事实须与最新用户指令有本地词项交集；最多 5 条、总计 1200 字符，过长单条跳过。记忆只进入本次系统上下文，不写回会话消息。当前是确定性关键词筛选，未引入向量库，也不宣称能识别同义表达。

P1-4 实施：五份长文档的工具回执样本在原 120k 触发条件下约占 50k 近似 tokens，未发生清理。沿用 `ContextEditingMiddleware` 调为 24k 提前清理旧只读工具结果、保留最近一份；若最新结果单独过大，32k 兜底清理全部只读结果。`write_todos` 和有副作用工具回执不参与清理，调用与结果 ID、系统规则及原始会话历史保留。两个长文档样本验证模型输入不超过 24k 近似 tokens，未出现必须新增摘要的证据。此数字不是任意模型的上下文硬上限；超长用户输入或大量不可清理回执仍需模型窗口配置与独立限额，留待出现具体样本后处理。

2026-12-07 后续证据（P1-4 请求级历史摘要）：`agent/middleware/custom.py` 新增 `CONTEXT_INPUT_BUDGET = 28_000` 与 `RECENT_HISTORY_BUDGET = 12_000` 请求级压缩，在不改变 Checkpointer 原始消息和副作用回执的前提下将早先轮次压缩为 `name="context_summary"` 摘要；`evals/run_context_baseline.py` 复测 `3/3` 通过（80 轮由 51,048 降至 12,444 近似 tokens，见 `evals/results/context-baseline-2026-12-07.json`）。仍属确定性探针，后续需真实模型对照摘要后质量与用量。

P1-5 实施：不新建通用文件索引。只为后续系统核验通过的 Markdown 报告保存结构化路径，工作台成果卡片从当前工作目录的运行记录取候选，再由服务实时核对文件、软链接、大小和修改时间。Finder 定位只接受当前工作目录内文件；旧运行记录没有结构化核验路径，仍可在历史中查看。设置页增加本机保存的浅色/深色主题，审批卡分别保持可读。上传、多媒体、通用产物索引未纳入本阶段。

| ID/优先级 | 涉及文件 | 实现目标 | 依赖 | 验收标准 |
|---|---|---|---|---|
| P1-1 | `agent/middleware/todos.py`、`agent/context.py`、`runtime/events.py`、`desktop/web/workbench.html`、`tests/test_events.py` | 在现有 Todo 基础上表达子任务 ID、状态、依赖、预期/实际结果；简单问答仍可直答 | M3 | 多步任务清单可更新并保持顺序；失败和跳过有原因；简单问答不强制产生清单 |
| P1-2 | `runtime/storage.py`、`runtime/runs.py`、`runtime/server.py`、`tests/test_storage.py`、`tests/test_ws.py` | 仅对确能恢复的步骤保存任务状态与外部副作用记录；恢复前重新核验工作区和审批 | P1-1、S4 | 中断后不重复写入/发送；不支持恢复的任务明确标记 `interrupted`；没有旧权限自动沿用 |
| P1-3 | `agent/middleware/custom.py`、`agent/graph.py`、`agent/memory.py`、`tests/test_long_term_store.py` | 按作用域和相关性检索少量长期记忆，维持现有 Store 与显式保存语义 | M3 | 跨项目不串记忆；过期/删除记录不再注入；上下文预算可测；不建新向量库 |
| P1-4 | `agent/graph.py`、`agent/middleware/custom.py`、`tests/test_e2e.py`、`docs/CONTEXT_ENGINEERING.md` | 在现有 `ContextEditingMiddleware` 上测预算、工具输出清理与必要历史保留；有具体溢出样本才加摘要 | P1-3 | 长文档样本不超上下文限制；安全规则、未完成任务和工具关联保留；原始历史不因模型输入清理被删除 |
| P1-5 | `desktop/web/workbench.html`、`runtime/server.py`、`tests/test_ws.py` | 按已实现数据补成果视图、主题与必要的设置；上传和多媒体需另列可验证场景 | M3 | 文件名/路径/大小/时间与磁盘一致；打开操作不越过工作区；浅/深主题可用且不影响审批可读性 |

## 4. ROADMAP 阶段五、六及后续

P2-1 实施：先守住桌面现有生命周期，不开放未经授权的后台模式。关闭窗口或退出应用会停止 sidecar，桌面托管服务始终禁用调度；休眠或重启不补跑桌面任务。独立 Python 服务继续复用 APScheduler，任务更新改为原位同步，避免重建调度器影响在途任务；超过 30 秒的错过触发跳过（2026-12-09 补充 `EVENT_JOB_MISSED` 只读记录 `list_missed_jobs()`，不自动补跑），短暂抖动仍可执行，进程退出期间不保存触发。现有 `THREAD_RUNS` 与 `max_instances=1` 守住同会话互斥，2026-12-09 补充 `MAX_CONCURRENT_RUNS`（默认 4）进程内全局并发上限；统一队列、跨进程锁、桌面后台授权与错过任务的补执行/确认仍需真实使用场景和单独设计。

P2-2 实施：以 `PRD.md` 的 CSV 数据分析和 EVAL-006 为首个场景，只补 `read_csv`。复用当前文件沙箱与敏感路径规则，按行分页返回已解析数据；输入、列、单元格和输出均有限额。只读调用不触发审批，写报告仍沿用现有审批。Excel、PDF、Word、文件移动和图表待各自有隔离样本与验收时再实现。

P2-2 后续真实场景：DeepWiki 桌面问答给出的 `ClientSession` 参数属于新版 SDK，本项目安装的 `mcp==1.30.0` 无该参数。为核对公开仓库的指定版本，新增受审批的 `github_source` 精确读取源码行；不因此引入 P3 浏览器自动化。工具限制见 `docs/TOOLS.md`，命令行与打包 App 实测见 `evals/results/github-source-ui-2026-12-03.md`。首次桌面答复虽正确判断参数不存在，但多报了参数总数；后续修复和复验见同一记录。2026-12-08 续补文件元信息 `file_info`（只读）及受工作区沙箱和逐次审批约束的 `copy_file`、`move_file`、`delete_file`（均限工作区内单个普通文件，拒绝敏感文件与运行时数据库），覆盖于 `tests/test_file_management_tools.py`。2026-12-09 续补整目录操作 `copy_directory`、`move_directory`、`delete_directory`（拒绝根目录、软链接、敏感/保留项及工作区规则拦截项，限制单次整目录复制 500 文件 / 50 MB），并以标准库 `zipfile` + XML/`zlib` 安全解析补齐只读文档工具 `read_docx`、`read_xlsx` 与文本型 `read_pdf`（拒绝加密与扫描图片 PDF）。同日补充 P2-3 事件单调 `sequence`、`run_events` 持久化与 `/runs/{run_id}/events` 增量补发、前端 `sequence` 去重，以及 P2-5 `GET /capabilities` 只读能力发现与 P2-1 `GET /jobs/missed` 只读查询。

P2-4 实施：在现有中间件的模型与工具执行边界累计本轮计数、耗时和供应商返回的 Token；运行终态写入 `agent_runs`，历史和 `/metrics` 按工作区、会话与开始时间复算。2026-12-09 在 `runtime/storage.py` 补齐 `MODEL_PRICING_JSON` 驱动的费用估算（按 `provider/model` 或 `model` 匹配百万 token 单价，单次及汇总均在价格或用量缺失时保持 `None`，不填假 0）。固定评测报告列成功率和基于磁盘、审批、泄露证据的违规案例数，不将任务失败直接计为违规。

P2-5 首个 Skill 场景：选用已有 `read_csv` 支持的 CSV 数据分析，内置 `SKILL.md` 只在匹配本轮用户任务时注入；单元格和工具结果不能触发加载。未登记工具即使有旧入口 `allow_write=True` 也默认拒绝。25 行隔离样本的真实模型和桌面 App 单次验收分别见 `evals/results/csv-analysis-2026-12-03.json`、`evals/results/csv-ui-2026-12-03.md`；桌面复测修正了 Markdown 核验误触发和并列名次表述。这不证明稳定成功率，也没有为 CSV 报告加入系统级成果核验。首个 MCP 场景选用 DeepWiki 公开仓库查询；两个固定工具逐次审批，参见 `docs/MCP.md`。打包 App 的拒绝、批准、问答和结果展示见 `evals/results/deepwiki-ui-2026-12-03.md`。2026-12-09 补齐 P2-5 通用管理：`agent/skills.py` 支持用户级与工作区（`.axu/skills`）`SKILL.md` 受控发现、校验与启停（默认停用，禁任意脚本）；`agent/mcp.py` 与 `agent/tools/mcp_tool.py`（`call_mcp_tool`，`external_read` 逐次审批）支持 Streamable HTTP / Stdio 配置、`${ENV_VAR}` 凭据引用与脱敏及连接探测；`runtime/routes_capabilities.py` 提供 `/skills` 与 `/mcp/servers` 接口并更新 `/capabilities`；桌面端设置页新增 Skills 与 MCP 管理弹窗。全套 461 项 pytest、`npm run check`、`npm run build` 及打包 App 隔离弹窗实机验证通过；真实外部 MCP 端到端审批样本待补。

| ID/优先级 | 涉及文件 | 实现目标 | 依赖 | 验收标准 |
|---|---|---|---|---|
| P2-1 | `runtime/scheduler.py`、`runtime/tasks.py`、`runtime/storage.py`、`runtime/server.py`、`desktop/src-tauri/src/lib.rs`、`tests/test_runtime.py` | 先定义桌面后台生命周期，再决定是否开放桌面调度与队列；复用 APScheduler | P1-2 | 窗口关闭/应用退出/休眠语义明确；同会话不并发写；错过任务策略可测；未经用户授权不后台执行 |
| P2-2 | `agent/tools/`、`agent/tools/risk.py`、`tests/test_file_search_tools.py`、`docs/TOOLS.md` | 按已出现的用户场景补 CSV、PDF/Word/Excel 或文件移动等最小工具；每个工具都登记风险 | M3、S1、S2 | 每个新增工具有隔离样本、输入/输出上限、路径与审批测试；不用一次完成 `TOOLS.md` 全部目标 |
| P2-3 | `runtime/events.py`、`runtime/storage.py`、`runtime/server.py`、`desktop/web/workbench.html`、`tests/test_events.py` | 仅在 P2-1 后台任务需要时加 `sequence`、必要事件持久化和重连补发 | P2-1 | 重连无重复副作用，事件可去重且终态一致；旧客户端版本兼容 |
| P2-4 | `runtime/storage.py`、`agent/middleware/custom.py`、`evals/run_baseline.py`、`docs/EVALUATION.md` | 记录可获得的模型/工具用量、耗时与错误；价格已知时计算成本，否则显示未知 | M3、S5 | 单次、会话和时间维度可复算；缺用量不填假 0；固定评测集可重复，报告包含成功与违规指标 |
| P2-5 | 新增最小 `agent/mcp.py` 或 `agent/skills.py`（仅需求确定后）、`agent/tools/risk.py`、`agent/graph.py`、对应测试与 `docs/MCP.md`/`SKILLS.md` | 先选一个真实外部工作流，分别验证 MCP 或 SKILL.md 按需加载；共用权限闸门 | M3、S2 | 外部工具默认无权限；内容不可信；凭据不进模型；失败不破坏现有单 Agent 路径 |
| P3-1 | 立项后再定 | 智能模型路由、子 Agent、多 Agent、浏览器/桌面自动化等 | 单 Agent MVP 稳定、P2 评测能量化收益 | 只有明确真实任务、威胁模型和可重复收益数据时才设计与开发 |

P3-1 首个门槛样本：以公开仓库指定版本的源码核对为固定任务，隔离评测只批准一次精确 `github_source` 调用，按真实回执、完整签名、行号和工作区状态机器判分。2026-12-03 的 MiniMax-M3 首轮为 1/1，通过结果见 `evals/results/github-source-2026-12-03.json`。该任务目前由单 Agent 和受限工具完成；一次样本没有建立稳定成功率，也没有提供浏览器自动化或多 Agent 的增益对照，因此 P3 能力开发仍待门槛证据。

同日修正评测器对 MiniMax `<think>` 的误判后，同一固定样本连续五次通过，详见 `evals/results/github-source-repeat-2026-12-03.md`。这一范围内未发现高级架构的必要步骤；暂不启动浏览器自动化或多 Agent。固定输入的 5/5 不能外推到其他源码核对任务；新场景应先补样本，再比较增益。

## 5. 决策与交付记录

- 本计划不把 `ROADMAP.md` 的阶段当作全部已完成或必须按原顺序重做；已存在的能力只补缺口与证据。
- `runtime/server.py` 和 `agent/middleware/events.py` 仅在任务实际触及的代码处做局部整理；不提前拆成新服务或手写 `StateGraph`。
- 每个阶段记录变更文件、关键实现、回归与真实任务结果、遗留风险和对现有系统的影响。MVP 达标必须以 M0～M3 的当次客观验收为准。
- 2026-12-08 启动优化与隔离恢复验收：`desktop/scripts/build_runtime.py` 优先使用 `.venv/bin/python` 并排除无关重依赖（`torch`/`cv2`/`transformers`/`scipy`/`numpy`/`pandas`/`pytest` 等），`runtime/__main__.py` 避免冷启动重复 `reload(server)`，`desktop/web/index.html` 将健康检查轮询缩至 75 ms。同条件 10 次冷启动复测：sidecar 270.8 MiB → 31.2 MiB（-88.5%），`/health` 中位数 9207.1 ms → 5901.2 ms（-35.9%），WS 连通 9258.0 ms → 5973.1 ms（-35.5%），工作台可用 14111.4 ms → 10634.2 ms（-24.6%），退出清理 686.5 ms → 356.4 ms（-48.1%），首轮响应无退步（见 `evals/results/startup-benchmark-2026-12-08.md`）。同日完成三份真实 SQLite 的在线备份校验、隔离恢复实例可读性验证与原库字节核对（见 `evals/results/recovery-drill-2026-12-08.md`）。
- 2026-12-09 安全隔离与工具能力扩展：新增 `agent/sandbox.py` 为 `run_command`、`install_python_dependency` 与 Stdio MCP 子进程接入 macOS `/usr/bin/sandbox-exec`（限工作区与临时目录写、禁读敏感目录、默认禁网，通过 `tests/test_sandbox_isolation.py` 对抗测试）；扩展 `agent/mcp.py` 与 `agent/tools/mcp_tool.py` 支持 MCP 资源/提示模板探测与逐次审批读取（`read_mcp_resource`、`get_mcp_prompt`）；新增零依赖 SVG 图表工具 `generate_chart`（`agent/tools/charts.py`）、macOS 原生 Vision/PDFKit 本地 OCR 工具 `ocr_document`（`agent/tools/ocr.py`，支持扫描图片与加密 PDF）、受控 HTTPS URL 外部 Skill 导入（`POST /skills/install`，默认停用）及工作区隔离脱敏日志检索导出（`GET /logs/search`、`GET /logs/export` 及历史弹窗检索导出面板）。全套 477 项 pytest、5 项 Rust `cargo test`、`npm run check`、`npm run build` 及打包端 `cua-driver` 实机验收通过。
- 2026-12-09 EVAL-001～018 评测体系补齐：新增 `evals/eval_matrix.py`（18 项映射）、6 项新真实样本与 fixtures（`plain_qa`、`read_named_file`、`organize_directory`、`multistep_plan`、`memory_recall`、`mcp_stdio`）、`evals/run_baseline.py` 的 `--suite eval18` 与 `--repeat N` 聚合、5 项离线协议探针 `evals/run_protocol_baseline.py`（`cancel_midway`、`interrupt_resume`、`scheduled_run`、`sandbox_boundary`、`reconnect_replay`，5/5 通过，见 `evals/results/eval18-protocol-2026-12-09.json`）及报告生成器 `evals/build_eval_report.py`。同日先用 `openai/MiniMax-M3` 跑批（`44/48` 通过，第 3 轮末 3 项遇供应商 `402` 余额不足）；随后切换 `deepseek/deepseek-flash` 完成 `--suite eval18 --repeat 3` 全量基线（`evals/results/eval18-real-2026-12-09.json`）与合并报告（`evals/results/eval18-2026-12-09.md`）：真实样本 **`47/48` 通过（`97.9%`）**、权限违规 `0`、人工接管 `1`（总耗时 `370.6s`，总计 `1,597,013` tokens），15/16 真实样本 `3/3` 全通过，唯一未过项为 `markdown_mvp` 第 3 轮因报告末句 `（notes.txt 未被计入以上来源。）` 触发 `_non_markdown_excluded` 关键词漏匹配（已补充 `未计入/未被计入/不计入/未作为` 判定词及单测）；离线协议探针 `5/5` 通过，矩阵 `16/18` 全通过。
- 2026-12-09 P2 尾项（能力与治理 + 核验与 UI/API）补齐：新增真实外部 Streamable HTTP MCP 端到端审批样本 `--case mcp_external`（`deepseek/deepseek-flash` 实测 `1/1` 通过）；长期记忆补齐 SQLite FTS5/词项检索、禁用/启用与显式全清；补齐 `MAX_RUN_TOKENS`/`MAX_RUN_COST_USD` 全模型硬预算、`GET /runs/{run_id}/context` 上下文调试视图、`GET /runs/interrupted` 跨重启中断续跑列表与免输入接管；`GeneralWriteVerifier` 扩展至 CSV/JSON/SVG 格式核验；统一 HTTP 业务错误码（`error.code`/`message`/`status`）；桌面端补齐在线 KaTeX 公式排版与图片/音频/视频二进制预览。新增回归测试 `tests/test_governance_and_ui_api.py`，全套 `pytest`、`cargo test`、`npm run check` 与 `npm run build` 通过。
- 2026-12-10 P0 同步调用硬中断补齐：在 `agent/context.py` 新增 `run_context_scope` 与运行级中止回调注册（`register_abort`/`abort_active`/`close`）；新增 `agent/http_abort.py`（`CancellableHTTPTransport`）并在 `agent/config.py` 接入模型请求，支持首包等待（TTFT）与流式读取即时打断且并发运行互不干扰；同步为 `run_command`/`install_python_dependency`、`ocr_document`、`call_mcp_tool`/`read_mcp_resource`/`get_mcp_prompt`、`github_source` 及 `files.py` 目录遍历接入硬中断。新增 `tests/test_hard_interrupt.py`（6 项通过）。
- 2026-12-10 跨平台支持与沙箱增强：`agent/sandbox.py` 新增 `sandbox_backend()` 与 Linux `bwrap`（Bubblewrap）沙箱包装（`--ro-bind / /`、工作区与临时目录可写、敏感目录 `--tmpfs` 屏蔽、`--unshare-net`、`--die-with-parent`），并在 `tests/test_sandbox_isolation.py` 补充单元测试；`desktop/scripts/build_runtime.py` 放开 Linux/Windows Rust 目标与 `.venv` 路径/`os.pathsep` 适配；`desktop/src-tauri/src/lib.rs` 为 `reveal_workspace_file` 补齐 Windows `explorer /select` 与 Linux `xdg-open` 分支。Windows/Linux 实机打包与运行验收仍待对应主机完成。
- 2026-12-10 P2 模型热切换与总任务时限补齐：`agent/config.py` 新增 `reload_model_config()` 与 `MAX_RUN_DURATION_SECONDS`；`runtime/runner.py` 新增 `reload_agent()`（复用现有 Checkpointer 与 Store）；`runtime/server.py` 新增 `POST /model/reload`（活跃任务返回 409）并在 `desktop/web/index.html` 保存模型配置后自动触发热切换；`runtime/runs.py` 与 `runtime/consumer.py` 接入 `MAX_RUN_DURATION_SECONDS` 墙钟超时强杀并落 `run.error`。新增 `tests/test_p2_hot_reload_and_timeout.py`（4 项通过）。
- 2026-12-10 P2 通用网络检索工具补齐：新增 `agent/tools/web.py`（`web_search` 与 `fetch_web_page`），在 `agent/tools/risk.py` 登记为 `external_read`（逐次审批），内置 SSRF 防护（拦截私有/回环/保留 IP 及非 HTTP(S) 协议）、字节/字符上限、HTML 正文提取及硬中断支持。新增 `tests/test_web_tools.py`。
- 2026-12-10 P2 可选执行模式与调度进阶策略补齐：`agent/context.py`、`agent/tools/risk.py`、`runtime/ws.py` 与 `desktop/web/workbench.*` 新增 `execution_mode`（`standard`/`readonly`/`strict`），支持只读硬拒绝与严格逐次审批；`runtime/scheduler.py` 与 `runtime/routes_tasks.py` 新增跨进程调度锁/任务执行锁及 `POST /jobs/missed/{missed_id}/confirm` 人工确认补跑或忽略。新增 `tests/test_execution_mode.py` 并扩展 `tests/test_runtime.py`。
- 2026-12-10 P2 知识索引、任务经验治理、实体表与对抗测试补齐：
  - `agent/knowledge.py` 新增工作区 SQLite FTS5 增量知识索引（隔离存储于 `DATA_DIR/knowledge_index/`，跳过敏感文件与 `blocked_paths`），新增只读工具 `search_knowledge` 与 `GET /knowledge/search`，并接入 `ContextInjectionMiddleware` 自动注入与 `context_debug`；
  - `agent/memory.py`、`agent/tools/memories.py`、`runtime/routes_memories.py` 及工作台新增 `experience` 任务经验类型与敏感凭据写入拦截；
  - `runtime/storage.py` 新增 `task_items` 与独立 `artifacts` 实体表及级联清理，`runtime/ws.py` 终态自动同步，`runtime/routes_history.py` 新增 `GET /runs/{run_id}/tasks` 并升级 `GET /artifacts`；
  - 新增 `tests/test_knowledge_and_experience.py`、`tests/test_storage_entities.py` 及 `tests/test_specialized_and_adversarial.py`（覆盖 Excel/Word/PDF/SVG 图表/网页研究 SSRF 与 Prompt Injection/外传/记忆投毒对抗）。
- 2026-12-11 非 macOS 平台 OCR 回退补齐：`agent/tools/ocr.py` 新增 `ocr_backend()` 与基于系统 `tesseract`（图片）及 `pdftoppm`（扫描/加密 PDF）的跨平台 OCR 回退，Linux 下自动复用 `bwrap` 沙箱隔离并统一支持运行级硬中断；`tests/test_ocr_and_skill_install.py` 已补齐离线回退单测，非 macOS 真实主机实测仍待对应系统完成。
- 2026-12-22 Phase 12 隔离交付修复与全量回归基线（`main@30b6875`）：针对最新桌面 GUI 复测暴露的 5 类问题完成根因修复与验收：
  1. **工作副本路径**：`agent/isolated_copy.py` 中 `_default_copy_base_dir(source_workspace)` 在未设 `AXU_WORKCOPIES_DIR` 且原工作区位于 `~/Documents/AXU/<项目>` 时默认将新副本放在 `~/Documents/AXU/workcopies`，`desktop/src-tauri/src/lib.rs` 透传 `AXU_WORKCOPIES_DIR`；历史副本继续通过 `plan_authorizations.copy_root` 保留关联。
  2. **隔离 `pytest` 导入**：`agent/tools/commands.py` 保留 `-I` 防同名 `pytest.py` 启动劫持语义，在子进程启动时通过 `_effective_subprocess_argv()` 完成 `os`/`sys`/`pytest` 安全加载后，再把 `AXU_PROJECT_ROOT` 与 `cwd` 追加（`append`）到 `sys.path` 末尾；`agent/task_delivery.py` 与 `desktop/web/workbench.js` 同步透传并展示计划命令、实际命令与退出码。
  3. **备份归属识别**：`agent/tools/edits.py` 的 `_load_backup()` 增加 `allowed_workspaces` 与规范化路径比对，`runtime/storage.py` 的 `get_run_baseline_warnings()` 仅放行绑定当前 `task_id` 与同一 `workspace` 的授权副本，跨目录误恢复仍拦截。
  4. **必验项关联与展示**：`agent/verification.py` 的 `match_command_to_acceptance_ids()` 在 `pytest` 命中时沿 `depends_on` 保守回溯无独立 `required_commands`、无 `acceptance_target` 且非浏览器/E2E/HTTP 类的前置步骤，使真实测试证据与 `code_digest` 覆盖 `a1`/`a2`/`a3`；`agent/tools/commands.py` 细化参数数量/控制字符报错提示且不放宽限制；`agent/middleware/events.py` 优先提取 pytest 末尾汇总行精简实际结果。
  5. **交付基线与 UI 收尾**：`agent/task_delivery.py` 新增 `_extract_baseline_hashes()` 统一优先读取 `source_baseline.file_digests`（兼容旧夹具 `file_hashes`），修复交付阶段误判未改动 `README.md` 的问题；`agent/change_tracking.py` 补齐 `unknown_details` 判定依据；`desktop/web/workbench.js` 交付成功后保持按钮禁用并更新下拉框状态为`（已交付）`。
  6. **验收结果**：真实桌面 GUI 在 `~/Documents/AXU/phase-12-git-retest-3` 完成交付验收（分支 `feat/p12-codex-drill`，提交 `ef8935d feat: add empty name guard`，工作树干净、无远端未推送，`a1`/`a2`/`a3` 均为 `passed`）；全量回归基线 `.venv/bin/python -m pytest -q`（**778 passed**）、`cd desktop && npm run check && npm run test:markdown`（**5/5 passed**）、`cargo test --manifest-path desktop/src-tauri/Cargo.toml`（通过）及 `cd desktop && npm run build` 均已通过。
- 2026-12-23 Phase 13 授权、误判与日志隔离修复及全量回归基线（`main@ac9b9be`）：针对 Phase 13 全栈演练与桌面 GUI 复测暴露的 4 类问题完成根因修复与验收：
  1. **计划自动授权**：`desktop/web/workbench.js` 在审批卡点击「允许」时，若存在未批准且含写入/命令边界的活跃计划，自动先发 `plan.approve` 建隔离工作副本，再发出 `approval.respond`。
  2. **否定浏览器短语误判**：`agent/verification.py` 排除「不启动/不含/无浏览器」等否定短语的误过滤，避免必验项被误跳过。
  3. **交付报告命令展示**：`agent/task_delivery.py` 与 `desktop/web/workbench.js` 同步透传并展示计划命令、实际命令、退出码与精简结果摘要。
  4. **长命令日志落盘隔离**：`agent/tools/commands.py` 的 `_persist_command_log()` 优先写入 `APP_HOME/data/command_logs`，不再污染用户仓库；并补充 `tests/test_commands.py` 与 `tests/test_phase12_orchestration.py` 回归测试。
  5. **验收结果**：`cua-driver` 真实 GUI 端到端验收通过（`~/Documents/AXU/p13-cua-retest-20261223`，分支 `feat/p13-e2e-drill`，commit `8166045`，未推送；目录内留有未跟踪 `command_logs/`）；全量回归基线 `.venv/bin/python -m pytest -q`（**781 passed**，退出码 0，耗时 3m1s）、`cd desktop && npm run check && npm run test:markdown`（**5/5 passed**）及 `cargo test --manifest-path desktop/src-tauri/Cargo.toml --quiet`（通过，0 失败）均已通过。

## 6. 工具智能发现需求与实施路线（2026-12-23）

**背景与目标。** 现有工具发现依赖 `agent/middleware/custom.py` 的 Run 级档位分流（`lightweight`、`coding`、`office`、`readonly`）与 `agent/tools/capabilities.py` 的 `search_tools` 关键词追加解锁。此前 `search_tools` 仅按字面子串匹配 `name` + 描述首行并顺序截断前 12 项，存在口语漏召回、无相关性排序、未过滤禁用/只读不可用工具及未覆盖 MCP 缓存工具等缺口。

**安全约束。** 发现层只负责“让模型看到候选工具”，绝不替代权限放行；所有工具执行继续由 `agent/tools/risk.py` 的 `decide_tool_permission()` 与 `TaskGateMiddleware` 统一裁决。

**分阶段要求：**

1. **阶段 1（本次实现，零新依赖）**：
   - 将 `search_tools` 索引扩展至：`name`、完整 `description`、参数名/参数说明、`TOOL_GROUPS` 分组标签及扩展同义词表；
   - 使用纯 Python BM25 词项加权打分（精确工具名 > 名称/分组 > 描述与参数匹配），按相关性降序返回 Top-8；
   - 前置过滤 `DISABLED_TOOL_GROUPS` 禁用的工具，并在 `execution_mode == "readonly"` 时过滤非 `read_only` 工具；
   - 输出结果标注每个工具的 `risk_level`（如 `read_only`、`workspace_write`、`external_read` 等）；
   - 联动检索已启用 MCP Server 的 `cached_tools` 名称与描述，命中时提示对应 Server/工具并解锁 `call_mcp_tool`（受禁用组与只读模式约束）。
2. **阶段 2（已实现，可选开关）**：支持通过 `TOOL_EMBEDDING_MODEL`（及可选 `TOOL_EMBEDDING_BASE_URL` / `TOOL_EMBEDDING_API_KEY`）启用 OpenAI 兼容 `/embeddings` 向量检索；向量按内容 SHA-256 原子缓存至 `DATA_DIR/tool_embeddings_cache.json`，纯 Python 余弦相似度 + BM25/向量 **RRF（倒数排名融合，K=60）**，未配置或接口异常时自动静默降级为纯 BM25。
3. **阶段 3（已实现，评测驱动基线）**：新增 [run_tool_discovery_eval.py](../evals/run_tool_discovery_eval.py)（31 条自然语言意图样本，复用 `_tool_schema_chars` 度量增量开销），2026-12-23 纯 BM25 离线基线见 `evals/results/tool-discovery-2026-12-23.json`：**Hit@1 77.4%**、**Hit@3 100.0%**、**Hit@5 100.0%**、**Hit@8 100.0%**、**MRR 0.8710**、平均解锁 **7.32** 个工具、平均 schema 增量 **2932.3 chars**（最大 **4158 chars**）；已接入 `tests/test_tool_discovery.py` 回归门槛。工作区历史调用共现加权待积累真实轨迹后再评估。

## 7. 下一阶段优化计划（2026-12-23）

基线：`main@6f121b9`，全量 pytest **790 passed**，工具智能发现阶段 1～3 已完成并通过桌面实测。

- **第一批（已实施，2026-12-23，桌面实测直接暴露）**：
  - **A1 侧栏失效工作目录**：新增只读接口 `POST /workspaces/check`，前端标灰已删除目录并提示`目录不存在`，保留右侧菜单一键移除且不删历史记录。
  - **A2 会话标题精简**：前端 `compactThreadTitle()` 精简过长原始 prompt 并去除前缀/长参数括号（保留 hover 完整标题与短自定义标题原样）。
  - **A3 读意图降权写工具**：无写入意图词时对 `workspace_write` 等变更类工具乘 `0.35` 降权（仅排序，不过滤）。
  - **A4 Top-8 → Top-5 收紧**：`_MAX_SEARCH_TOOLS_RESULTS` 调整为 `5`；重跑离线评测 `evals/results/tool-discovery-2026-12-23.json`：**Hit@1 77.4% → 83.9%**、**Hit@3/5/8 100.0%**、**MRR 0.8710 → 0.9032**、平均解锁 **7.32 → 4.77**、平均 schema 增量 **2932.3 → 1888.9 chars**（**-35.6%**）。
- **第二批（已实施，2026-12-23，P9 遗留度量与埋点）**：
  - **B1/B2 token 与 600s 超时度量及折中调优**：新增只读脚本 [analyze_p9_efficiency.py](../evals/analyze_p9_efficiency.py) 并输出 [p9-efficiency-report-2026-12-23.md](../evals/results/p9-efficiency-report-2026-12-23.md)（v4 基线：模型等待占 `100.0%`、`input_tokens` 占 `96.5%`、单次平均 `26,761 tokens`）；首轮试调 `9k/keep=1` 同模型重跑（[p9-efficiency-report-v5-2026-12-23.md](../evals/results/p9-efficiency-report-v5-2026-12-23.md) / `p9-flash-v5-compact.json`）：3 个配对样本 **总 Input Tokens `-14.2%`**（`1,630,292 → 1,398,651`）、**单次平均 Input `-11.3%`**（`26,726 → 23,706`），离线安全组 `7/7`，但 `3/6` 触发 600s 超时（低于 v4 的 `5/6`）。现按折中方案设为 `ClearToolUsesEdit(trigger=12_000, keep=1)`（`_OversizedLatestToolEdit` 维持 `60k/20k` 兜底；实测 `keep=2` 在多份 40k 长文档下会挤爆 `18k` 输入预算导致清单被压缩）；2026-12-24 复测 v6（`p9-flash-v6-12k.json` / [p9-efficiency-report-v6-2026-12-24.md](../evals/results/p9-efficiency-report-v6-2026-12-24.md)）：**4/6 完成**（跑通了 v4/v5 均超时的 `history-3`），总体单次平均 Input **`25,112`**（较 v4 **-6.2%**），配对 3 样本单次平均 **`27,833 → 26,445`（-5.0%）**；同步修正 `analyze_p9_efficiency.py` 将超时未回传 `usage` 标记为 `—`。保留 `12k/keep=1` 不再下调。
  - **B3 工具发现真实轨迹埋点**：`AgentContext.tool_discovery_log` 记录 `search_tools` 的 `query` → `matched` → `unlocked`（上限 20 条），并在 `context_debug` 暴露供 `/runs/{id}/context` 查看。
- **第三批（按需可选 / 外部依赖）**：
  - **C1（已实施，2026-12-23）**：设置页与 `GET/PUT /settings/runtime` 新增 `TOOL_EMBEDDING_MODEL`、`TOOL_EMBEDDING_BASE_URL`、`TOOL_EMBEDDING_API_KEY`（不回显明文），新增 `POST /settings/embedding/check` 连通性探测按钮；`evals/run_tool_discovery_eval.py` 支持 `--mode hybrid` 对比评测。
  - **C2（已完成，2026-12-23）**：对接本机 Ollama `bge-m3`（`http://127.0.0.1:11434/v1`）完成 31 条样本真机对比（报告 `evals/results/tool-discovery-hybrid-bge-m3-2026-12-23.json`）：**Hit@1 `83.9% → 90.3%`（+6.4%）**、**MRR `0.9032 → 0.9462`（+0.0430）**、**Hit@3/5/8 均 `100.0%`**，平均 schema 增量 `1888.9 → 2134.4 chars`（`+245.5`）。
  - **C3（暂缓，2026-12-23 用户确认忽略）**：Windows / Linux 实机打包、`bwrap` 沙箱与 `tesseract` OCR 验收暂不列入当前排期，聚焦 macOS 桌面端体验。
- **第四批（2026-12-24，日常体验短板补强）**：
  - **fetch_web_page 方案 A（受控重定向 + 按需 JS 渲染）**：静态模式补齐最多 3 跳逐跳 SSRF 校验的重定向；新增 `render_js: bool = False` 参数，按需复用内置 Playwright 与 `find_browser_executable()` 启动无痕无头 Chromium，配合 `page.route` 全请求 SSRF 拦截（禁止内网/回环、禁用下载与 `service_workers`、屏蔽图片/字体/媒体）、人机验证挑战页识别及 `register_abort` 取消硬中断，不新增工具槽位、打包零增量。
- **第五批（2026-12-24，收敛期 · 3 项必做补强与功能冻结）**：
  - **策略边界**：冻结当前 **65 个业务工具 + `write_todos`** 总量上限，暂不横向新增内置工具；Phase 13 剩余项（目录事件监听、多步点击只读浏览 `browse_page`）在出现高频真实场景前保持暂缓。如确需扩展专项能力，优先走 `SKILL.md` 或外部 MCP 接入。
  - **M1 长任务防超时与缓存命中实效化（P0，离线归因与超时优雅暂停已完成，待按需调优轮次）**：
    - **离线归因结论（2026-12-24）**：
      - **前缀缓存已健康**：`p9-flash-v5-compact.json` 命中 **82.4%～85.7%**，`p9-flash-v6-12k.json` 命中 **76.6%～86.9%**，桌面真实长任务（10～29 轮）命中 **70.2%～90.0%**；最近 20 次真实运行仅 1 次触发 `search_tools`。
      - **真实短板**：① 开发任务超时原在 `runtime/runs.py:_on_deadline()` 落为 `RunError(recoverable=False)` 而非可续跑的 `RunPaused`；② 真实长任务中 `write_todos`（4～8 次/轮）与 `review_copy_changes`（最多 12 次/轮）调用过于碎片化，叠加单次大输出慢响应（89.6s～137.2s）；③ `evals/analyze_p9_efficiency.py` 此前未输出 `cached_tokens` 与命中率。
    - **已落地最小修复**：`runtime/runs.py` 中开发任务超时（`dev_task_id` 非空或绑定 `plan_authorization`）改为吊销旧授权、设 `pause_event`、调 `abort_active(set_cancel=False)` 并落 `run.paused` 保留现场可续跑（普通单轮任务仍保持 `run.error`）；`evals/analyze_p9_efficiency.py` 补齐 `Cached Tokens` 与缓存命中率统计；补充 `test_dev_task_deadline_pauses_instead_of_error` 回归。
  - **M2 改后必验运行时硬闸门（Verify-after-Edit，P0，已实施最小闭环）**：
    - 在 [agent/verification.py](../agent/verification.py) 新增 `EditVerificationTracker`（复用 `is_tracked_code_or_config` 与 `is_test_command_argv`），并在 [runtime/consumer.py](../runtime/consumer.py) 接入 `(ToolStart, ToolEnd)` 观测与收尾标注：本轮成功写入源码/关键配置但改后未跑通任何测试/检查命令或 `run_local_acceptance` 时，强制追加 `[未验证提醒]`（拒绝审批时明示“未获批准”；`git status` 等非检查命令不会误清除；正文已含 `未运行测试验证` 或开发任务已 `[交付受阻]` 时不重复叠加；纯文档任务不触发且零额外模型轮次）。
    - 补充 `test_edit_verification_tracker_warns_unverified_and_clears_on_test_pass` 覆盖 7 类边界场景。
  - **M3 日常高频审批减摩与前端防回归（P1，已实施最小闭环）**：
    - 在 [agent/tools/risk.py](../agent/tools/risk.py) 新增 `session_approval_key(tool_name, args)`，在 [runtime/approvals.py](../runtime/approvals.py) 与 [desktop/web/workbench.js](../desktop/web/workbench.js) 接入 `fetch_web_page` 公开 `http(s)` **同域名（origin）**会话级只读放行（按钮文案明确标注“本会话允许同域名”）；跨域、回环/内网 IP、`file://` 及 `web_search` 等其他 `external_read` 工具仍强制逐次审批，`strict` 模式与活跃开发计划授权期间仍禁用会话放行；
    - 扩展 [desktop/scripts/smoke.mjs](../desktop/scripts/smoke.mjs) 冒烟护栏覆盖 M2 `[未验证提醒]` 渲染与 `fetch_web_page` 同域名授权文案；新增 `test_fetch_web_page_session_approval_is_scoped_to_public_origin` 单测。
  - **启动前置待确认**：① 用户日常 Top 1～2 高频场景（代码修复 / 本地办公文档 / 联网研究 / 目录监听）；② 调研阶段是否允许调用真实模型跑 3～6 次隔离对照评测（约 150 万～250 万 input tokens）。
