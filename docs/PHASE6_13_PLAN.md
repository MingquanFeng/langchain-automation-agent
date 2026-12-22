# 阿序 Phase 6～13 开发计划（不含跨平台）

**规划日期**：2026-12-20 · **基线**：`main@6e25f5f`（工作区干净）· **前置**：P0～P9 复杂开发闭环、[NEXT_DEVELOPMENT_PLAN.md](NEXT_DEVELOPMENT_PLAN.md) 中 Phase 1～5 已全部完成。

## 目标

阿序的核心执行链（工具、审批、隔离副本开发、验收、后台托管、记忆、MCP/Skill）已经跑通。当前剩余差距分为三大块：

1. **复杂项目开发泛化与成本**：真实验收仍耦合于两个合成小样本，缺少 Node/Go 等环境准备与调试手段，Phase 1～5 尚未在复杂开发评测上复测。
2. **日常使用体验与可靠性**：缺少重新生成、图片输入、会话检索与用量面板；主模型故障直接失败、同一连接无法跨会话并行。
3. **需求文档剩余项**：设置中心部分分类、Office 成果生成、大需求里程碑编排/分支交付、浏览器与事件自动化。

本计划**不含任何跨平台事项**，聚焦 macOS 桌面应用与本地 sidecar。

## 现状差距盘点（按代码与评测实测）

| # | 类别 | 差距 | 证据 | 影响 |
|---|---|---|---|---|
| C1 | 复杂开发 | 验收只适配 `history`/`dates`/`desktop`，测试数据与文案写死，`generic_web` 仅做冒烟；只支持根目录 `main.py` + uvicorn | `agent/tools/acceptance.py:36`、`agent/acceptance_runner.py:291,565-847` | 换真实项目后“真实验收”退化为冒烟测试 |
| C2 | 复杂开发 | Node 只允许 `npm run test/lint/build/check`，无 `npm ci`/`pnpm install`；无 Go/Java；不能运行复现脚本；单命令最长 300s | `agent/tools/commands.py:579` | 缺 `node_modules` 的 JS 项目测不了，疑难 bug 调试慢 |
| C3 | 复杂开发 | 复杂开发成本高（v4：214～565s、33 万～65 万 tokens、1/6 超时）；Phase 1～5 未在复杂开发评测上复测 | `evals/results/p9-flash-v4.json`、`evals/results/p1-p5-compare-base.json` | 真实中大型项目容易超 60 万 token 预算而暂停 |
| C4 | 复杂开发 | 评测仅 `history`/`dates` 两个小样本，且策略禁止审查前运行命令，未测模型自验证循环 | `evals/results/p9-flash-v4.json` | 真实仓库泛化能力与自修复闭环未经证明 |
| C5 | 复杂开发 | 单任务单人跑到底，无里程碑拆分与结构化任务笔记；交付仅写回工作树，无分支/提交与迁移演练 | `agent/tools/subagent.py`、`agent/task_delivery.py` | 难支撑大需求与贴近日常的 Git 交付流程 |
| G1 | 体验 | 不能**重新生成**回复，也不能**粘贴或上传图片** | `desktop/web` 无 `regenerate`、`paste/clipboardData`；`docs/UI.md` 18.3 | 截图类问题只能先存文件再 OCR |
| G2 | 体验 | 会话无法**重命名、置顶或搜索** | `desktop/web/workbench.js` 只有 `/logs/search` | 历史一多很难找回 |
| G3 | 体验 | **用量和成本不可见** | 后端已有 `/metrics` 与 `estimated_cost`，前端仅引用 1 处 | 已采集的数据未展示给用户 |
| G4 | 可靠性 | **主模型故障时直接失败** | `agent/` 无 `ModelFallback`；`CLAUDE.md` 明确写无 fallback | 402/429 限流中断长任务 |
| G5 | 可靠性 | **同一连接同时只能跑一个任务** | `runtime/runs.py:173` 按 owner 互斥 | 后台跑复杂开发时不能在另一会话提问 |
| G6 | 可靠性 | **任务经验需手动保存** | `experience` 依赖模型主动调用 `save_memory` | “持续积累经验”不稳定 |
| G7 | 设置 | 设置页缺少工具启停、预算、上下文阈值、数据备份清理、开机启动 | `docs/UI.md` 18.6 | 调参只能改 `.env` |
| G8 | 成果 | 只能**读取** Office，不能**生成** | 仅 `read_docx`/`read_xlsx` | 办公交付只能用 Markdown/CSV |
| G9 | 高级 | Agent 自身无浏览器操作与事件触发自动化 | Playwright 仅用于 `acceptance_runner`；调度仅 cron | `docs/ROADMAP.md` 阶段七剩余项 |
| G10 | 工程债 | `workbench.js` 4,539 行无冒烟测试；`CLAUDE.md` 25.3KB 超 24KB 被截断且含过时描述 | 仓库文件实测 | 前端回归风险高，Agent 读到截断/过时指引 |

---

## 决策与风险提示

> [!IMPORTANT]
> **排序取舍**：已将复杂开发核心强化（Phase 6～7）置于体验补齐（Phase 8～9）之前，随后为设置中心、办公成果、大需求编排与高级自动化。两组间无代码硬依赖，可按实际需求调整顺序。

> [!WARNING]
> **关键风险**：
> - **Phase 6（通用验收脚本）**：执行模型生成的 Playwright/HTTP 脚本必须复用现有沙箱、回环网络限制、逐次审批与进程组清理，禁止放开通用网络或宿主机写权限。
> - **Phase 9（多会话并行）**：放开 `RunBusyError` 的 owner 互斥涉及审批路由、事件队列和取消逻辑，必须保留同一 `thread_id` 互斥与 `MAX_CONCURRENT_RUNS` 全局上限。

## 待确认问题

1. **图片输入（G1）**：视觉能力判断采用“连接测试自动探测 + 手动覆盖”（建议），还是仅手动开关？
2. **模型降级（G4）**：降级目标复用已有的 `FAST_MODEL_*`（建议），还是新增独立的 `FALLBACK_MODEL_*`？
3. **Office 生成（G8）**：允许新增 `python-docx`、`openpyxl` 依赖（sidecar 约增 3～5 MB），还是用标准库 `zipfile` 手写最小 OOXML？
4. **Phase 13 立项**：浏览器自动化和目录监听是否有明确真实场景？没有的话建议暂缓。

---

## 阶段路线

```mermaid
flowchart LR
  P6["Phase 6: 通用验收与成本复测 (P0)"] --> P7["Phase 7: 环境准备、调试与泛化评测 (P1)"]
  P7 --> P12["Phase 12: 大需求编排与高级交付 (P2)"]
  P8["Phase 8: 对话体验补齐 (P0)"] --> P10["Phase 10: 设置中心补齐 (P1)"]
  P9["Phase 9: 运行可靠性 (P0)"] --> P10
  P10 --> P11["Phase 11: 办公成果生成 (P1)"]
  P11 --> P13["Phase 13: 浏览器与事件自动化 (P2, 需立项)"]
  X["贯穿: 前端冒烟测试 + CLAUDE.md 拆分"] -.-> P6
```

---

### Phase 6：通用验收与成本复测（P0，覆盖 C1、C3，**状态：已完成**）

**目标**：让“真实验收”脱离合成样本耦合，并验证 Phase 1～5 优化在复杂开发场景上的真实收益。

**6.1 声明式服务启动与通用验收脚本**
- `agent/acceptance_runner.py` / `agent/tools/acceptance.py`：
  - 支持从项目配置或计划声明式指定启动命令（如 `npm run dev`、`flask run`、`uvicorn ...`、Node/Python 服务）、就绪探测 URL/端口与超时；继续保留 `127.0.0.1` 回环限制、实例身份校验与退出清理。
  - 新增 `case="script"` 受控验收入口：按当前计划的验收项（前置数据、操作、预期），执行受沙箱约束的 Playwright 或 HTTP 验收脚本，逐项输出预期/实测/状态与截图，替换 `generic_web` 仅做冒烟的局限。
  - 保留既有 `history`、`dates`、`desktop` 回归路径不变。
  - `script` 验收仍登记在 `ALWAYS_PER_CALL_APPROVAL_TOOLS`，审批卡展示启动命令、端口与脚本摘要。

**6.2 Phase 1～5 复杂开发复测与自验证闭环**
- 在 `evals/run_complex_baseline.py` 上复跑 `history`/`dates` 基线，与 `evals/results/p9-flash-v4.json` 对比耗时、输入/输出 token、`cached_tokens`、模型调用次数与成功率。
- 放开受控评测策略中的自验证循环，实测“写代码 → 跑测试 → 修复”全流程，定位剩余 token 消耗瓶颈（决定后续上下文压缩与工具精简策略）。

**测试**：新增 `tests/test_generic_acceptance.py`（声明式启动、脚本沙箱、失败截图、异常退出清理与端口释放）；复测报告归档至 `evals/results/`。

---

### Phase 7：环境准备、调试与泛化评测（P1，覆盖 C2、C4，**状态：已完成**）

**目标**：补齐 JS 等项目的依赖安装与调试脚本能力，并用真实规模样本检验泛化性。

**7.1 受控依赖安装扩展**
- `agent/tools/commands.py`：新增受控的 `npm ci` / `npm install --ignore-scripts`（按锁文件）与 `pnpm install --frozen-lockfile`，统一登记为逐次强审批（禁止被计划授权或会话授权放行），开启网络但复用隔离缓存目录与现有 OS 沙箱。
- 预留 Go（`go test` / `go vet` / `go build`）白名单校验框架，按需启用。

**7.2 沙箱内复现脚本与超时调整**
- 允许在隔离副本与 OS 沙箱（禁写原目录、默认禁网、限超时）内运行受控复现脚本（如 `.axu-repro/*.py` 或工作区内临时脚本），逐次审批并在预览中展示脚本正文与路径。
- 对大型测试/构建套件允许任务级显式放宽单命令超时上限（默认 300s 不变，仅在计划声明并审批时上调）。

**7.3 泛化评测样本扩充**
- 新增 2～3 个真实规模样本：至少 1 个 React/TS + Node 项目、1 个多模块较大 Python 仓库，均含独立判分器与故障注入。

**测试**：扩展 `tests/test_commands.py`、`tests/test_sandbox_isolation.py`（拦截越界脚本、未审批依赖安装、原目录写入防护）；补充新样本判分单测。

---

### Phase 8：对话体验补齐（P0，覆盖 G1、G2、G3，**状态：已完成**）

**8.1 重新生成**
- `desktop/web/workbench.js`：最后一条 AI 回复增加“重新生成”按钮，复用编辑重发链路并携带 `regenerate_of` 标记。
- `runtime/ws.py`：仅允许对当前会话最后一轮操作，运行中禁止；明确提示“不会撤销上一轮已发生的副作用”。

**8.2 图片粘贴和上传**
- `desktop/web/workbench.js`：监听输入框 `paste` 与拖入，走 `/workspace/upload` 落至 `.axu/uploads/` 并显示缩略图（单张 <=5 MB，单轮 <=4 张）。
- `runtime/ws.py`、`agent/context.py`、`agent/middleware/custom.py`：`run.start` 增加 `attachments`（经过工作区校验）；支持视觉的模型注入 base64 `image_url`，否则提示调用 `ocr_document`。Checkpointer 仅存路径引用，不存 base64，不写入长期记忆。

**8.3 会话管理**
- `runtime/storage.py`：新增 `thread_meta(thread_id, title, pinned, updated_at)`；新增 `PATCH /threads/{id}`（重命名/置顶）与 `GET /threads/search?q=`（复用 FTS5 索引 `instruction` 与最终回复）。
- `desktop/web/workbench.js`：历史列表增加搜索框、置顶区与右键重命名。

**8.4 用量面板**
- `desktop/web/workbench.js`：右侧面板/历史详情展示本轮与本会话 token、`cached_tokens`、耗时、`estimated_cost`，直接消费既有 `/metrics` 与 `/runs/{id}`（后端零改动）。

**测试**：`tests/test_ws.py`、`tests/test_thread_meta.py`、`tests/test_context_compaction.py`。

---

### Phase 9：运行可靠性（P0，覆盖 G4、G5、G6，**状态：已完成**）

**9.1 模型降级**
- `agent/graph.py`：在 `RETRY` 后装配 `ModelFallbackMiddleware`（仅配置了降级目标时启用，未配置零影响）。
- 仅在 429/402/5xx/超时重试耗尽后触发；新增 `model.fallback` 事件（同步事件类、`EVENT_CLASSES`、`StreamNormalizer`）并记入 `run_call_records`。

**9.2 不同会话并行**
- `runtime/runs.py`：owner 互斥收窄为“同 owner 同 `thread_id` 互斥”，保留 `MAX_CONCURRENT_RUNS`。
- 逐一排查 `runtime/ws.py` 中按 owner 查找 handle 的路径，统一改为按 `run_id` 路由审批、取消、暂停与事件。
- `desktop/web/workbench.js`：历史列表显示“运行中”徽章，切会话不中断后台任务。

**9.3 任务经验沉淀建议**
- 复杂任务成功交付后，由 FAST 模型生成 <=300 字经验草稿卡片；**用户确认后才调用** `save_memory` 并过敏感凭据拦截，拒绝则不写入。

**测试**：429 降级故障注入、双 thread 并发与审批/取消隔离、经验拒绝不写入。

---

### Phase 10：设置中心补齐（P1，覆盖 G7，**状态：已完成**）

只做 UI 与既有配置读写，不新增运行时引擎：

| 分类 | 内容 | 后端 |
|---|---|---|
| Agent 设置 | `MAX_MODEL_CALLS`、`MAX_RUN_TOKENS`、`MAX_RUN_COST_USD`、`MAX_RUN_DURATION_SECONDS` | 复用模型配置原子写与 `/model/reload` |
| 上下文设置 | 清理阈值与摘要预算 | 改为从 `RUNTIME` 读取，默认值不变 |
| 工具设置 | 按工具组启停（办公、联网、OCR、图表等） | 在工具分档上叠用户禁用过滤，只收窄不越权 |
| 数据设置 | 一键备份、占用查看、清理 N 天前运行记录 | 复用 `runtime/data_backup.py` |
| 通用设置 | 开机启动 | 引入 `tauri-plugin-autostart`（仅 macOS） |

**测试**：配置读写热加载单测、工具禁用不可见与拒调测试、`cargo test`。

---

### Phase 11：办公成果生成（P1，覆盖 G8，**状态：已完成**）

- 新增 `write_docx(path, markdown)`（`python-docx`）：标题、段落、列表、表格与代码块转为 Word 文档，支持行内粗体/斜体/代码样式。
- 新增 `write_xlsx(path, sheets)`（`openpyxl`）：多工作表、表头样式（加粗/底色/底边框/冻结首行）、数值类型与自适应列宽，公式前缀字符串按纯文本写入。
- 风险等级沿用 `write_file`（`workspace_write`）并在 `agent/tools/risk.py`、`ALL_TOOLS` 与 `agent/config.py` 的 `TOOL_GROUPS["office"]` 登记；`GeneralWriteVerifier` 增加“可解压且能被 `read_docx`/`read_xlsx` 回读”核验。
- 可选：`generate_chart` 嵌入 docx（SVG→PNG 方案待定，留作后续增强）。

---

### Phase 12：大需求编排与高级交付（P2，覆盖 C5，**状态：已完成**）

**12.1 里程碑拆分与结构化任务笔记**
- `runtime/storage.py`：`dev_tasks` 新增 `milestones_json` 与 `notes_json`（含自动 `ALTER TABLE` 迁移），提供脱敏的里程碑与结构化笔记（设计决策、接口约定、踩坑记录）读写接口；`runtime/routes_history.py` 新增 `GET/PUT /dev-tasks/{task_id}/notes` 与 `GET/PUT /dev-tasks/{task_id}/milestones`。
- `agent/middleware/custom.py` 与 `agent/task_delivery.py`：在上下文注入与恢复上下文中优先注入任务级结构化笔记与里程碑状态，避免跨轮压缩与重启续跑丢失推理。

**12.2 分支交付与数据库迁移演练**
- `agent/task_delivery.py` 与 `runtime/routes_history.py`：在“写回工作树”之外新增可选 `delivery_mode="branch"` 分支交付（`deliver_task_on_branch`：新建本地功能分支 + 安全写回 + 仅暂存同步文件并提交 + 生成变更说明，绝不自动 `push`）。
- `agent/tools/commands.py`：新增 `alembic` 迁移演练白名单（`current`/`history`/`upgrade head|+1`/`downgrade -1|base`），强制 `--sql` 离线演练或 `.axu-repro/` 隔离测试库，禁止直连原库或生产库。

---

### Phase 13：浏览器与事件自动化（P2，覆盖 G9，需场景立项）

- **浏览器**：复用 Playwright 提供只读 `browse_page(url, actions)`（打开、等待、提取正文、截图），登记为 `external_read`，复用 SSRF 防护，不支持登录态与表单提交。
- **事件触发**：基于 APScheduler 同进程轮询（不引入 watchdog），监听目录新增文件触发任务，复用授权、锁与错过补跑语义。
- 立项门槛：明确真实场景 + 隔离评测样本。

---

### 贯穿项：工程债（随各 Phase 顺带处理）

1. **`CLAUDE.md` 拆分与修订（已完成）**：已将“关键 API 陷阱”外移至 `docs/PITFALLS.md`，修正模型降级与多会话并发的过时描述，`CLAUDE.md` 现控制在 24KB 以内（约 21.6KB）。
2. **前端冒烟测试**：新增 `desktop/scripts/smoke.mjs`，用 Playwright 加载 `workbench.html` + Python 假 sidecar（复用 `ToolCapableFakeModel`），覆盖“发消息 → 工具卡 → 审批 → 完成”并接入 `npm run check`。
3. **局部拆分**：仅把本次修改涉及的 `workbench.js` 区块拆出为独立模块（如 `history.js`、`composer.js`），不单独立项重写。

---

## 验证计划

### 自动化测试（每阶段结束必跑）
```bash
.venv/bin/python -m pytest
cd desktop && npm run check && npm run test:markdown
cargo test --manifest-path desktop/src-tauri/Cargo.toml   # 涉及 Tauri 时运行
cd desktop && npm run build                                # 更新 阿序 · Axu.app
```

### 手动验证（打包 App，隔离目录 `~/Documents/AXU/phase-N-*`）
- **Phase 6**：用声明式配置与脚本验收一个非 `history`/`dates` 的 Web 项目，核对截图与清理状态；对照复测报告检查 token 与耗时变化。
- **Phase 7**：在无 `node_modules` 的测试项目中审批 `npm ci` 并跑测试；验证沙箱内复现脚本无法写原目录。
- **Phase 8**：粘贴截图提问；重新生成；重命名、置顶、搜索历史会话；查看用量面板。
- **Phase 9**：主模型故障时确认降级完成；后台任务期间跨会话提问；经验卡片确认/拒绝路径。
- **Phase 10**：修改预算免重启生效；禁用工具组后请求被拒绝；备份与清理；开机启动。
- **Phase 11～12**：生成并回读 docx/xlsx；里程碑拆分续跑；功能分支提交交付（不 push）与测试库迁移演练。

每阶段完成后按 `AGENTS.md` 输出交付总结，并同步更新 `docs/GAP_ANALYSIS.md`。
