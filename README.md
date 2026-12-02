# 阿序 · Axu

你的个人桌面 AI Agent。

基于 **LangChain 1.x / LangGraph 1.x** 的自动化 Agent 学习骨架。

把「Agent 做什么」和「谁在什么时候让它做」拆成两层：

| 层 | 职责 | 对应内容 |
|---|---|---|
| `agent/` | 能力与状态层 | 工具、中间件栈、运行时上下文、记忆后端 |
| `runtime/` | 运行时外壳 | APScheduler 定时任务、FastAPI 服务、事件流、连续对话工作台 |

源码带有教程章节索引，是一份**可运行的学习教材**，而不是业务系统。

## 特点

- **1.x 新写法**：`create_agent` + 中间件体系 + `state`/`store`/`checkpointer`
- **中间件栈完整**：事件桥接 → 限次 → 重试 → 任务拆解 → 上下文清理 → 脱敏 → 自定义守卫，顺序可考
- **测试零成本**：测试使用假模型，不调用真实模型 API
- **学习材料齐备**：[`docs/LEARNING_GUIDE.md`](docs/LEARNING_GUIDE.md) 汇集源码索引与知识笔记

## 快速开始

### 1. 装依赖

需要 Python 3.13。项目的运行、测试和桌面构建依赖由
`pyproject.toml` 与 `uv.lock` 固定；先安装 [uv](https://docs.astral.sh/uv/)。

```bash
uv sync --group dev
```

这会创建项目自己的 `.venv`，不使用全局 Python 包。默认模型所需的
DeepSeek 集成和可选的 OpenAI 兼容集成已包含在锁定依赖中。

桌面构建再安装 PyInstaller：`uv sync --group desktop-build`。

### 2. 配置

```bash
cp .env.example .env
```

编辑 `.env` 填入 `LLM_API_KEY`。其余配置项都有默认值，见 `.env.example`。

### 3. 跑测试

```bash
uv run --frozen --group dev pytest
```

这是从干净检出开始的测试命令。测试进程会建立独立临时应用目录，
不读取个人 `.env`，不使用已有 SQLite 数据库，结束时自动删除临时数据。
测试全部使用假模型，不需要 API key；运行结果以本地实际 pytest 输出为准。

### 4. 起服务

```bash
python -m runtime                # 含定时任务
python -m runtime --no-schedule  # 启动服务，但不启动定时任务
python -m runtime --reload       # 开发模式热重载
```

服务默认监听 `http://127.0.0.1:8000`，提供桌面工作台使用的 HTTP API 与 WebSocket。聊天界面随 Tauri 应用打包；`python -m runtime` 单独启动时不再提供浏览器工作台。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/health` | 健康检查 |
| GET | `/tasks` | 列出定时任务 |
| POST | `/tasks` | 动态添加定时任务 |
| DELETE | `/tasks/{name}` | 删除定时任务 |
| GET | `/jobs` | 已注册 job 与下次运行时间 |
| GET | `/runs?limit=50&offset=0` | 分页查询最近执行记录及结果 |
| GET | `/threads/messages?thread_id=...` | 查询会话检查点中的对话消息 |
| GET / POST | `/memories` | 查看或明确新建用户级 / 项目级长期记忆 |
| PUT / DELETE | `/memories/{memory_id}` | 修改或删除指定长期记忆 |
| DELETE | `/runs/{run_id}` / `/runs` | 删除单条或清空运行记录 |
| DELETE | `/threads?thread_id=...` | 删除会话检查点及关联运行记录 |

任务表在首次启动时从 `runtime/tasks.py` 的默认项初始化，之后的动态增删改会保存在运行时 SQLite 数据库，重启后继续生效。运行记录包含指令、最终输出或错误、触发来源、状态、耗时和会话 ID，默认保存在 `data/runtime.sqlite3`（桌面版位于应用支持目录；自定义 `SQLITE_PATH` 时使用同目录）。默认每页 50 条，最多 100 条。工作台“运行历史”可按时间浏览状态、指令、结果和耗时；恢复会话会读取 Checkpointer 消息并沿用原 `thread_id`，不会自动重发任务。单条运行记录删除不会删除会话记忆；删除整个会话会一并删除该会话的所有运行记录与 Checkpointer 数据；清空运行记录会保留会话记忆。

WebSocket `/ws` 是桌面工作台使用的实时事件流接口。只读工具会直接运行；写文件或发送通知时，聊天窗口会显示工具用途和参数，并等待你选择“仅允许本次”或“拒绝本次”。每次批准只对当前工具调用生效，取消任务或关闭连接时，等待中的工具不会执行。

普通任务的进度和最终结果直接显示在当前聊天中。只有用户明确要求通知、推送或发送到 webhook/通知渠道时，Agent 才会调用 `notify` 或 `notify_summary`；通知仍属于外部副作用并需要逐次审批。

文件工具支持目录树、按名称查找文件和按正文定位源码。扫描始终限制在当前工作目录内，跳过隐藏目录、依赖与构建产物、敏感配置和密钥文件；正文搜索不解释正则表达式，并限制单文件读取量、单行预览和结果条数。

现有文本可通过结构化编辑工具精确替换。工作台在审批卡中展示统一 diff，不把完整 `old_text` / `new_text` 重复写入审批事件；批准后会再次校验文件未在等待期间变化，覆盖前把原文保存到应用数据目录的隐藏备份库。备份列表不返回正文，恢复操作同样先展示反向 diff，并为恢复前状态创建新的备份。

失败的受控开发检查在任务结束后可选择“修复此检查”。修复任务仅使用该次失败审计记录中的原始检查命令，最多进行 3 次“已批准编辑后复跑”；只允许源码、样式与测试文件，不能修改依赖、配置、数据库或部署文件。每次编辑与验证命令仍需单独批准，已批准的编辑继续使用原有备份机制，不会自动回滚。

Agent 不提供通用 shell 或任意命令执行工具。`run_command` 仅接受参数数组，并在逐次审批后运行项目白名单中的 Git 只读检查、Python 测试、Node 脚本、Rust 检查与格式检查；它不支持依赖安装、常驻服务、Git 写操作、Shell 字符串或重定向。代码修改仍使用带 diff、备份和逐次审批的结构化编辑工具；桌面 WebView 不开放通用 Shell capability。

模型请求默认使用 `LLM_REQUEST_TIMEOUT=60` 秒的网络 I/O 超时；SDK 重试关闭，由图统一执行最多 3 次额外重试。模型重试耗尽后记录为失败。通知 webhook 保留 15 秒 I/O 超时；这些超时不代表整轮任务的总时限。取消是协作式的：工作台先显示“正在取消”，当前同步调用退出后才显示“已取消”，已完成的操作不会回滚。同一 Python 进程中，桌面、WebSocket、同步任务及会话删除共用 `thread_id` 占用，避免同时修改同一会话；多进程共用数据库仍需额外协调。

`MEMORY_BACKEND=sqlite` 时，会话检查点与长期记忆分别写入 `data/memory.sqlite` 和 `data/store.sqlite`；桌面版把二者放在系统应用支持目录，不写入当前项目。长期记忆使用用户级与项目级分层命名空间，项目身份来自规范化工作目录的哈希，不在数据库命名空间中暴露绝对路径，也不会在不同项目间串用。Agent 只有在用户明确要求“记住”时才会调用 `save_memory`，写入和删除都需要逐次审批；设置中的“长期记忆”可直接查看、新建、修改和二次确认删除。每条记录展示创建/修改来源、更新时间和修订号，可选择永不过期或 30/90/365 天后过期；过期记录会隐藏并惰性清理。修改和删除携带当前修订号，过期表单会返回冲突而不是覆盖新内容，相同类型与内容也不会重复创建。单条内容限制为偏好或事实，不会自动复制聊天记录或长文档。

整库备份使用 `python -m runtime.data_backup backup <数据目录> <新备份目录>`；恢复演练使用 `python -m runtime.data_backup restore <备份目录> <新恢复目录>`。命令对现有的 `memory.sqlite`、`store.sqlite`、`runtime.sqlite3` 分别生成 SQLite 快照，包含已提交的 WAL 数据；恢复前校验 SHA-256 和数据库完整性。恢复只创建新目录，不覆盖正在使用的数据。备份含对话和长期记忆，须私密保存；它不包含 `.env`、单文件编辑备份或工作目录中的项目文件。三个数据库分别取快照，跨库同时写入时不保证同一瞬间的一致性；需要严格一致时先退出 App。

授权协议的事件形状如下。客户端必须把请求中的 `run_id` 和 `call_id` 原样带回；服务端只接受发起该 run 的连接所作的应答。

```json
{"type":"approval.request","run_id":"run-a1b2c3d4","call_id":"call-1","name":"write_file","args":{"path":"out/report.md","content":"..."},"risk_level":"workspace_write"}
{"type":"approval.respond","run_id":"run-a1b2c3d4","call_id":"call-1","approved":true}
```

桌面托管服务要求本次启动的连接凭证，拒绝 WebSocket 请求中的整轮授权。有副作用的工具须逐次审批。独立启动的服务继续兼容旧客户端显式传递的布尔值 `allow_write: true`，Python API 和定时任务也保留原有设置。

桌面开发检查支持从失败运行历史启动受控修复。每次源码编辑和原检查复跑都需单独批准，最多三轮；历史记录会保留终态、实际轮数与可恢复备份标识。真实桌面验收已覆盖修复成功、三轮失败停止、App 重启后历史恢复、项目间记录隔离，以及备份恢复：重启后定位备份、查看反向 diff、逐次批准恢复、验证原文恢复和恢复前版本备份。既有开发验收步骤见 [`docs/IMPLEMENTATION_HISTORY.md`](docs/IMPLEMENTATION_HISTORY.md) 与 [`desktop/README.md`](desktop/README.md)。

REST 接口管理定时任务、查询运行状态和历史；桌面工作台通过 WebSocket `/ws` 触发交互式任务。也可以从 Python 直接调用：

交互任务的 WebSocket 断开会请求协作式取消，当前同步调用可能继续到返回或超时；已经完成的文件写入、命令或通知不会回滚。桌面断线提示可按 `run_id` 查询落库终态并打开历史会话；重新连接与打开历史都不会自动重发或续跑任务。桌面托管模式下该查询仍需本次启动凭证和对应工作目录。

```bash
# Python API（allow_write 默认 false，即只读，写工具会被闸门拦下）
python -c "
from runtime.runner import run_task
print(run_task(instruction='列出数据目录下的文件', allow_write=True)['output'])
"
```

当前开发任务见 [DEVELOPMENT_PLAN.md](docs/DEVELOPMENT_PLAN.md)；既有实施记录见 [IMPLEMENTATION_HISTORY.md](docs/IMPLEMENTATION_HISTORY.md)。

## 代码导览

从 [LEARNING_GUIDE.md](docs/LEARNING_GUIDE.md) 的学习地图开始。它把教程章节和源码位置串成六条主线：

1. **模型怎么变成 Agent** —— `create_agent` 的参数注入模型、工具、中间件、记忆
2. **工具** —— `@tool` 装饰器、docstring 如何影响模型选工具、沙箱边界
3. **中间件** —— Node-style 与 Wrap-style 两种钩子，以及执行顺序规则
4. **上下文与记忆** —— `AgentContext` / `state` / `store` / `checkpointer` 四者分工
5. **运行时外壳** —— 定时任务、HTTP 服务、事件归一化
6. **LangGraph 底层** —— checkpointer / store / 运行时上下文 / 图的路由

每条主线给出源码位置、对应课件章节和这个知识点的关键认知。
只想拿结论、不想通读课件的话，看同一份[学习指南的知识点总结](docs/LEARNING_GUIDE.md#知识点总结)。

## 目录结构

```
agent/
  config.py          唯一配置出口（环境变量 → frozen dataclass）
  context.py         AgentContext，本次调用的静态运行时配置
  memory.py          长期记忆的用户级与项目级命名空间
  graph.py           装配中心，build_agent() 是唯一创建 Agent 的地方
  tools/             L1 能力层：文件工具（沙箱限制在 data/）+ 通知出口
  middleware/        中间件：只读闸门、上下文注入、耗时统计 + PII 脱敏
runtime/
  runner.py          同步 run_task() 入口；提供共享的 get_agent() 单例
  scheduler.py       APScheduler 封装（LangGraph 1.x 本地没有内置 cron）
  server.py          FastAPI，定时任务与运行历史 API、WebSocket 事件流
  storage.py         SQLite 持久化定时任务与运行记录
  events.py          事件模型与流归一化
  consumer.py        工作线程中的 agent.stream() 消费器与跨线程背压
  runs.py             WebSocket run 生命周期、取消和清理
  tasks.py           定时任务表，改这里就改 Agent 每天自动做什么
desktop/web/
  index.html         Tauri 本机服务配置与生命周期连接页
  workbench.html     随桌面应用打包的聊天与运行历史工作台
  assets/            桌面品牌资源
tests/               单元测试与集成测试（含假模型）
```

## 实现要点

几个容易踩的坑，代码里都做了处理，也记录在 [CLAUDE.md](CLAUDE.md)：

- `context` 是 `invoke` 的独立参数，**不在 config 里**；`runtime.context` 可能为 `None`，钩子里必须兜底
- `ModelRequest` 不可变，改字段用 `override()`，且 `override` 是替换语义
- `SqliteSaver.from_conn_string()` 是上下文管理器，不能直接传给 `create_agent`
- `create_agent` 收中间件**实例**，不是类
- 假模型必须实现 `bind_tools`，否则 `NotImplementedError`
- 1.x 的 `response_format` 必须显式包 `ToolStrategy(Schema)`

## 教程对应

源码注释里的「对应课件 XX 章 X.X 节」指向一套 LangChain 1.x 中文课程（PDF 共 10 章：概述 / 模型调用 / LangSmith / Message 与提示词 / Tools / 结构化输出 / 智能体 / 中间件 / 上下文与记忆 / RAG）。

课件 PDF 原件就在本仓库的 `courseware/langChain/` 目录（10 章），章节索引见 `courseware/README.md`。

## 说明

这是一个**学习用途**的项目：代码精简、注释偏教学，没有生产级的鉴权、限流、审计与错误重试策略，请勿直接用于生产环境。
