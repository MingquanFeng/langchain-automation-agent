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
| read_file | 读取文件 |
| write_file | 写入文件 |
| edit_file | 修改文件 |
| search_files | 搜索文件 |
| search_content | 搜索文件内容 |
| create_directory | 创建目录 |
| move_file | 移动文件 |
| copy_file | 复制文件 |
| delete_file | 删除文件 |
| file_info | 获取文件信息 |

#### 系统执行工具

当前项目以 `run_command(argv, cwd, timeout_seconds)` 执行白名单内的开发检查。每次调用单独审批，并限制工作区、运行时长和输出。当前不提供任意 Shell 命令或 Python 代码执行入口。

运行 `python` 或 `python3 -m pytest` 时，若最近的 Python 项目有 `.venv`，且其中的解释器符号链接指向当前 PATH 中同一个 Python，命令会改用该虚拟环境并继续加上 `-I`。审批预览和审计记录显示实际解释器路径；不符合条件时仍使用原命令。此行为不开放依赖安装。

| 工具 | 功能 |
|---|---|
| run_command | 在授权工作区执行已登记的 Git 只读或项目检查命令 |
| install_python_dependency | 逐次审批后，从 PyPI 安装指定版本 wheel 到当前 Python 项目的 `.venv` |

`install_python_dependency(package, version, cwd, timeout_seconds)` 只接受包名和明确版本；固定使用官方 PyPI、隔离模式与 wheel，不接受 Shell、requirements 文件、自定义源或安装选项。项目须已有 `.venv`，且解释器符号链接指向当前 PATH 中同一个 Python。安装会联网并修改虚拟环境，审批卡显示完整参数；取消、超时和失败会进入命令审计。包及其依赖仍是第三方代码，安装后导入或运行时可能执行代码。

运行环境与时间信息可在后续按实际任务需要新增受限工具。

#### 网络工具

| 工具 | 功能 |
|---|---|
| web_search | 搜索网络信息 |
| fetch_url | 获取网页内容 |
| download_file | 下载文件 |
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
| read_excel | 读取 Excel |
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

后续支持：

- 按任务筛选工具。
- 按类别加载工具。
- 按权限过滤工具。
- 按技能加载工具。
- 动态发现工具。

---
