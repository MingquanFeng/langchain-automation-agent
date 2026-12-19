# 阿序后续开发与复杂项目优化计划

**规划日期**：2026-12-18 · **基线版本**：`main@27a5ae4` · **前置状态**：P0～P9 复杂开发闭环已达标（[COMPLEX_DEVELOPMENT_PLAN.md](COMPLEX_DEVELOPMENT_PLAN.md)）

## 0. 范围与约束

本计划基于当前仓库代码实测与 P9 交付证据制定，已确认以下范围边界：

- **优先方向**：先降成本与提速，再逐步补强复杂项目理解、验证智能化、审查与后台托管能力。
- **允许引入新依赖**：Phase 2 允许引入 `tree-sitter-language-pack` 增强多语言代码解析。
- **暂不开展外部大规模评测**：不单独立项多模型/多外部仓库的评测扩面；各阶段以现有 `pytest` 回归、协议/故障注入测试及已有隔离样本作为主要验证手段。
- **暂不做跨平台**：聚焦当前 macOS 桌面应用与本地 sidecar，不规划 Windows/Linux 打包、沙箱与实机验收。
- **局部演进原则**：`runtime/server.py`、`runtime/storage.py`、`agent/middleware/events.py`、`desktop/web/workbench.js` 仅在触及对应功能时做局部拆分，不单独立项重写。

## 1. 现状诊断摘要（`main@27a5ae4`）

| 维度 | 当前实测现状 | 主要影响 | 代码/证据位置 |
|---|---|---|---|
| 工具 Schema 体积 | 每次模型调用默认全量下发 **61 个工具（约 26,060 字符）** | 占用大量输入 token，且无关工具干扰模型决策 | `agent/middleware/custom.py:589`、`agent/tools/__init__.py` |
| System 前缀稳定性 | 每轮把记忆、Skill、MCP、知识索引、过期文件提示及语言规则拼在 `SystemMessage` 末尾 | 前缀每轮变化，导致服务端自动前缀缓存（Prompt Cache）在首条消息即失效 | `agent/middleware/custom.py:574-602` |
| 非 Python 代码导航 | JS/TS/Rust/Go 仅靠正则大纲，无定义/引用跳转；`trace_call_path` 偏向 Python AST + FastAPI | 大项目定位依赖反复 `batch_search_text`，轮次多、耗时高 | `agent/tools/code_nav.py:127, 900-1082` |
| 大文件读取 | `read_file` 单次前缀限制 `MAX_READ_BYTES = 200,000` | 超大文件尾部函数需额外偏移计算 | `agent/tools/files.py:95` |
| 测试与结果对账 | 缺少按改动文件筛选最小测试集与失败日志结构化压缩 | 重复跑全量测试或超长日志灌入上下文 | `agent/tools/commands.py`、`agent/verification.py` |
| 子 Agent 与模型路由 | 仅 1 个只读探索子 Agent；全流程单一模型 | 探索/摘要无法下沉至轻量模型；同步前缺少独立审查 | `agent/tools/subagent.py`、`agent/config.py` |
| 后台长任务 | 交互式 WS 断开即触发取消 | 复杂开发耗时数分钟，用户无法关闭窗口等待完成后通知 | `runtime/runs.py`、`runtime/ws.py` |

---

## 2. 阶段路线与依赖关系

```mermaid
flowchart LR
  P1["Phase 1: 效率与缓存优化（降成本提速）"] --> P2["Phase 2: 多语言代码理解增强"]
  P2 --> P3["Phase 3: 验证智能化与对账加固"]
  P3 --> P4["Phase 4: 模型路由与审查子 Agent"]
  P4 --> P5["Phase 5: 后台长任务托管"]
```

---

## 3. 分阶段实施计划

### Phase 1：效率与缓存优化（优先级：P0，目标：先降成本与提速，**状态：已完成**）

**目标**：在不降低安全边界与交付质量的前提下，削减单轮无效输入 token 并恢复服务端前缀缓存命中率。

**主要任务**：

1. **观测埋点前置**
   - 在 `agent/middleware/custom.py` 的 `ctx.context_debug` 中新增 `tool_schema_chars`、`tool_count`、`dynamic_hint_chars`，并在模型响应用量统计中记录供应商返回的 `cached_tokens`（若返回），先建立改造前后对照数字。
2. **System 前缀固定化**
   - `SystemMessage` 仅保留静态 `SYSTEM_PROMPT`，保证跨轮字节级一致以命中服务端前缀缓存。
   - 原每轮动态拼接内容（记忆、Skill、MCP 提示、工作区知识片段、过期文件警告、`[本轮输出语言]`）改为作为最后一条 `HumanMessage(..., name="context_hint")` 注入；复用 `custom.py:603-610` 已有对 `name="context_hint"` 的历史消息过滤逻辑，确保不污染历史轮次。
3. **Run 启动前场景分流 + 只增不减工具兜底（兼顾缓存与精简）**
   - 主流模型的前缀缓存按 `tools → system → messages` 顺序匹配；若每轮随阶段动态增删 `tools`，会导致整段前缀缓存反复失效。
   - **启动前确定性分流（整次 Run 保持稳定）**：沿用 `custom.py:589` 的 `available_tools` 过滤点，在单次 Run 开始时根据用户指令、执行模式（`standard`/`readonly`/`strict`）、是否存在活跃开发计划及已启用的 MCP/Skill，确定性选定本次 Run 的固定工具档位，Run 内不再随意切换：
     - **轻量问答/检索档**：基础只读文件、搜索、记忆检索，以及命中意图时的联网/文档读取；
     - **复杂开发档**：文件读写、代码导航、编辑、受控命令、本地验收、常驻预览、Git 与探索子 Agent，剔除 OCR/Office/图表/Skill 安装/MCP 配置等专项工具；
     - **办公/专项档**：仅在指令或上下文命中 `.docx`/`.xlsx`/`.pdf`/OCR/图表/Skill/MCP 时才纳入对应工具组。
   - **可选 `search_tools` 只增不减兜底**：随核心工具集挂载 1 个极简 `search_tools(query)` 只读工具；当遇到跨界需求（如开发途中需要生成图表或 OCR）时按需检索并**追加**到当前 Run 的工具集（只增不减），避免漏选且把缓存重建压到最低。
   - 保持 `decide_tool_permission` 与 `EventBridgeMiddleware` 权限闸门不变：工具可见性收窄，审批策略不放宽。
4. **长 Schema 精简**
   - 压缩 `configure_mcp_server`（当前 1,403 字符）、`save_memory`（832）、`run_local_acceptance`（831）、`install_skill`（802）等头部工具的 docstring，剔除冗余示例，保留参数约束与边界说明。

**涉及文件**：`agent/middleware/custom.py`、`agent/tools/*.py`、`agent/context.py`、`tests/test_context_compaction.py`、`tests/test_tool_risk.py`、`docs/CONTEXT_ENGINEERING.md`。

**退出条件**：
- `ctx.context_debug` 可完整输出 `tool_count`、`tool_schema_chars` 与 `cached_tokens`；
- 常规场景单轮下发工具数与 Schema 字符数显著低于全量 61 个（约 26k 字符），且同一 Run 内 `tools` 与 `SystemMessage` 前缀跨轮保持稳定；
- 全套 `pytest` 通过，且工具分流与 `search_tools` 追加不破坏权限拦截、单命令/安装模式与审批流。

---

### Phase 2：多语言代码理解增强（优先级：P1，**状态：已完成**）

**目标**：引入 `tree-sitter-language-pack`，把 JS/TS/Rust/Go 等多语言项目从“纯正则扫描”升级到“结构化符号定位”，减少定位阶段盲目搜索轮次。

**主要任务**：

1. **引入依赖与打包配置**
   - 在 `pyproject.toml` 新增 `tree-sitter-language-pack`（及必要运行时绑定）；
   - 检查 `desktop/scripts/build_runtime.py`，确认 PyInstaller 打包正确收录语言语法包，评估并记录 sidecar 增量体积。
2. **结构化符号检索与大纲升级**
   - 在 `agent/tools/code_nav.py` 新增 `find_symbol(name, kind="def|refs", path=".")`（只读工具，`risk.py` 登记为 `allow`）：
     - Python 复用现有 AST；
     - JS/JSX/TS/TSX/Rust/Go 使用 `tree-sitter-language-pack` 提取函数、类、接口、方法定义与引用位置；
     - 未知语言或解析异常时自动降级到现有正则实现。
3. **仓库地图与前后端调用链补全**
   - 新增 `repo_map(path=".", budget_chars=4000)`，按目录层级与符号被引用频次排序输出紧凑结构地图，供定位阶段优先调用；
   - 增强 `trace_call_path`，识别常见 Vue/React 组件 → 前端 API 封装函数 → 后端路由接口的映射。
4. **大文件按符号定向读取**
   - 在 `agent/tools/files.py` 为 `read_file` 增加可选 `symbol` 参数，结合 `code_outline` / `find_symbol` 定位行号区间，绕开 `MAX_READ_BYTES` 截断直接读取大文件尾部目标函数。

**涉及文件**：`pyproject.toml`、`desktop/scripts/build_runtime.py`、`agent/tools/code_nav.py`、`agent/tools/files.py`、`agent/tools/risk.py`、`agent/tools/__init__.py`、`tests/test_code_nav.py`、`docs/TOOLS.md`。

**退出条件**：
- JS/TS/Rust/Go 样本的符号定义与引用检索单测通过，异常时稳定回退正则；
- 大文件尾部符号读取单测通过；
- `npm run build` 生成的 macOS sidecar 可正常加载 `tree-sitter-language-pack` 并通过启动检查。

---

### Phase 3：验证智能化与对账加固（优先级：P1，**状态：已完成**）

**目标**：减少无效全量测试与冗长失败日志对上下文的消耗，确保模型最终答复与真实交付状态严格一致。

**主要任务**：

1. **受影响测试推荐**
   - 基于隔离副本的变更文件列表（复用 `review_copy_changes`）结合 import 依赖图与测试命名约定，优先推荐并执行最小受影响测试子集；最终交付同步前仍强制执行计划声明的必验全量检查。
2. **测试与构建失败摘要**
   - 在 `agent/tools/commands.py` / `agent/acceptance_runner.py` 对 `pytest`、`jest/vitest`、`cargo test` 等常见输出提取结构化摘要（仅保留失败用例名、断言差异、关键错误行与栈顶 N 帧），完整原始日志落盘至运行目录供 `read_file` 按需排查。
3. **最终答复与验收报告强对账**
   - 在 `agent/verification.py` 与 `agent/task_delivery.py` 强化最终答复校验：当正式验收清单存在 `not_run` 或 `failed` 项时，若模型最终文本宣称全部通过或交付完成，运行时自动拦截或追加醒目未验证声明，彻底消除“口头通过、报告未跑”的不一致。

**涉及文件**：`agent/tools/commands.py`、`agent/acceptance_runner.py`、`agent/verification.py`、`agent/task_delivery.py`、`tests/test_p3_checks_and_budget.py`、`tests/test_verification.py`。

**退出条件**：
- 失败日志摘要可稳定截断冗余输出并保留完整落盘路径；
- 故障注入用例“存在 `not_run` 项时模型宣称全部通过”被 100% 拦截。

---

### Phase 4：模型路由与审查子 Agent（优先级：P2，**状态：已完成**）

**目标**：把高频只读探索与压缩任务分流给低成本快模型，并在隔离副本写回原项目前增加独立只读审查关卡。

**主要任务**：

1. **可选双模型路由配置**
   - 在 `agent/config.py` 新增可选配置组 `FAST_MODEL_PROVIDER`、`FAST_MODEL_NAME`、`FAST_MODEL_BASE_URL`、`FAST_MODEL_API_KEY`（未配置时默认回退主模型，不影响现有用户）；
   - 将 `explore_codebase`、请求级历史摘要及长日志压缩优先路由至 `FAST_MODEL`。
2. **独立只读审查子 Agent**
   - 在 `agent/tools/subagent.py` 新增 `review_changes` 只读子 Agent：在隔离副本验收通过、准备写回原目录前，对照已批准的 `PlanState` 范围与验收项检查全部 git diff，识别越界修改、遗漏测试或残留调试代码；
   - 审查结论写入交付报告供用户核对，**审查仅作风险提示与前置建议，不替代运行时权限与核验闸门**。

**涉及文件**：`agent/config.py`、`agent/graph.py`、`agent/tools/subagent.py`、`agent/task_delivery.py`、`desktop/web/index.html`（可选设置项）、`tests/test_subagent.py`。

**退出条件**：
- 未配置 `FAST_MODEL_*` 时所有既有行为与测试 100% 兼容；
- `review_changes` 可在故障注入中检出计划范围外修改并记录至交付报告。

---

### Phase 5：后台长任务托管（优先级：P2，**状态：待实施**）

**目标**：解决复杂开发耗时较长时“关闭/断连窗口即中止”的痛点，实现本地后台持续执行与完成通知。

**主要任务**：

1. **WS 断连策略按任务类型区分**
   - 在 `runtime/runs.py` 与 `runtime/ws.py` 区分普通交互对话与已授权的复杂开发任务：复杂开发任务在 WS 断开时不主动触发取消（显式点击“取消”除外），继续在本地后台运行并持久化事件至 `run_events`。
2. **重连补发与完成后通知**
   - 复用现有 `GET /runs/{run_id}/events?after_sequence=...` 与 P7 恢复接口，前端重连或重开窗口后自动恢复当前任务进度与审批卡；
   - 结合桌面端系统托盘能力，在后台任务进入待审批、暂停或交付完成状态时发送 macOS 系统通知。

**涉及文件**：`runtime/runs.py`、`runtime/ws.py`、`desktop/web/workbench.js`、`desktop/src-tauri/src/lib.rs`、`tests/test_events.py`、`tests/test_runtime.py`。

**退出条件**：
- 模拟 WS 断连后复杂开发任务继续执行至终态，重连后事件序号连续且无状态丢失；
- 待审批与完成状态可触发本地系统通知。

---

## 4. 每阶段统一验收与交付规范

遵循仓库 `AGENTS.md` 与工程规范，每个阶段完成后必须执行：

1. **自动化回归**：
   - `.venv/bin/python -m pytest`（含本阶段新增测试与全量回归）
   - `cd desktop && npm run check && npm run test:markdown`
   - 若涉及 `desktop/src-tauri/`：`cargo test --manifest-path desktop/src-tauri/Cargo.toml`
2. **桌面构建**：涉及运行时、Agent 或桌面端改动时，执行 `cd desktop && npm run build` 更新桌面 `阿序 · Axu.app`。
3. **文档同步**：按改动范围同步更新 `docs/TOOLS.md`、`docs/CONTEXT_ENGINEERING.md`、`docs/API.md`、`docs/EVENTS.md`、`docs/DATABASE.md` 与 `docs/GAP_ANALYSIS.md`。
