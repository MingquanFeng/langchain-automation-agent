# 工具系统

## 8. 工具系统

### 8.1 建设目标

工具系统是 Agent 与真实工作环境交互的主要入口。

所有工具必须通过统一的注册、调用、权限检查及事件记录机制执行。

### 8.2 内置工具

以下按目标能力分类。当前可用工具以 `agent/tools/__init__.py` 的 `ALL_TOOLS` 为准；未登记的名称仍是后续需求。

#### 文件系统工具

`list_files` 等扫描工具隐藏运行时的 `memory.sqlite`、`store.sqlite`、`runtime.sqlite3` 及其 WAL/SHM/Journal 文件；这些文件不属于用户项目资料。目录扫描后若文件被其他进程删除，列表跳过该项并继续返回其他文件。

| 工具 | 功能 |
|---|---|
| list_files | 列出目录文件 |
| read_file | 读取文件（支持可选 `symbol` 参数按符号区间读取大文件尾部函数，绕开 200KB 前缀截断） |
| write_file | 写入文件 |
| edit_file | 修改文件 |
| search_files | 搜索文件 |
| search_content | 搜索文件内容 |
| create_directory | 创建工作区内目录（已实现，逐次审批） |
| move_file | 移动或重命名工作区内单个普通文件（已实现，逐次审批） |
| copy_file | 复制工作区内单个普通文件（已实现，逐次审批，10 MiB 上限） |
| delete_file | 删除工作区内单个普通文件（已实现，逐次审批） |
| file_info | 获取工作区内文件或目录元信息（已实现，只读） |
| inspect_project_entries | 只读识别项目清单、多子项目工作目录、源码布局、测试目录、启动说明、支持的检查及未知条件（已实现，不执行任何项目脚本） |
| trace_call_path | 从页面文案、端点或符号反查调用方、接口、业务逻辑、数据层与测试，标注文件/行号/依据并区分待验证动态引用与同名干扰（已实现，只读） |
| analyze_feature_impact | 综合入口与调用链形成只读影响范围：区分拟改文件、需核对调用方、关联测试、受保护路径与关键行为约束，保留无关同名模块不改动（已实现，只读） |
| code_outline | 提取代码或 Markdown 文件的符号/标题结构大纲及行号范围；已引入 `tree-sitter-language-pack` 增强多语言解析（已实现，只读） |
| find_symbol | 按名称检索函数、类、接口、方法定义与引用位置（Python AST + tree-sitter 多语言，异常降级正则；已实现，只读） |
| repo_map | 输出按目录层级整理的紧凑仓库结构地图（已实现，只读） |
| search_tools | 在当前 Run 工具档位之外按关键词检索并追加解锁专项工具（只增不减；已实现，只读） |
| review_changes | 调用只读审查子 Agent 对照计划范围与 diff 进行风险检查（非 Git 且无隔离副本时快速返回；已实现，只读） |
| batch_search_text | 一次在工作区文本文件中批量检索多个关键字或正则（已实现，只读） |

#### 系统执行工具

当前项目以 `run_command(argv, cwd, timeout_seconds)` 执行白名单内的开发检查。每次调用单独审批，并限制工作区、运行时长和输出。当前不提供任意 Shell 命令或 Python 代码执行入口。

运行 `python` 或 `python3 -m pytest` 时，若最近的 Python 项目有 `.venv`，且其中的解释器符号链接指向当前 PATH 中同一个 Python，命令会改用该虚拟环境并继续加上 `-I`。审批预览和审计记录显示实际解释器路径；不符合条件时仍使用原命令。此行为不开放依赖安装。

| 工具 | 功能 |
|---|---|
| run_command | 在授权工作区执行已登记的 Git 只读、Python/Node/Rust/Go 检查命令、受控依赖安装（`uv`/`pip`/`npm ci`/`npm install --ignore-scripts`/`pnpm install --frozen-lockfile`）或 `.axu-repro/` 沙箱复现脚本 |
| install_python_dependency | 逐次审批后，从 PyPI 安装指定版本 wheel 到当前 Python 项目的 `.venv` |
| run_local_acceptance | 在 127.0.0.1 回环沙箱中启动本地服务或独立测试版桌面应用并执行真实验收（支持 `auto`/`history`/`dates`/`desktop` 及 `case="script"` 配合 `start_command`、`readiness_path`、`script_steps` 或 `.axu/acceptance.json` 的声明式 HTTP/Playwright 验收，逐次强审批） |
| start_local_preview / stop_local_preview | 启动或停止 127.0.0.1 沙箱隔离下的常驻本地预览服务（逐次强审批） |

`run_command` 常规超时上限为 300 秒；大型测试或构建套件可在开发计划 `required_commands` 中显式声明 `timeout_seconds`（最高 1800 秒），经计划审批后仅对已锁定命令生效。虚拟环境创建、Node/Python 依赖安装及 `.axu-repro/*.{py,js,mjs,cjs}` 复现脚本始终保持逐次强审批（禁止被开发计划授权自动放行），其中复现脚本要求 OS 沙箱支持、默认禁网、审批卡展开脚本正文预览，且不同步回用户原工作区。

`install_python_dependency(package, version, cwd, timeout_seconds)` 只接受包名和明确版本；固定使用官方 PyPI、隔离模式与 wheel，不接受 Shell、requirements 文件、自定义源或安装选项。项目须已有 `.venv`，且解释器符号链接指向当前 PATH 中同一个 Python。安装会联网并修改虚拟环境，审批卡显示完整参数；取消、超时和失败会进入命令审计。包及其依赖仍是第三方代码，安装后导入或运行时可能执行代码。

运行环境与时间信息可在后续按实际任务需要新增受限工具。

#### 网络工具

| 工具 | 功能 |
|---|---|
| web_search | 搜索网络信息（逐次审批） |
| fetch_web_page | 读取公开网页正文（支持最多 3 跳安全重定向与按需 `render_js=True` 无头浏览器渲染，逐次审批） |
| github_source | 按公开仓库的精确版本读取源码行（已实现） |

`github_source(repo_name, ref, path, start_line, max_lines)` 只访问固定的 GitHub
源码域名，不跟随重定向。仓库必须是 `owner/repo`，版本不得含斜杠，路径不能
越级；文件上限 256,000 字节、单次最多 120 行和 16,000 字符。每次联网调用
都经统一审批，旧入口 `allow_write=True` 不放行。返回源码仍视为不可信外部数据。

#### 文档与数据工具

| 工具 | 功能 |
|---|---|
| read_pdf | 读取 PDF |
| read_docx | 读取 Word 文档 |
| write_docx | 将 Markdown（标题、段落、列表、表格、代码块）生成为 `.docx` Word 文档（已实现，基于 `python-docx`，`workspace_write` 风险等级） |
| read_xlsx | 读取 Excel 工作簿 |
| write_xlsx | 将多工作表结构化数据生成为 `.xlsx` Excel 工作簿，支持表头样式、数值类型与列宽自适应（已实现，基于 `openpyxl`，`workspace_write` 风险等级） |
| read_csv | 读取 CSV |
| generate_report | 生成报告 |
| generate_chart | 生成图表 |

具体工具名称可根据现有项目接口调整。

P2-2 已加入 `read_csv`。它沿用当前工作目录沙箱和敏感路径过滤，只读 UTF-8（含 BOM）`.csv`，按 `offset`/`limit` 返回表头、总数据行数与最多 20 行 JSON 数据。输入上限 200KB、列数上限 30、单元格预览上限 200 字符、单次输出上限 12,000 字符；超限或列宽不一致会明确报错。CSV 公式仅作为文本返回，不计算、不执行，也不生成图表。该工具登记为 `read_only`，无需副作用审批；写报告仍走现有写入审批。

### 8.3 工具注册机制

每个工具应定义：

- 工具名称。
- 工具描述。
- 参数结构。
- 返回结构。
- 所属分类。
- 风险等级。
- 所需权限。
- 超时时间。
- 重试策略。
- 是否具有副作用。

### 8.4 工具执行管理

系统应支持：

- 参数校验。
- 权限检查。
- 超时控制。
- 执行取消。
- 异常捕获。
- 结果标准化。
- 输出大小限制。
- 工具调用记录。
- 可安全重试的工具自动重试。

对于写入、删除、发送等具有副作用的操作，不得盲目自动重试。

### 8.5 动态工具选择

随着工具数量增加，不应始终将全部工具提供给模型。

当前实现（2026-12-19 Phase 1 已落地，2026-12-23 升级多字段排序、过滤与可选混合检索）：`agent/middleware/custom.py` 在单次 Run 启动时按指令与执行模式确定性选择工具档位（`lightweight`、`coding`、`office`、`readonly`），并在同一 Run 内保持稳定以命中前缀缓存；遇到跨界需求时通过 `search_tools` 按多字段 BM25 词项加权打分检索（覆盖工具名、完整描述、参数说明、`TOOL_GROUPS`、同义词及已启用 MCP 缓存工具），配置 `TOOL_EMBEDDING_MODEL` 时自动启用向量缓存与 BM25/向量 RRF 混合检索，前置过滤禁用工具组与只读模式不可用项，按相关性返回 Top-8 并标注 `risk_level`，按需追加解锁（只增不减）。
- 按权限过滤工具（`execution_mode` 与 `DISABLED_TOOL_GROUPS`）。
- 按技能加载工具。
- 动态发现工具（未配置 Embedding 或接口失败时静默降级为纯 BM25）。

---
