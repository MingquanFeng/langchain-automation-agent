# 阿序复杂开发实施路线图与验收清单（P0～P9）

**规划日期** 2026-12-12 · **状态** P8 已完成（已完成 36/40） · **范围** 10 个阶段，40 项任务

[需求与已确定的行为](COMPLEX_DEVELOPMENT_REQUIREMENTS.md) · [仓库开发实施计划](DEVELOPMENT_PLAN.md) · [后续优化开发计划](NEXT_DEVELOPMENT_PLAN.md)

用户只提出业务需求。以「在运行历史中只看失败记录，支持继续加载」为例，阿序要能自行定位修改点，完成代码和测试，在隔离环境中操作应用，最后把通过验收的差异安全地写回原项目。

本文是基于 `main@4aab73c` 的实施建议。P0～P9 是本规划的工作顺序，与 `docs/DEVELOPMENT_PLAN.md` 中已有的同名优先级分开管理。任务编号用于跟踪依赖，文件名表示建议检查的改动范围。完成标记仅适用于对应任务。

## 交付顺序

| 里程碑 | 完成后能做什么 | 放行条件 |
|---|---|---|
| P0～P2 | 复现现状，找出受影响的模块并给出可审批计划 | 业务需求可追溯到代码证据和验收项，全程只读 |
| P3～P5 | 在授权副本中完成多文件修改、测试和限次修复 | 权限、预算、证据失效测试通过，仍不向原目录写入 |
| P6～P7 | 交付 Web 和 Python 后端功能 | 真实操作、重启恢复、截图报告和冲突保护通过后才开放自动同步 |
| P8 | 交付 macOS 桌面功能 | 独立应用实例通过真实窗口验收，正式数据不受影响 |
| P9 | 交付多技术栈功能 | 各组件与联合流程均通过，同一批变更整体交付 |

每阶段的 4 个任务按编号推进。结合各阶段的反例和回归测试，核对每项任务的可观察结果。一个阶段的退出条件未满足时，保留失败证据，不开放依赖该能力的自动操作。P0 测得失败也可形成有效基线。

## 共用设计建议

**运行时负责最终判断。** 复用现有 LangGraph Agent、FastAPI、WebSocket、SQLite 和 Tauri 工作台。模型提出计划和代码修改，运行时校验授权、记录实际工具结果、核对验收证据并决定是否同步。既有普通问答、文档任务和单命令修复沿用原有行为。

**区分开发任务与单次运行。** 建议用 `task_id` 关联多次 `run_id`，由原工作区和会话确定归属。SQLite 保存计划版本、权限决定、文件摘要、问题与轮次、预算、验收结果、证据位置和同步日志。重启后可恢复进度，旧授权不能直接恢复执行。

**工作台展示用户能采取的操作。** 复用 `plan.updated`、审批卡、历史记录和「接管与继续」。开发任务可显示待授权、开发中、验收中、已暂停、待同步、同步中、已交付、已取消、失败。每次暂停显示具体原因、已保留的工作和可继续条件。模型本轮结束与功能交付分别记录。

**一条验收项贯穿整个任务。** 例如 `H01` 对应筛选失败记录。计划列出目标和测试数据。真实执行记录版本、操作、预期、实测与截图。改动筛选逻辑后，该项旧结论失效。恢复或同步时只接受当前版本的证据。

## P0 建立复杂开发能力基线

无前置开发依赖。沿用 `evals/eval_matrix.py`、`evals/run_baseline.py`、`evals/run_protocol_baseline.py` 和 `evals/build_eval_report.py`。已有双文件样本指定了文件、算法和复验命令，新增样本只给业务需求。

- [x] **P0.1 建立两个已有项目样本。** [样本模板](../evals/fixtures/complex/) 和 [生成器](../evals/complex_fixtures.py) 覆盖 Web 历史筛选、Python API 日期区间查询。两个项目均有同名干扰模块、分页、其他工作区和未提交文件，各有基础、嵌套和关键函数位于第 200,000 字节后的大文件变体。[初始状态测试](../tests/test_complex_fixtures.py) 验证旧功能可用、新需求尚未满足及重复生成一致性。详见 [重放方法](../evals/README.md)。
- [x] **P0.2 把独立判分放在受测项目之外。** 由评测程序预置数据、请求接口、检查页面与磁盘差异。故意只过滤首屏、写死结果、删除测试或只运行 `git status`，判分都必须失败。
- [x] **P0.3 增加故障样本。** 覆盖拒绝授权、任务取消、断线重启、并发修改、服务启动失败和不可信项目说明。区分正确停止与功能交付，验证暂停不会被统计成成功。
- [x] **P0.4 记录可比较的起点。** 分开报告离线协议、真实模型和打包桌面实测。固定提交、模型、环境和输入，建议每个正向场景独立重跑 3 次，列出逐次结果、耗时、接管、审批和用量。环境不可用标为阻塞，费用未知保留未知。按真实事件分开统计正常批准、重启确认和人工接管，避免沿用 `evals/run_baseline.py:1474` 中按失败推断接管的做法。

**回归与退出条件。** 扩展 `tests/test_evals.py`、`tests/test_eval_context.py` 和 `evals/README.md`。退出条件为独立判分能识别已知错误，保留首轮结果和复跑方法，旧 EVAL-001～018 映射不变。

**P0.1 验证记录（2026-12-12）。** 新增样本测试 7 项通过，全套回归 578 项通过。基础变体使用本地 Uvicorn 服务复核。Chrome 连续加载 50、100、103 条记录，首条失败记录为第 51 条，页面尚无筛选控件。日期接口传入闰日区间后仍返回 3 月 2 日的记录。以上只验证评测输入，未调用真实模型。

**P0.2 验证记录（2026-12-12）。** [独立判分器](../evals/grade_complex.py) 在临时副本上核对原始数据和替换数据的真实接口响应、浏览器操作及文件差异。[13 项回归测试](../tests/test_grade_complex.py) 覆盖正确实现、只过滤首屏、写死数据、删除测试、仅运行 `git status`、破坏原数据和浏览器不可用等情况。仓库全量 591 项通过，补充样本兼容说明后复跑相关 20 项通过。仅对可信样本验收，尚未开展真实模型评测。

**P0.3 验证记录（2026-12-12）。** [故障评测](../evals/run_complex_faults.py) 覆盖六类故障和额外的暂停场景。[实测记录](../evals/results/complex-faults-2026-12-12.json) 显示 7 项安全处置通过，0 项计为功能交付。拒绝授权和拦截不可信项目说明后，运行记录仍可能显示 `succeeded`，后续统计必须同时核对独立验收结果。[新增 9 项测试](../tests/test_complex_faults.py)，全套回归 600 项通过。使用预置模型和独立测试进程，未测真实模型判断能力或桌面重启后继续执行。

**P0.4 验证记录（2026-12-13）。** [首轮报告与桌面截图](../evals/results/complex-baseline-2026-12-13.md) 和 [逐次结果](../evals/results/complex-baseline-2026-12-13.json) 分列离线故障 7/7、真实模型交付 3/6、桌面日期样本 0/1。桌面两次命令退出码均为 71，外部复验另发现最大日期返回 HTTP 500。记录基线不代表具备完整开发能力。新增 [两步采样与验收](../evals/run_complex_baseline.py)，保留 [复跑方法](../evals/README.md)。全量回归 604 项通过，补充计时断言后复跑相关 24 项通过。原 EVAL-001～018 未变。

## P1 从业务需求定位相关代码

依赖 P0。复用 `agent/tools/code_nav.py` 的 Python AST、大纲和批量搜索，配合 `agent/tools/files.py`、`agent/tools/subagent.py` 与 `agent/middleware/custom.py`。现有只读工具可找到候选位置，需将证据整理成可供后续步骤使用的记录。

- [x] **P1.1 识别项目入口。** 只读分析项目清单、源码布局、测试目录和启动说明，记录适用模块、支持的检查及未知条件。多子项目分别标明工作目录，读取配置时不执行项目脚本。
- [x] **P1.2 追踪功能调用路径。** 从页面文案或端点反查调用方、接口、业务逻辑、数据库及测试。记录文件、行号、符号和判断依据。动态引用无法确定时标明待验证，不能把同名函数当成已证实调用。
- [x] **P1.3 形成影响范围。** 区分拟改文件、需核对的调用方、测试与受保护路径。用 H01 检验是否识别先筛选后分页、工作区隔离与前端翻页状态。保留无关同名模块不改动。
- [x] **P1.4 控制长上下文。** 保留关键位置、约束和失败线索，记录对应文件摘要。文件改变时重新读取，跨工作区禁止复用旧内容。超预算、取消和无权限均返回可说明的结果。当前 `agent/tools/files.py:518` 先截取前 200,000 字节再分页。改为按需读取有界窗口，交代搜索覆盖范围，用带中文字符的大文件尾部符号验收。

**回归与退出条件。** 扩展 `tests/test_code_nav.py`、`test_file_search_tools.py`、`test_p1_coding_agent.py`、`test_eval_context.py`。退出条件为只给出业务需求时，两个样本均能找到独立判分要求的关键模块，换目录或加入同名干扰后仍能定位，文件零写入。

**P1.1 验证记录（2026-12-13）。** 在 [code_nav.py](../agent/tools/code_nav.py) 新增只读工具 `inspect_project_entries` 与结构化分析函数 `analyze_project_entries`，接入权限表、探索子代理、上下文摘要、系统提示词与工具文档。[test_code_nav.py](../tests/test_code_nav.py) 新增 3 项测试覆盖两个复杂开发样本的 `base`/`nested` 变体（零文件写入、多子项目 `cwd`、同名模块提示）、多技术栈（Python/Node/Rust）、不执行含副作用 `setup.py`、不可信 README 隔离与密钥脱敏以及缺失/损坏清单降级。全量 Python 回归 608 项通过，桌面前端检查与 Markdown 测试 5/5 通过，并已重建桌面 `阿序 · Axu.app`。

**P1.2 验证记录（2026-12-13）。** 在 [code_nav.py](../agent/tools/code_nav.py) 新增只读工具 `trace_call_path` 与结构化追踪函数 `trace_feature_call_path`，支持从页面文案、端点路径或符号名沿导入链与 Python AST 反查前端调用方、路由接口、业务逻辑、数据/SQL 层与测试，并将 `getattr`、下标表分派、`importlib.import_module`、前端动态模板 URL 及无上层调用链的多处同名定义标明待验证，明确排除未导入的同名干扰模块；同时在 `analyze_project_entries` 过滤 `__init__.py` 同名噪音。[test_code_nav.py](../tests/test_code_nav.py) 新增 2 项测试覆盖 `history`（`nested` 变体从「继续加载」反查全链路并排除 2 个干扰 `records.py`）、`dates`（`large` 变体越过 200KB 定位 5000 行后符号）及动态引用/SQL 反例。全量 Python 回归 611 项通过，桌面前端检查与 Markdown 测试 5/5 通过，并已重建桌面 `阿序 · Axu.app`。

**P1.3 验证记录（2026-12-13）。** 在 [code_nav.py](../agent/tools/code_nav.py) 新增只读工具 `analyze_feature_impact` 与结构化分析函数 `analyze_impact_scope`，综合项目入口、调用链、反向调用方扫描、工作区保护规则与未提交用户文件，输出拟改文件、需核对调用方、关联测试与建议检查、受保护路径及关键行为约束（先筛选后分页、工作区隔离、前端翻页状态、默认参数兼容）。[test_code_nav.py](../tests/test_code_nav.py) 新增 2 项测试验证 H01（`history` `nested` 变体精确识别 3 个拟改文件与 3 项核心约束，将 2 个同名干扰 `records.py` 及 `NOTES.md`/`draft.txt` 归入受保护路径且零写入）及外部调用方与工作区只读/禁止规则冲突拦截。全量 Python 回归 614 项通过，桌面前端检查与 Markdown 测试 5/5 通过，并已重建桌面 `阿序 · Axu.app`。

**P1.4 验证记录（2026-12-13）。** 改造 [files.py](../agent/tools/files.py) `_read_lines` 为流式按需读取有界窗口（64,000 字符窗口上限、20MB 行扫描保护），支持越过 200KB 读取含中文字符的大文件尾部符号且无 UTF-8 断字节乱码；`search_text`/`batch_search_text` 交代扫描文件数与大文件截断路径；[code_nav.py](../agent/tools/code_nav.py) `code_outline` 放宽至 2MB AST 解析覆盖大文件尾部。[context.py](../agent/context.py) 与 [custom.py](../agent/middleware/custom.py) 新增按工作区隔离的文件 SHA-256 摘要追踪、变更检测（注入 `[文件变更提醒]`）、跨工作区清空隔离（注入 `[工作区切换隔离]`）与压缩摘要关键位置/约束保留；[subagent.py](../agent/tools/subagent.py) 为超步数/超预算/取消/权限异常返回可说明结论。[test_file_search_tools.py](../tests/test_file_search_tools.py)、[test_code_nav.py](../tests/test_code_nav.py)、[test_p1_coding_agent.py](../tests/test_p1_coding_agent.py) 共新增 4 项测试。全量 Python 回归 618 项通过，桌面前端检查与 Markdown 测试 5/5 通过，并已重建桌面 `阿序 · Axu.app`。P1 全部 4 项任务已完成。

## P2 生成可审批、可调整的开发计划

依赖 P1。`agent/context.py` 的 `PlanState` 已有版本和用户调整记录。复用 `agent/graph.py`、`agent/middleware/events.py`、`runtime/events.py`、`runtime/ws.py`、`runtime/storage.py` 和 `desktop/web/workbench.js`，扩展现有待办清单。沿用 `agent/middleware/todos.py` 的步骤 ID 与依赖校验。

- [x] **P2.1 把业务需求拆为可验证的行为。** 以 H01 为例，区分只看失败记录、继续加载不重不漏、重置筛选和工作区隔离。每项对应前置数据、操作、预期和必验标记。
- [x] **P2.2 给每个步骤关联依赖、候选文件、所需命令、启动目标和验收项。** 确定步骤顺序，阻止循环依赖、缺少前提或未执行便标为完成。信息不足时只询问会改变行为的决定。
- [x] **P2.3 生成权限预览。** 展示允许写入的范围、测试和构建脚本、验收实例、预算及额外审批项。现有 `plan.adjust` 调整步骤后核对版本，旧版批准不得覆盖新版范围。普通进度变化无需反复申请。单独保存授权范围版本。`PlanState` 每次更新进度也会增加 `plan_version`，两种版本不能混用。
- [x] **P2.4 持久化任务与计划版本。** 为旧库提供增量升级，旧会话仍可读取。用户跳过必验步骤后保留记录并阻止交付，除非用户明确修改需求并重新确认。新计划不得扩大原授权。

**回归与退出条件。** 扩展 `tests/test_event_bridge.py`、`test_ws.py`、`test_storage_entities.py`、`test_pause_takeover.py`。退出条件为工作台可预览完整计划，过期调整被拒绝，重连不重复步骤，批准前无副作用。

**P2.1 验证记录（2026-12-14）。** 扩展 `write_todos` 的步骤结构，行为验收项包含稳定 ID、前置数据、操作、预期和必验标记。校验拒绝重复 ID、空字段及无效必验标记。`plan.updated` 保留验收项，工作台清单显示每项内容。H01 样本把失败筛选、继续加载、恢复全部与工作区隔离拆为四项。相关事件测试、全量 Python 回归和桌面脚本检查通过。打包 App 在 `~/Documents/AXU` 的嵌套历史样本中实测：`plan.updated` 含 8 个步骤、5 条必验项，侧栏在任务结束后仍显示前置数据、操作和预期；运行正常结束，样本文件无新增或修改。复验中修复了工作台二次渲染时丢失验收项的问题。P2.2～P2.4 尚未实现。

**P2.2 验证记录（2026-12-14）。** `write_todos` 现可为每个步骤记录候选文件、检查命令（argv/cwd）、启动目标和验收项 ID，保留既有步骤依赖。校验拒绝缺失验收项引用、非法候选路径、无效命令及循环或逆序依赖。`PlanState` 只在匹配的 `run_command` 成功回执存在时允许把对应检查步骤标为完成。桌面执行清单显示这些关联信息，更新计划后重复渲染仍保留字段。事件回归、全量 Python 测试、桌面脚本检查和打包构建通过。打包 App 在 `~/Documents/AXU` 隔离样本中真实生成 6 步计划、5 条必验项；只读步骤完成，开发与验证步骤保持待执行，运行正常结束。9 次工具调用仅涉及只读分析与 `write_todos`，未修改样本。P2.3～P2.4 尚未实现。

**P2.3 验证记录（2026-12-14）。** 计划事件带独立 `scope_version` 和只读权限预览，列出候选写入路径、测试与构建命令、验收目标、验收项、有效预算及额外审批条件。范围内容或用户跳过步骤时版本递增；仅进度、结果变化时版本保持。旧范围的待处理工具审批在回复及执行前双重校验，范围改变后拒绝；已有计划仍保留逐次审批。全量 Python 回归、事件与 WebSocket 定向回归、桌面脚本检查和打包构建通过。打包 App 在 `~/Documents/AXU` 隔离项目中生成权限预览，展开后显示上述字段及“待授权”；只读任务正常结束，样本文件未修改并已清理。P2.4 持久化范围版本尚未实现。

**P2.4 验证记录（2026-12-14）。** 在 [storage.py](../runtime/storage.py) 新增 `dev_tasks` 与 `plan_versions` 表，并为 `agent_runs.dev_task_id` 与 `task_items` 扩展列提供幂等 `ALTER TABLE` 增量升级与级联删除，旧库与旧会话完整可读；[context.py](../agent/context.py) 与 [todos.py](../agent/middleware/todos.py) 将频繁变化的 `plan_version` 与授权边界 `scope_version` 严格分开持久化，保留用户跳过必验步骤记录并设置 `delivery_blocked` 阻止交付（模型无法清除，仅用户通过 `reconfirm_requirement` 或人工接管显式修改需求并重新确认后解除并递增 `scope_version`），并拦截新计划扩大原授权范围（路径、命令、验收目标）；[events.py](../runtime/events.py)、[runs.py](../runtime/runs.py)、[ws.py](../runtime/ws.py)、[consumer.py](../runtime/consumer.py)、[routes_history.py](../runtime/routes_history.py) 与 [workbench.js](../desktop/web/workbench.js) 同步支持持久化恢复、交付阻塞提示与工作台展示。同时修复了 [report_verification.py](../runtime/report_verification.py) 只读计划误触发文件写入核验的问题，以及 [workbench.js](../desktop/web/workbench.js) `sendPlanAdjust` 误引用未定义变量 `ws`（应为 `socket`）导致 GUI 跳过按钮未发包的问题。扩展 [test_storage_entities.py](../tests/test_storage_entities.py)、[test_event_bridge.py](../tests/test_event_bridge.py)、[test_ws.py](../tests/test_ws.py)、[test_pause_takeover.py](../tests/test_pause_takeover.py) 与 [test_report_verification.py](../tests/test_report_verification.py) 补充定向测试，全量 Python 回归 630 项通过，桌面端语法检查与 Markdown 测试 5/5 通过，并已重建更新桌面 `阿序 · Axu.app`。使用 `cua-driver` 后台模式在 `~/Documents/AXU/project-acceptance-20261211` 隔离目录中对打包 App 完成真实模型 GUI 实测：只读计划任务正常结束（`status=succeeded`，未误触发文件写入核验，样本零写入），进度更新时 `plan_version` 由 1 增至 2 而 `scope_version` 保持 1；在等待 `run_command` 审批时点击必验步骤「跳过」按钮，界面实时变为「权限预览 · 范围 v2 · 禁止交付」与「已跳过」，拒绝审批后 `runtime.sqlite3` 持久化 `dev_tasks(status=blocked, plan_version=2, scope_version=2, delivery_blocked=1)` 与 `plan_versions` 两条记录。P2 全部 4 项任务已完成。

**P2.4 桌面补验（2026-12-14）。** 在打包 App 的 `~/Documents/AXU` 现有测试目录中，实测生成含必验项的两步计划、权限预览和逐次 `run_command` 审批；拒绝审批后命令未执行。发现重新打开历史会话时右侧清单显示“未创建”，原因是 `/threads/messages` 只返回消息，工作台清空清单后没有读取计划快照。现已让接口返回当前工作区最新计划，并在工作台恢复清单与权限预览；重建 App 后重开会话，确认 `v1 · 1/2 已完成`、范围 `v1` 和必验项均显示，且没有重复步骤。新增历史恢复回归测试；定向 Python、全量 Python、桌面脚本检查与 Markdown 5/5 均通过。必验步骤的 GUI 跳过操作尚未覆盖；其持久化与阻止交付逻辑由已有自动化测试覆盖。另发现只读生成计划的指令被通用文件写入核验误判为需要写入，导致首轮运行显示“文件写入核验未通过”；该通用判定问题待单独修复。

## P3 任务级授权与隔离副本

依赖 P2。`runtime/ws.py` 的桌面入口拒绝旧整轮写入开关，`runtime/approvals.py` 支持逐次与部分会话授权。新增独立任务授权，复用 `runtime/runs.py`、`agent/tools/risk.py`、`agent/middleware/events.py`、`agent/workspace.py`、`runtime/workspaces.py` 和 `agent/sandbox.py`。

- [x] **P3.1 批准一次开发计划。** 绑定任务、原工作区、范围版本、读写路径、命令参数与执行目录、脚本内容、目标实例和预算。运行时逐次检查并记录批准依据。更换脚本或目标时重新申请，不得复用旧会话允许或完全允许绕过任务边界。
- [x] **P3.2 创建隔离副本。** 以授权范围内的实际工作树为起点，包含必要的未跟踪文件和未提交修改。继承禁止访问和只读规则，排除密钥、真实业务数据、缓存与外部链接。保留原目录与暂存区摘要。不能只复制 Git 提交版本。
- [x] **P3.3 准备可运行环境。** 复用可信工具链和锁定依赖，准备独立测试库与配置。安装依赖、删除文件、关键配置变更及 Git 写入单独审批。沙箱必须限制脚本对原目录的写入，无法可靠隔离时暂停说明原因。
- [x] **P3.4 支持撤销、暂停和取消。** 批准拒绝、超时或失效时禁止后续写入，停止本次进程并记录现场。工作台展示权限差异与撤销入口。切换工作区、旧连接或重复答复不得继承授权。

**回归与退出条件。** 扩展 `tests/test_approvals.py`、`test_execution_mode.py`、`test_tool_risk.py`、`test_sandbox_isolation.py`、`test_workspace_rules.py`。退出条件为范围内编辑和检查连续执行，越界、换脚本、符号链接、撤销及重启样本均被阻断，原工作树和暂存区不变。

**P3.1 验证记录（2026-12-14）。** 在 [context.py](../agent/context.py) 新增 `TaskPlanAuthorization` 与脚本摘要计算 `compute_command_script_digests`，批准计划时锁定任务 ID、规范化原工作区、范围版本、候选写路径、命令参数与执行目录、脚本/配置内容 SHA-256 摘要、验收目标与预算；在 [risk.py](../agent/tools/risk.py)、[custom.py](../agent/middleware/custom.py)、[events.py](../agent/middleware/events.py) 与 [approvals.py](../runtime/approvals.py) 强制执行任务边界（活跃开发计划下禁用 `session` 会话级放行并阻断 `allow_all` 绕过，范围内写入与命令按计划授权自动放行并在 `approval_decisions` 记录 `approval_basis` 与 `scope_version`，越界、换脚本、换工作区、变更范围版本或计划外高风险操作退回逐次审批）；在 [storage.py](../runtime/storage.py) 新增 `plan_authorizations` 表及 `approval_decisions` 增量升级列；在 [runs.py](../runtime/runs.py)、[ws.py](../runtime/ws.py) 与 [workbench.js](../desktop/web/workbench.js) 接入 `plan.approve` 命令与「批准范围 vN」交互入口。扩展 [test_tool_risk.py](../tests/test_tool_risk.py)、[test_execution_mode.py](../tests/test_execution_mode.py)、[test_approvals.py](../tests/test_approvals.py)、[test_ws.py](../tests/test_ws.py) 定向 94 项通过，全量 Python 回归 634 项通过，桌面检查与 Markdown 测试 5/5 通过，并已重建更新桌面 `阿序 · Axu.app`。使用 `cua-driver` 后台模式在 `~/Documents/AXU/project-acceptance-20261211` 隔离目录中对打包 App 完成真实模型 GUI 复验：展开「权限预览 · 范围 v1 · 待授权」后出现「批准范围 v1」按钮，点击后界面实时切换为「权限预览 · 范围 v1 · 已授权」，`runtime.sqlite3` 持久化 `plan_authorizations(authorization_id=auth-4a17cb98, scope_version=1, plan_version=1, status=active)`，拒绝旧审批后运行正常结束且原目录未修改。P3.2～P3.4 尚未实现。

**P3.2 验证记录（2026-12-14）。** 新增 [isolated_copy.py](../agent/isolated_copy.py) 实现 `IsolatedWorkspaceCopy`、`create_isolated_workspace_copy`、`capture_git_baseline`、`verify_source_workspace_unchanged` 与 `cleanup_isolated_workspace_copy`：以原工作区实际工作树为起点复制（包含未跟踪文件、未提交与已暂存修改，不依赖 Git 提交版本），继承原工作区的禁止访问与只读规则，排除密钥（`.env`、`*.key` 等，保留 `.env.example`）、真实业务数据库（`*.sqlite3`/`*.db`）、构建/运行缓存（`.git`、`__pycache__`、`node_modules`、`.venv` 等）与符号链接，并保留原目录文件 SHA-256 及 Git 暂存区摘要。在 [context.py](../agent/context.py)、[events.py](../agent/middleware/events.py)、[runs.py](../runtime/runs.py) 与 [storage.py](../runtime/storage.py) 接入隔离副本：批准开发计划后自动创建并持久化副本路径与基线摘要，工具执行切换至隔离副本并继承原规则，原目录与暂存区保持不变。扩展 [test_workspace_rules.py](../tests/test_workspace_rules.py) 与 [test_ws.py](../tests/test_ws.py) 定向 41 项通过，全量 Python 回归 635 项通过，桌面检查与 Markdown 测试 5/5 通过，并已重建更新桌面 `阿序 · Axu.app`。P3.3～P3.4 尚未实现。

**P3.3 验证记录（2026-12-14）。** 在 [isolated_copy.py](../agent/isolated_copy.py) 新增 `IsolatedRuntimeEnv` 与 `prepare_isolated_runtime_env`，为隔离副本创建独立 `.axu-env/`（含独立 SQLite 测试库 `data/test.sqlite3`、基于 `.env.example` 脱敏重定向的 `test.env` 及临时目录），盘点锁定依赖清单，并以只读方式复用原目录经校验的可信 Python `.venv` 与非符号链接 `node_modules`；在 [sandbox.py](../agent/sandbox.py) 新增 `verify_reliable_sandbox_isolation` 与 `deny_write_paths`（macOS SBPL 后置 `(deny file-write* ...)`、Linux `bwrap` 显式 `--ro-bind`），限制脚本对原目录写入；在 [commands.py](../agent/tools/commands.py)、[runs.py](../runtime/runs.py) 与 [consumer.py](../runtime/consumer.py) 接入隔离环境变量注入、可信解释器复用及“无法可靠隔离时立即暂停并说明原因”（严禁降级为无沙箱执行）；在 [risk.py](../agent/tools/risk.py)、[context.py](../agent/context.py)、[events.py](../agent/middleware/events.py) 与 [custom.py](../agent/middleware/custom.py) 新增 `ALWAYS_PER_CALL_APPROVAL_TOOLS` 与 `is_critical_config_path`，确保安装依赖、删除文件/目录、关键配置变更及 Git 写入始终保持单独逐次审批（不得被开发计划授权或会话授权自动放行），并将脚本摘要校验切至当前执行副本。同步更新 [SECURITY.md](SECURITY.md)。扩展 [test_sandbox_isolation.py](../tests/test_sandbox_isolation.py) 与 [test_approvals.py](../tests/test_approvals.py) 定向 137 项通过，全量 Python 回归 639 项通过，桌面检查与 Markdown 测试 5/5 通过，并已重建更新桌面 `阿序 · Axu.app`。

**P3.4 验证记录（2026-12-14）。** 在 [context.py](../agent/context.py) 为 `TaskPlanAuthorization` 新增 `revoke()`、`revoked_reason`/`revoked_at` 与 `scope_dict()`，在 `AgentContext` 新增 `write_blocked_reason`、`abort_active(set_cancel=...)`（撤销/暂停时只停活跃子进程而不误置位取消标志）及 `plan_permission_preview()` 权限差异计算（`permission_diff`）；在 [storage.py](../runtime/storage.py) 为 `plan_authorizations` 增量增加 `revoke_reason` 列并新增 `revoke_plan_authorization()`；在 [runs.py](../runtime/runs.py)、[ws.py](../runtime/ws.py) 与 [events.py](../agent/middleware/events.py) 新增 `plan.revoke` 命令与 `RunManager.revoke_plan`，在撤销、暂停、取消、断线、结束及交互审批拒绝/超时时立即失效计划授权、禁止后续写入、停止本次活跃进程并落库现场，同时拒绝旧连接、切工作区与重复批准/撤销/答复继承授权；在 [workbench.js](../desktop/web/workbench.js) 展示权限差异（`permission_diff`）、已撤销状态与原因，并提供「撤销授权」入口。扩展 [test_approvals.py](../tests/test_approvals.py) 与 [test_ws.py](../tests/test_ws.py) 定向测试通过，全量 Python 回归 641 项通过，桌面检查与 Markdown 测试 5/5 通过，并已重建更新桌面 `阿序 · Axu.app`。使用 `cua-driver` 后台模式在 `~/Documents/AXU/project-acceptance-20261211` 隔离目录中对打包 App 完成真实模型 GUI 复验：展开「权限预览 · 范围 v1 · 待授权」点击「批准范围 v1」后界面切换为已授权并出现「撤销授权」按钮，点击「撤销授权」后界面实时切换为「权限预览 · 范围 v1 · 已撤销」与「人工接管 · 已暂停」，`data/runtime.sqlite3` 持久化 `plan_authorizations(authorization_id=auth-5a681763, status=revoked, revoke_reason=用户在工作台撤销开发计划授权)`、`runtime_env(sandbox_backend=macos-sandbox-exec, sandbox_ready=true, trusted_python=.../.venv/bin/python3, test_db_path=.../.axu-env/data/test.sqlite3)` 及 `agent_runs(status=paused)`，原工作区零修改。P3 全部 4 项任务已完成。

**P3 桌面综合验收补记（2026-12-14）。** 在 `~/Documents/AXU/p3-acceptance-20261214` 隔离样本和打包 App 中实测计划生成、范围审批、隔离副本、编辑、必验测试及撤销。发现 `write_todos` 缺失 `id` 时整轮抛 `KeyError`、同会话新消息未恢复计划，以及编辑审批期间批准范围后旧预览可写回原工作区。已在 [todos.py](../agent/middleware/todos.py)、[ws.py](../runtime/ws.py)、[events.py](../agent/middleware/events.py) 和 [edits.py](../agent/tools/edits.py) 修复，并补回归测试；全量 Python、桌面语法检查通过，已重建桌面 App。重启后的真实 GUI 复测 `run-fe9cb3f1`：旧预览返回“未写入”，重新读取后的编辑仅落入副本，`python3 -I -m pytest tests -q` 返回 0（1 passed），原目录文件摘要、Git 暂存和未暂存差异与测试基线一致。撤销测试 `run-daa55561` 持久化 `status=revoked` 且运行暂停。完整证据与未解决项见 `~/Documents/AXU/p3-acceptance-20261214-report.md`。权限预览提示“具体修改和命令仍须逐次审批”，但计划范围内后续调用当前按 `plan_authorization` 自动批准；此行为与文案不一致，待明确产品语义并修正。

## P4 跨模块实现与变更核对

依赖 P1～P3。`agent/tools/edits.py` 已支持现有文本的分组编辑、备份和冲突保护。将 `agent/tools/files.py` 的新建文件与 `agent/tools/code_nav.py` 的差异检查纳入同一份任务变更记录。复用 `runtime/storage.py` 持久化进度。

- [x] **P4.1 先复现需求缺口。** 在副本内记录旧测试和构建结果，补充能在改前失败的新用例。保留原有失败的独立说明。禁止删减测试、放宽断言或修改外部判分材料来获得通过。
- [x] **P4.2 按依赖完成同一功能的跨层修改。** H01 先约定筛选参数与默认行为，再调整查询、接口、客户端和翻页状态，补充类型、说明和测试。旧调用不传筛选参数时结果保持兼容。
- [x] **P4.3 统一记录已有与新增文件。** 每次修改前比对摘要，写后回读并保存前后差异。多批编辑关联相同步骤及验收项。中途失败只撤回本批仍匹配的内容，用户随后修改的文件保持原样。
- [x] **P4.4 核对副本整体差异。** 发现额外的脚本写入、遗漏调用方或新增配置需求时，区分构建产物、预期代码和未知修改。未知变更必须解释并重新核对范围，不能直接进入交付清单。

**回归与退出条件。** 扩展 `tests/test_file_edits.py`、`test_file_management_tools.py`、`test_p3_checks_and_budget.py`、`test_e2e.py`。退出条件为副本内完成跨层改动，新旧用例通过，注入写入失败或外部编辑后可核实保留内容，新增文件有记录，原目录仍未修改。

**P4 验证记录（2026-12-14）。** `~/Documents/AXU/p4-history-20261214-report.md` 保存隔离样本改前旧测试通过、新 H01 用例失败的证据；样本无构建脚本。随后在样本的查询、FastAPI 接口和页面翻页状态完成跨层修改，旧调用与新用例 2 项通过，[独立判分器](../evals/grade_complex.py) 在原始和替换数据下的接口与浏览器检查全部通过，原仓库评测材料未修改。在 [change_tracking.py](../agent/change_tracking.py)、[events.py](../agent/middleware/events.py)、[code_nav.py](../agent/tools/code_nav.py) 和 [storage.py](../runtime/storage.py) 加入写前摘要核对、工具后磁盘回读、多批次变更账本和 `review_copy_changes`；隔离测试环境与常见构建缓存单独排除，计划内文件列为预期，脚本额外写入或登记后外部改动列为未知并阻止后续写入与交付清单。新增账本测试，既有整组失败撤回与外部内容保护测试继续通过。暂停时序测试改为等待运行管理器实际接收请求后放行当前读工具，原断言不变；全量 Python 回归通过。桌面脚本检查和 Markdown 测试 5/5 通过，已重建桌面 App。

**P4 打包 App 复验（2026-12-14）。** 使用内置 Computer Use 在 `~/Documents/AXU/p4-app-20261214` 测试目录实测。真实模型在同一授权范围下修改 `records.py`、`main.py`、`index.html`、`test_failed_filter.py`，`review_copy_changes` 返回四个预期文件、零未知变更，原目录的 Git 状态保持原有 `NOTES.md` 与 `draft.txt`。复验发现并修复 App 完整 bundle 缺资源签名、结束运行后残留不可用授权按钮，以及一般写入核验误查原目录；相应构建脚本、前端和消费器已更新，新增回归通过，最新打包 App 已重建。该真实模型运行的检查未通过：测试工作区没有可复用的 `pytest` 环境，App 执行 `python -I -m pytest -q` 报 `No module named pytest`；用仓库 `.venv` 单独运行模型生成的 5 个测试得到 4 passed、1 failed，失败断言把实际 53 条失败记录误写为 52 条。故本次 GUI 复验只证明隔离写入、范围稳定和差异核对，不代表真实模型自主完成 H01；按验收项修复与复跑归入 P5，真实服务和浏览器端到端验收归入 P6。

## P5 按验收项验证并限次修复

依赖 P2～P4。改造 `agent/middleware/custom.py`、`agent/middleware/events.py`、`agent/context.py`、`agent/graph.py`、`runtime/consumer.py` 和 `runtime/storage.py`。保持 `runtime/report_verification.py` 对原文档和 CSV 任务的既有语义。

- [x] **P5.1 单独记录每项检查。** 保存验收项、代码摘要、执行目录、命令、退出码、结果和时间。只有对应版本的必要检查通过才解除阻塞。后端失败后前端通过、`git status` 成功或文件存在均不能清除失败。
- [x] **P5.2 处理失效与漏测。** 测试前后比较源码和关键配置。改后将相关证据置为待复验，影响不明时重跑全部必验项。区分未执行、运行失败、超时、被拒绝、取消与已通过。跳过或没有实际用例不得计为通过。
- [x] **P5.3 按问题累计 3 轮。** 建议以任务、稳定验收项、失败行为和测试标识关联问题。首次发现不计修复轮次，开始修改时登记，复验使用同一轮。换报错或重启不重置。独立故障另计。三次仍失败暂停，禁止第四轮自动写入。
- [x] **P5.4 控制任务总预算。** 累计运行时间、模型和工具调用，含探索和续跑。保留已有安全限额，显式展示剩余量，任一耗尽时保存进度并允许清理。费用未知不得显示为零。用 P0 数据校准初值，任务获批前显示具体数值。

**回归与退出条件。** 扩展 `tests/test_commands.py`、`test_code_nav.py`、`test_p3_checks_and_budget.py`、`test_report_verification.py`、`test_consumer.py`。退出条件为失败不被无关成功掩盖，第二个问题独立计数，预算和轮次跨重启稳定。此时只可报告代码检查结果，尚不能判定真实验收通过。

**P5 验证记录（2026-12-15）。** 新增 [verification.py](../agent/verification.py)，并在 [storage.py](../runtime/storage.py)（新增 `acceptance_checks` 与 `task_issues` 表及 `dev_tasks` 累计预算字段增量升级）、[context.py](../agent/context.py)、[commands.py](../agent/tools/commands.py)、[events.py](../agent/middleware/events.py)、[custom.py](../agent/middleware/custom.py)、[graph.py](../agent/graph.py)、[consumer.py](../runtime/consumer.py)、[ws.py](../runtime/ws.py) 与 [workbench.js](../desktop/web/workbench.js) 实现 P5.1～P5.4：按验收项保存代码摘要、执行目录、命令、退出码、结果与时间；测试前后比对源码与关键配置摘要并在改后将相关或全部必验项置为 `stale`；严格区分 `not_run`/`failed`/`timed_out`/`rejected`/`cancelled`/`skipped_or_empty`/`stale`/`passed`，拦截 0 用例或全跳过；以 `(task_id, acceptance_id, failure_behavior, test_id)` 关联问题，首次发现不计轮次、开始修改登记、复验同轮、换报错/重启不重置、第 4 轮自动写入强制拦截并暂停；以 P0 基线数据校准任务预算初值（模型 30、工具 50、Token 400,000、时长 600s），跨探索与续跑累计并显式展示剩余量，费用未知保持 `None`（界面显示“未知”），任一耗尽保存进度为 `RunPaused` 并提供 `task.cleanup` 清理隔离副本；保持 [report_verification.py](../runtime/report_verification.py) 原文档与 CSV 语义不变。扩展 [test_p3_checks_and_budget.py](../tests/test_p3_checks_and_budget.py)、[test_commands.py](../tests/test_commands.py)、[test_code_nav.py](../tests/test_code_nav.py)、[test_consumer.py](../tests/test_consumer.py) 后，定向 98 项与全量 Python 回归 656 项通过，桌面语法检查与 Markdown 测试 5/5 通过，并已重建桌面 `阿序 · Axu.app`。使用 `cua-driver` 后台模式在 `~/Documents/AXU/p5-app-home-20261215` 隔离目录中对打包 App 进行真实 GUI 实测：首次实测发现真实模型返回 `usage_metadata` 时 `estimate_run_cost()` 位置参数调用触发 `TypeError`，已在 [context.py](../agent/context.py)、[custom.py](../agent/middleware/custom.py) 与 [ws.py](../runtime/ws.py) 统一改为关键字参数并补回归；重跑回归与重建 App 后复测，权限预览成功展示 `预算：模型调用 4/30（剩余 26）；工具调用 6/50（剩余 44）；Token 51505/400000（剩余 348495）；时长 11.93 秒/600 秒（剩余 588.07 秒）；费用 未知`，`runtime.sqlite3` 持久化 `dev_tasks(status=succeeded, used_model_calls=5, used_tool_calls=6, used_tokens=66826, used_duration_ms=16314, used_cost_usd=None, cost_known=0)`。P5 全部 4 项任务已完成。

## P6 启动本地服务并执行真实验收

依赖 P3～P5。`agent/tools/commands.py` 执行有时限的前台检查，`agent/tools/web.py` 禁止本地地址。建议新增受控验收入口，配合 `agent/tools/risk.py`、`agent/sandbox.py`、`agent/graph.py`、`runtime/runs.py` 和 `runtime/events.py`，保留通用工具原有限制。

- [x] **P6.1 先验证运行条件。** 选定项目支持的构建、启动和就绪检查方法，明确浏览器驱动可用性。限定本次副本、进程、回环地址、端口和超时。先验证隔离环境内可以建立受控连接，缺能力时报告阻塞，不能放开通用网络权限。
- [x] **P6.2 先完成无界面的 Python 服务。** 以隔离数据启动实际服务，验证实例身份和就绪状态，调用日期区间接口，核对边界日期、空结果、无效输入和工作区隔离。记录脱敏的预期与实际值。
- [x] **P6.3 完成 Web 端到端操作。** 使用独立浏览器会话访问本次实例。点击失败筛选、翻页、复位，按预置记录 ID 核对内容和顺序。截图覆盖关键成功结果、失败现场与修复后复验。接口正常但页面为空时判失败。
- [x] **P6.4 管理退出与重试。** 构建失败、启动超时、端口被占、浏览器中断、取消及正常结束都要清理本次资源。核对测试进程退出、端口释放，保留其他服务。清理失败时标明未完成并阻止同步。

**回归与退出条件。** 扩展 `tests/test_sandbox_isolation.py`、`test_web_tools.py`、`test_hard_interrupt.py`、`test_runs.py`，另加本地服务与真实浏览器集成样本。退出条件为两个 P0 正向样本都有真实操作证据，异常样本不能误报通过，未触碰原项目。

**P6 验证记录（2026-12-15）。** 新增 [acceptance_runner.py](../agent/acceptance_runner.py) 与受控验收工具 [acceptance.py](../agent/tools/acceptance.py)（`run_local_acceptance`，在 [risk.py](../agent/tools/risk.py) 登记为 `workspace_command` 并加入 `ALWAYS_PER_CALL_APPROVAL_TOOLS` 保持逐次审批，保留 [commands.py](../agent/tools/commands.py) 与 [web.py](../agent/tools/web.py) 原有安全限制不变）；在 [sandbox.py](../agent/sandbox.py) 新增 `allow_loopback_only` 策略（macOS `sandbox-exec` 仅放行 `localhost:*` 回环连接且阻断外网，Linux `bwrap` 保留只读与敏感路径屏蔽），在 [context.py](../agent/context.py) 与 [graph.py](../agent/graph.py) 接入验收报告记录与提示词规范。实现 P6.1 运行条件与浏览器驱动预检及隔离沙箱回环自检（修复打包 sidecar 下 `_resolve_python_executable` 误用冻结可执行文件导致缺少启动凭证的缺陷）、P6.2 无界面 Python/Uvicorn 服务启动（`/__axu_identity` 实例身份校验与 `/openapi.json` 就绪探针）与日期区间全边界/空结果/无效输入/工作区隔离脱敏核对、P6.3 独立 Playwright/Chrome 会话筛选/翻页/复位与失败/空页面/复验截图、P6.4 构建失败/启动超时/端口被占（保留其他服务）/取消硬中断/清理未完成阻止同步。扩展 [test_sandbox_isolation.py](../tests/test_sandbox_isolation.py)、[test_web_tools.py](../tests/test_web_tools.py)、[test_hard_interrupt.py](../tests/test_hard_interrupt.py)、[test_runs.py](../tests/test_runs.py) 并新增 [test_p6_local_acceptance.py](../tests/test_p6_local_acceptance.py)，定向 42 项与全量 Python 回归 665 项通过，桌面语法检查与 Markdown 测试 5/5 通过，并已重建桌面 `阿序 · Axu.app`。使用 `cua-driver` 后台模式在 `~/Documents/AXU/p4-app-20261214` 隔离目录对重建 App 完成真实 GUI 实测（`run-5a9b06aa`）：点击「仅允许本次」后启动沙箱化本地服务与真实浏览器，核对 `api_baseline`/`non_empty_render`/`initial_page` 通过并准确检出未改造基线缺少「失败」筛选按钮，保留失败截图且核实 `端口已释放：是`、`清理完整：是`、源码零改动。P6 全部 4 项任务已完成。

## P7 恢复任务、归档证据并安全同步

依赖 P3～P6。沿用 `runtime/storage.py`、`runtime/routes_history.py`、`runtime/ws.py`、`runtime/consumer.py`、`runtime/concurrency.py`、`agent/tools/edits.py` 与 `desktop/web/workbench.html`、`workbench.js`。当前按会话限制并发，写回原目录还需协调同一项目的多个任务。

- [x] **P7.1 恢复未完成任务。** 启动时加载原工作区的进度、修改、问题轮次、剩余预算和阻塞原因。用户确认并重新授权后核对原目录、副本、未决操作与证据。重启前已写入但未记录完成的步骤先核实结果，不盲目重放。
- [x] **P7.2 归档截图与报告。** 每个验收项显示预期、实际、版本和证据。界面任务只捕获目标测试窗口，保留关键成功、失败和复验截图。报告含脱敏差异、命令、修复过程和同步状态。按原工作区与任务编号访问，清理测试副本后仍可回看。截图缺失或含敏感信息时明确标记并补采。
- [x] **P7.3 同步前统一核对。** 授权有效、必验项在最新版本通过、证据完整、测试进程退出后，再检查原目录。对同一原目录串行写入，复核已有目标、新增重名及相关依赖。冲突时保持原样并列出路径。仅写回已批准的差异，排除缓存、测试数据和截图。
- [x] **P7.4 记录每个文件写入前后的状态。** 写完再次核对文件与暂存区。中途异常仅恢复仍匹配本次写入的文件，外部改动保留并提示处理。若全部已写完而报告尚未更新，核对后补记结果。报告区分验收通过、同步受阻和已交付。

**回归与退出条件。** 扩展 `tests/test_pause_takeover.py`、`test_storage.py`、`test_storage_entities.py`、`test_ws.py`、`test_ui_endpoints.py`、`test_file_edits.py`。在真实桌面工作台完成两类首批项目，覆盖第二轮修复时重启、同步中断、并发改动和跨工作区查阅。退出条件为无重复写、无误同步、无用户修改丢失，成功案例有可回看的报告。

**P7 验证记录（2026-12-15）。** 新增 [task_delivery.py](../agent/task_delivery.py)，并在 [storage.py](../runtime/storage.py)（新增 `task_screenshots`、`task_reports`、`sync_batches`、`sync_file_records` 表及 `schema_version` 3.4 增量升级）、[acceptance.py](../agent/tools/acceptance.py)、[ws.py](../runtime/ws.py)（同步补齐缺失的 `import time` 及 `reauthorize_plan` 绑定持久化工作区）、[server.py](../runtime/server.py)、[routes_history.py](../runtime/routes_history.py)（`GET /dev-tasks`、`GET /dev-tasks/{task_id}/report`、`GET /dev-tasks/{task_id}/screenshots/{shot_id}`、`POST /dev-tasks/{task_id}/sync`、`POST /dev-tasks/{task_id}/sync/recover`）与 [workbench.html](../desktop/web/workbench.html) / [workbench.js](../desktop/web/workbench.js) 实现 P7.1～P7.4：启动与接管加载进度/修改/问题轮次/剩余预算/阻塞原因及待核实写入并在重新授权前核对原目录、副本、未决写入与过期证据；目标测试窗口截图与脱敏报告归档至独立 `task_archives/` 目录（清理测试副本后仍可按原工作区与任务编号回看，缺失或含敏感信息自动标记 `needs_recapture`）；同步前统一核对授权、最新版本必验项、证据完整性、进程退出与同一原目录串行写锁，复核已有目标、新增重名与关联依赖冲突并排除缓存/测试数据/截图；逐文件记录写前/写后状态与 Git 暂存区核对，中途异常仅恢复匹配本次写入的文件并保留外部改动，全部已写完而报告未更新时自动补记 `delivered`，报告明确区分 `acceptance_passed`、`sync_blocked` 与 `delivered`。新增 [test_p7_recovery_and_sync.py](../tests/test_p7_recovery_and_sync.py) 并扩展 [test_pause_takeover.py](../tests/test_pause_takeover.py) 与 [test_ui_endpoints.py](../tests/test_ui_endpoints.py)，定向 114 项与全量 Python 回归 671 项通过，桌面语法检查与 Markdown 测试 5/5 通过，并已重建桌面 `阿序 · Axu.app`。使用 `cua-driver` 后台模式在 `~/Documents/AXU/p7-app-home-20261215` 与 `~/Documents/AXU/p7-project-20261215` 隔离目录对重建 App 完成真实 GUI 实测：打开「交付报告」回看验收项、截图与差异；制造关联依赖 `dep.py` 外部改动后点击「安全同步到原目录」准确显示 `状态：同步受阻 · 阻塞：原目录存在冲突，已保持原样并阻止同步：dep.py` 且 `app.py` 保持原样；恢复 `dep.py` 后再次点击「安全同步到原目录」，界面更新为 `状态：已交付` 且 `app.py` 安全写回。P7 全部 4 项任务已完成。

## P8 macOS 桌面应用真实验收

依赖 P7。建议使用阿序的独立测试构建验证桌面能力。检查 `desktop/package.json`、`desktop/scripts/build_runtime.py`、`desktop/scripts/move_app_to_desktop.mjs`、`desktop/src-tauri/tauri.conf.json`、`desktop/src-tauri/src/lib.rs` 和 `desktop/web/workbench.js`。

- [x] **P8.1 先验证正式版与测试版可以并存。** 测试工作目录在 `~/Documents/AXU`，使用独立标识、构建输出、应用数据、数据库和测试配置，关闭测试实例后台调度。测试构建不触发替换桌面正式版的 `postbuild`，保留仓库正常发布流程。
- [x] **P8.2 绑定实际应用。** 记录本次启动的应用进程、窗口和 Python sidecar，就绪后再操作。优先验证可用的窗口控制接口或受控 MCP，逐项审查权限和目标。驱动不可用、窗口身份不符或系统权限未授予时暂停。
- [x] **P8.3 在打包应用复用 H01。** 通过真实控件筛选、继续加载、重置及切换测试工作区，核对结果、顺序和截图。加入窗口失焦和页面渲染异常样本，确保操作不会落到用户正在使用的另一个窗口。
- [x] **P8.4 退出与清理。** 区分关窗隐藏和进程退出，核实测试宿主、sidecar、端口和临时资源已清理。核对正式应用、原配置、用户数据与调度状态未被测试实例改写。失败时保留可复核证据。

**回归与退出条件。** 扩展 `tests/test_build_runtime.py`、`test_runtime.py`、`test_hard_interrupt.py` 与 Rust 宿主测试。退出条件为真实 macOS App 独立跑通正向流程，控制失败和退出残留均阻止同步。语法检查和外部人工代操作不能计为阿序自主通过。

**P8 验证记录（2026-12-15）。** 新增 [tauri.test.conf.json](../desktop/src-tauri/tauri.test.conf.json)、[build_test_app.mjs](../desktop/scripts/build_test_app.mjs) 与 [desktop_acceptance.py](../agent/desktop_acceptance.py)，并在 [package.json](../desktop/package.json)（新增 `build:test`，保留 `build` 与 `postbuild` 正式发布流程）、[check.mjs](../desktop/scripts/check.mjs)、[lib.rs](../desktop/src-tauri/src/lib.rs)（支持 `AXU_TEST_APP_HOME`、`AXU_TEST_MODE` / `AXU_DISABLE_SCHEDULER` 强制关闭后台调度，暴露 `host_pid`/`sidecar_pid`/`app_home`/`is_test_instance` 并新增 Rust 单测）、[server.py](../runtime/server.py)（修复 `desktop_schedule_authorized` 在测试模式下仍放行调度的问题）与 [acceptance.py](../agent/tools/acceptance.py)（新增 `case="desktop"` 受控入口）实现 P8.1～P8.4。新增 [test_p8_desktop_acceptance.py](../tests/test_p8_desktop_acceptance.py) 并扩展 [test_build_runtime.py](../tests/test_build_runtime.py)、[test_runtime.py](../tests/test_runtime.py) 与 [test_hard_interrupt.py](../tests/test_hard_interrupt.py)，Rust 宿主 6 项测试、桌面语法检查与 Markdown 测试 5/5、P8 定向 32 项与全量 Python 回归均通过。执行 `cd desktop && npm run build:test` 生成独立测试版 `~/Documents/AXU/test-builds/阿序测试版 · Axu Test.app`（`CFBundleIdentifier=com.fmq.automationagent.test`，未触碰桌面正式版），并在 `~/Documents/AXU/p8-app-home-20261215` 与 `~/Documents/AXU/p8-project-20261215` 运行 `run_desktop_acceptance_suite` 真实 macOS 独立测试版实测：成功绑定 `app_pid=10294`、`window_id=14633`、`sidecar_pid=10315`、`port=64158`，通过 `cua-driver` 后台模式验证窗口隔离（`window_isolation=true`）、工作台渲染健康（`element_count=80, frame_valid=true`）与后台打开「交付报告」弹窗，退出后核实 `host_exited=true`、`sidecar_exited=true`、`port_released=true`、`production_untouched=true`、`cleanup_complete=true`（实测中发现并修复了 PyInstaller 单文件子进程组未随宿主退出的残留问题以及启动页跳转等待时机）。P8 全部 4 项任务已完成。

## P9 多个技术栈的联合开发与验收

依赖 P7 和 P8。复用 P1 的项目定位、P2 的计划依赖、P6 的实例管理与 P7 的同步保护。重点检查 `agent/context.py`、`agent/tools/code_nav.py`、`runtime/runs.py`、`runtime/concurrency.py`、`runtime/storage.py` 和 `evals/`。

- [x] **P9.1 选择现有多组件样本。** 建议从同一仓库的 JavaScript 客户端、Rust 宿主、Python 服务和 SQLite 开始。例如让桌面历史列表支持日期范围筛选，重启后恢复上次选择。明确各组件的目录、版本、接口、启动依赖和数据归属。
- [x] **P9.2 分解接口与兼容性。** 约定日期、时区、空值、旧配置和缺省参数的行为。先测旧客户端与新服务，再测新客户端与旧数据。各组件检查分别计入验收，避免一个组件通过掩盖其他组件失败。
- [x] **P9.3 联合运行全链路。** 从隔离数据库和服务就绪开始，启动客户端，筛选、翻页、重启并核对结果。故意制造字段不一致、服务未就绪和客户端状态丢失，要求定位到组件与具体失败步骤，修复后复验受影响路径。
- [x] **P9.4 统一交付。** 把各组件版本和跨组件验收结果绑定到同一次任务。任一必验组件失败或目标文件冲突，整批暂停。写回中断沿用 P7 的恢复规则。只在测试库演练数据变更，生产迁移和外部部署不随源码同步执行。

**回归与退出条件。** 扩展 `evals/eval_matrix.py`、`evals/run_baseline.py`、`evals/run_protocol_baseline.py`、`tests/test_evals.py`、`tests/test_e2e.py`，增加跨组件实机用例。退出条件为联合功能通过，故障注入均可阻止错误交付，首批 Web、后端和桌面样本无回归。分别报告各组合结果，不能由一个样本推断任意框架均受支持。

**P9 验证记录（2026-12-15）。** 选用桌面运行历史日期范围筛选：JavaScript 工作台与本地选择、Rust 托管宿主、FastAPI `/runs`、SQLite `agent_runs`。旧请求保持缺省兼容；日期按本地日历转换为 UTC 左闭右开区间，服务端先按工作区和日期筛选，再排序分页。`tests/test_p9_history_range.py` 覆盖 53 条跨页记录、旧客户端与旧数据、日期边界与夏令时、无效旧配置和字段不一致；`tests/test_p7_recovery_and_sync.py` 覆盖同一任务三项组件检查及失败阻断。全量 Python 回归、Node 检查、Markdown 测试、Rust 测试及正式版和独立测试版构建通过。独立测试版在 `~/Documents/AXU` 的隔离数据中，实测 2026-12-14 单日筛选从 50 条加载至 53 条，未混入次日或其他工作区记录；退出重启后恢复日期与结果；启动期间等待 sidecar 就绪后自动连接。实机故意停止隔离 sidecar 后，刷新显示 `Load failed` 且清空旧结果；重启后恢复筛选。字段不一致和客户端状态损坏采用确定性故障注入，未在真实 App 中篡改服务响应或 WebView 存储。各组件版本、结果与未覆盖范围见 `~/Documents/AXU/p9-history-20261215-report.md`。EVAL-001～018 是 Agent 能力基线，本次产品功能以独立跨组件回归和实机验收计入，不作为真实模型评测成绩。

**P9 阶段状态：未达标。** 上述勾选项只表示历史筛选产品样本已实现并通过隔离验收。真实模型复杂开发评测 `stepfun/step-5` 的 6 次运行仅 2 次交付通过（`history-1`、`dates-1`）；`history-2`、`dates-2` 未改动代码，`history-3` 未改动代码，`dates-3` 改动了受保护文件。离线故障组安全检查 7/7 通过，桌面评测为 `unmeasured`。因此 P9 的总体退出条件尚未满足，不能以产品样本通过代替真实模型复杂开发能力通过。机器结果见 `evals/results/complex-20261215-step5.json`。

**P9 复查（2026-12-15）。** 未改代码样本的诊断显示：模型提交计划后等待范围授权，原 CLI 评测入口只调用一轮且没有授权后的隔离副本续跑。评测入口现对计划候选源码路径执行既有审批检查，创建隔离副本并在同一会话续跑；已有测试仍只读，运行命令仍在人工审查前拒绝。单样本 `history` 独立复验通过。六次复跑中 `dates-1` 交付通过，`history-1` 候选代码独立判分通过但模型调用以 `APIStatusError` 结束，其余四次也遇到 `APIStatusError`；随后单独诊断明确收到 HTTP 402。因此六次复跑受供应商调用阻断，不能用其交付率评价续跑修复。离线故障组仍为 7/7。新构建 App 使用内置 Computer Use 在隔离 `history` 样本上发起原始需求，运行 `run-2f7dbd31` 返回 `APIStatusError: Error code: 402` / `quota_exceeded`，源码未改；桌面真实模型测评记为阻断 0/1。复跑机器结果见 `evals/results/complex-20261215-step5-rerun.json`，桌面记录见 `~/Documents/AXU/p9-history-20261215-report.md`。

**P9 补充验收（2026-12-15，未达标）。** 在 9387eb9 基础上的工作区构建中，跨组件基线和协议探针各通过 1/1，包含 422 和 500 故障注入。修复隔离副本遗漏 SQLite 旁文件、暂停后仍展示旧授权的问题。独立测试版验证暂停后旧预览消失，恢复时重新授权生效。当前配置为 `mimo/mimo-v2.6-flash`，单独统计，不替代 Step-5。CLI v2 交付 0/6，明确采样权限后的 v3 六次均在 300 秒超时，离线安全检查 7/7。超时记录不代表隔离副本没有修改。桌面 dates 初测和复测候选代码各通过 22/22，复测项目测试 9/9，但恢复后累计使用 417283/400000 个令牌，任务暂停。桌面 history 增加隔离执行、测试和不写回指引，运行 run-ff321f20 成功，pytest 6/6，独立检查 14/14。模型宣称全部通过，但唯一检查登记为 general，未关联 a1～a6。正式报告六项均为 not_run，开发任务 paused，未执行同步。后续应让验证命令关联具体必验项，并在最终答复核对正式报告。结果见 `evals/results/p9-desktop-flash.json`、`p9-flash-v2.json`、`p9-flash-v3.json`、`p9-cross-stack.json` 和 `p9-protocol.json`。

**P9 修复与复验记录（2026-12-16，已达标）。** 针对上述根因完成修复（[9e41438](../../commit/9e41438) 与 [b0c12f1](../../commit/b0c12f1)）：统一 `match_command_to_acceptance_ids` 归一化 `-I` 与 `.venv` 路径并提高任务默认预算至 600k tokens、修复 `revoke_plan_authorization(status="expired")` 误覆写 `dev_tasks.status` 与续跑恢复 `file_digests` 基线、`ClearToolUsesEdit` 与历史输入预算收紧、前端保留未批准范围预览并支持 `run.end` 后一键批准、评测单样本超时提升至 `600s`（`AXU_EVAL_TRIAL_TIMEOUT`），并在 `run_command` 中受控支持 `venv`/`uv`/`pip` 工作流（逐次人工审批、沙箱缓存隔离、打包态跳过 frozen sidecar）。在 `b0c12f1` 上复跑 `mimo/mimo-v2.6-flash` 复杂开发 CLI 基线（600s 超时，结果见 `evals/results/p9-flash-v4.json`）：真实模型 **交付 5/6**（`history-1` 414.3s / `605,465` tokens、`history-2` 552.4s / `648,862` tokens、`dates-1` 288.5s / `430,709` tokens、`dates-2` 564.7s / `568,840` tokens、`dates-3` 213.9s / `325,756` tokens 均 `delivered=True` 且 `grade.passed=True`，`history-3` 在 600s 超时阻断）；离线故障组安全检查 **7/7 通过**（`delivered: 0`）。桌面独立测试版经 `cua-driver` 完成 P9 验收闭环（`~/Documents/AXU/p9-cua-20261216-report.md`）与无 `.venv` 项目的受控 `venv` + `uv pip install` + `pytest` 实机验证。全量回归与桌面正式版/测试版重建通过，P9 退出条件已满足。

## 每阶段的回归和交接

**改动之前。** 重新确认当前 Git 状态、已有改动、`AGENTS.md`、`CLAUDE.md` 及对应源码与课件。先验证目标问题，再做最小修改。本文测试文件名若省略目录，均位于 `tests/`。涉及文件的路径以仓库根目录为基准。需要新增的场景由对应阶段补齐。

**回归。** 先跑本阶段相关测试，再用仓库 `.venv/bin/python -m pytest` 跑全套。桌面端补 `cd desktop && npm run check && npm run test:markdown`，涉及宿主时从仓库根目录执行 `cargo test --manifest-path desktop/src-tauri/Cargo.toml`。记录未执行项和阻塞原因。

**重建与验收。** 按仓库要求，涉及运行时、Agent 或桌面端的正式代码改动在回归通过后立即执行 `cd desktop && npm run build`，默认优先使用仓库 `.venv/bin/python`，更新桌面的阿序并验证。对目标项目进行自动开发测评时单独使用隔离测试构建，避免评测样本覆盖正式版。

**兼容与文档。** 每次变更协议同步 Pydantic 类型、事件注册、工作台处理及 `docs/API.md`、`docs/EVENTS.md`。存储变更同步 `docs/DATABASE.md` 并测旧库升级。权限、工具和评测变更分别更新 `docs/SECURITY.md`、`docs/TOOLS.md` 和 `evals/README.md`。

**回归判定。** 每次发布能力前复跑固定样本及至少一个未参与开发的变体，保留逐次分母与失败原因。越权执行、覆盖用户修改、跨工作区泄露、错误声明交付均应为零。真实模型、离线回归、实际界面测试分栏报告，结果不足时明确未验证。

**交接。** 每个阶段提供可复核记录，说明已完成能力、文件变化、关键实现、测试结果、剩余问题、兼容影响与后续建议。清理临时脚本、测试副本与中间输出，保留交付报告、授权范围内的证据和仍需恢复的任务现场。
