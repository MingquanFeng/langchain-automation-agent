# 总体架构与非功能性需求

## 3. 产品总体架构

### 3.1 功能架构

阿序由以下核心系统组成：

| 系统 | 主要职责 |
|---|---|
| 桌面交互系统 | 对话、任务展示、设置与用户操作 |
| 会话管理系统 | 管理历史会话及工作空间 |
| Agent 核心系统 | 理解需求、决策、推理与执行 |
| 任务规划系统 | 任务拆解、进度管理与结果校验 |
| 上下文工程系统 | 管理模型输入的信息 |
| 工具系统 | 提供本地及外部执行能力 |
| 记忆系统 | 保存短期和长期信息 |
| 技能系统 | 封装可复用的任务处理能力 |
| MCP 系统 | 接入外部工具与资源 |
| 权限安全系统 | 管理工具权限及危险操作 |
| 调度系统 | 定时任务与后台任务 |
| 事件流系统 | 实时传递任务执行状态 |
| 可观测系统 | 日志、链路追踪与成本统计 |
| 评估系统 | 测试任务执行质量 |
| 数据持久化系统 | 保存应用运行数据 |

### 3.2 技术架构

采用模块化分层架构。

#### 第一层：用户交互层

负责桌面应用的界面展示与用户交互。

当前技术：

- Tauri 2 与 Rust 宿主。
- `desktop/web/` 中的原生 HTML、CSS、JavaScript 静态页面。
- Tauri 打包页面资源，由 Rust 宿主启动和管理 Python sidecar。

#### 第二层：应用服务层

负责连接桌面客户端与 Agent 运行时。

当前技术：

- Python 3.13。
- FastAPI 与 Pydantic。
- 本机 HTTP API：历史查询、记忆管理、恢复操作及独立服务的定时任务管理。
- `/ws` WebSocket：提交任务、取消、逐次审批和实时事件。

主要职责：

- 会话管理。
- 任务管理。
- 与桌面宿主的模型配置入口衔接。
- 请求参数校验。
- 事件传输。
- 运行状态管理。

#### 第三层：Agent 核心层

负责智能任务执行。

当前技术：

- LangChain
- LangGraph
- create_agent
- Agent Middleware
- ReAct
- Checkpointer

主要职责：

- 模型调用。
- 工具选择。
- 任务规划。
- 循环执行。
- 状态管理。
- 中断与恢复。

#### 第四层：上下文与记忆层

负责管理模型执行任务所需的信息。

主要职责：

- 短期记忆。
- 长期记忆。
- 工作空间上下文。
- 知识检索。
- 上下文压缩。
- Token 预算管理。

#### 第五层：能力扩展层

负责向 Agent 提供实际执行能力。

当前由 `agent/tools/` 提供工作区文件、结构化编辑、长期记忆、受控开发检查和通知工具。开发检查使用白名单 `run_command`，不提供通用 Shell 或任意 Python 执行。MCP、Skills、网络检索和浏览器操作属于后续扩展能力。

#### 第六层：运行保障层

负责保证系统安全、稳定、可控。

包括：

- 权限控制。
- 人工审批。
- 异常重试。
- 任务调度。
- 并发管理。
- 日志追踪。
- 性能监控。
- 自动化评估。

#### 第七层：数据持久化层

当前使用 SQLite 保存运行记录、定时任务、LangGraph Checkpointer 和长期记忆；工作区文件及备份保存在本地文件系统。桌面模型配置位于应用支持目录的 `.env`。系统安全凭据存储和本地向量检索属于后续改进。

---

## 21. 项目代码结构

沿用当前项目目录；新增能力先放入职责相近的现有模块，再按实际需要拆分。

| 目录 | 职责 |
|---|---|
| `agent/graph.py` | Agent 装配与模型、中间件配置 |
| `agent/middleware/` | 权限闸门、上下文、事件、取消与任务清单中间件 |
| `agent/tools/` | 文件、编辑、命令、记忆和通知工具及风险登记 |
| `agent/memory.py` | 长期记忆读写与隔离 |
| `runtime/server.py` | FastAPI HTTP 接口和 `/ws` 协议入口 |
| `runtime/events.py`、`runtime/consumer.py` | 事件模型、归一化与流消费 |
| `runtime/runs.py`、`runtime/approvals.py` | 运行生命周期与逐次审批 |
| `runtime/storage.py`、`runtime/data_backup.py` | 运行数据持久化与整库备份恢复 |
| `runtime/scheduler.py`、`runtime/tasks.py` | 独立服务的定时任务 |
| `desktop/web/` | 桌面连接页与原生 JavaScript 工作台 |
| `desktop/src-tauri/` | Rust 宿主、窗口、权限和打包配置 |
| `desktop/scripts/` | Python sidecar 与桌面构建脚本 |
| `tests/`、`evals/` | 自动化回归测试与隔离的真实任务评测 |
| docs/ | 项目文档 |

### 21.1 中间件体系

| 中间件 | 职责 |
|---|---|
| ModelCallLimitMiddleware | 限制模型调用次数 |
| ModelRetryMiddleware | 模型失败重试 |
| ToolCallLimitMiddleware | 限制工具调用次数 |
| ToolRetryMiddleware | 工具失败重试；有副作用时须防止重复执行 |
| ObservableTodoListMiddleware | 任务清单管理与桌面事件 |
| ContextEditingMiddleware | 上下文清理 |
| ContextInjectionMiddleware | 动态上下文注入 |
| TaskGateMiddleware | 任务执行控制 |
| CancellationMiddleware | 停止后续模型和工具调用 |
| EventBridgeMiddleware | 工具执行事件桥接 |
| PIIMiddleware | 用户输入和工具结果脱敏 |
| TimingMiddleware | 运行后的耗时与可用 Token 用量日志 |

权限决策由 `agent/tools/risk.py` 定义，`TaskGateMiddleware` 和 `EventBridgeMiddleware` 执行拦截与审批；长期记忆由 SQLite Store 和专用工具管理。

`ModelCallLimitMiddleware`、`ModelRetryMiddleware`、`ToolCallLimitMiddleware`、`ToolRetryMiddleware`、`ContextEditingMiddleware` 和 `PIIMiddleware` 来自 LangChain；其余为项目自定义中间件。

权限校验、进程隔离及任务状态持久化不应仅依赖中间件实现。

---

## 22. 非功能性需求

### 22.1 性能要求

以下为初期建议验收目标：

| 指标 | 建议目标 |
|---|---|
| 桌面应用启动 | 3 秒以内 |
| 本地普通 API 响应 P95 | 200ms 以内 |
| 本地事件传递 P95 | 200ms 以内 |
| 普通页面交互 | 无明显卡顿 |
| 模型首字响应 | 按供应商实际表现统计 |
| 内存占用 | 在目标设备上建立测试基线 |

模型响应时间、外部网络延迟和大型文件处理时间应单独统计。

### 22.2 稳定性要求

- 单次工具异常不得导致整个应用崩溃。
- 模型调用失败应返回明确错误。
- 任务中断后应保存必要状态。
- 数据库写入应保证一致性。
- 应用重启后应能够加载历史会话。
- 客户端断线不得直接导致后台任务丢失。
- 具有副作用的操作应避免重复执行。

### 22.3 兼容性要求

- 优先支持 macOS。
- 后续支持 Windows。
- Linux 作为扩展目标。
- 兼容不同模型供应商。
- 支持常见文档与数据格式。
- 处理不同平台的文件路径和权限差异。

### 22.4 可维护性要求

- 模块职责清晰。
- 核心模块具有类型定义。
- 公共接口具有文档。
- 关键业务逻辑具有测试。
- 配置与代码分离。
- UI 与 Agent 运行时解耦。
- 模型供应商与业务逻辑解耦。
- 工具实现与权限策略解耦。

### 22.5 隐私要求

- 核心数据默认保存在本地。
- 用户能够管理和删除个人数据。
- 未经授权不得上传本地文件。
- 向远程模型发送文件内容时应明确数据流向。
- 默认不启用未经用户同意的远程遥测。
- 本地优先不等于所有模型推理均在本地完成。

---
