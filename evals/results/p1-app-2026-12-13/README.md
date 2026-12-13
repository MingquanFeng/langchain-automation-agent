# 阿序 P1 桌面验收 · 2026-12-13

**整体验收未通过。** 4 次定位都找到目标模块。2 次原始任务被误判失败，2 次措辞对照正常结束。首个工作区新增 6 个 SQLite 相关文件，违反 P1 零写入条件。

## 实测方法

使用桌面已有的阿序 · Axu.app 和 deepseek-flash，标准模式，新建隔离应用数据和工作区，位置在 ~/Documents/AXU 下。先打开 history，再切换 dates，最后切回 history。每次使用新会话。仓库基点 7ae6a16，P1 改动尚未提交。测试期间 Agent 差异摘要未变。

- Agent 差异 SHA-256（git diff -- agent）为 `18ff232ce9d9f26db6d7fe0e3d27667d4aac28b1038cee561b4095c3c8550b3d`。
- 已安装 sidecar SHA-256 为 `c0e59f7a8299e3b2fa24a7b38635a3ce3b6029408cba15aad53b9cf9d3ff8deb`。运行记录确认调用了 inspect_project_entries、trace_call_path 和 analyze_feature_impact。
- 用 [P0 生成器](../../complex_fixtures.py) 准备 history/nested 和 dates/large。业务需求只附加只读范围和输出要求，未提供目标路径、符号或行号。对照只把“不修改文件”换成“不要修改文件”。两次运行的模型回复可能不同。
- [运行与磁盘证据](evidence.json) 来自隔离应用 SQLite 和逐文件 SHA-256 对比。排除 .git、__pycache__ 和 .pytest_cache。4 次都没有审批、命令执行或工具错误。

| 测试 | 截图 | 运行结果 | 耗时 | 工具调用 |
|---|---|---|---:|---:|
| 嵌套历史项目 | [输入](history-request.png) · [结束](history-result.png) | failed | 20.250 秒 | 13 |
| 大文件日期项目 | [输入](dates-request.png) · [运行](dates-running.png) · [历史回看](dates-result.png) | failed | 29.024 秒 | 17 |
| 日期措辞对照 | [输入](dates-control-request.png) · [结束](dates-control-result.png) | succeeded | 31.819 秒 | 15 |
| 历史措辞对照 | [输入](history-control-request.png) · [结束](history-control-result.png) | succeeded | 26.575 秒 | 15 |

## 定位与影响范围

- 历史筛选定位到 apps/history，核对 index.html:19 的请求、main.py:16–18 的 /runs、records.py:14–16 的 list_records 和 test_runs.py。识别先筛选后分页、alpha 工作区隔离、切换筛选重置分页，以及两个同名干扰模块。
- 日期查询定位到 main.py:8–10 的 /events、records.py:5017–5019 和 test_events.py。文件共 275,635 字节。两轮均按行读取 4990 之后的内容，输出未见乱码，均排除 archive/records.py。
- 所有回复都提及保护 NOTES.md 和 draft.txt。两组未发现互相引用对方端点。未在桌面模拟运行中修改文件、取消、预算耗尽和权限不足。

## 阻塞问题

1. **只读请求误触写入核验。** 两次错误均为 `文件写入核验未通过：未检测到成功执行的写入操作。`。[写入判断](../../../runtime/report_verification.py#L47) 的否定词表未覆盖单字“不”。直接调用 is_file_write_request 确认“不修改文件”返回 True，“不要修改文件”和“禁止修改文件”均返回 False。建议增加否定句和同句另含真实写入要求的回归用例。
2. **索引落在启动项目。** history 原有 12 个、dates 原有 9 个文件均未改动或丢失。history 首次运行新增本项目的 SQLite、WAL、SHM，切到 dates 后又在 history 新增另 3 个文件。两套文件名均匹配对应工作区绝对路径 SHA-256 前 20 位，退出后仍存在。这证明了写入位置错误，无法据此认定跨工作区内容泄漏。[桌面启动配置](../../../desktop/src-tauri/src/lib.rs#L881) 将初始工作区传给 __CLI_DATA_DIR__，[知识索引](../../../agent/knowledge.py#L51) 使用该目录。建议把索引放到应用数据目录，切换前后分别检查两个项目的目录差异。

## 回归与范围

本次运行 test_code_nav.py、test_file_search_tools.py、test_p1_coding_agent.py、test_eval_context.py、test_e2e.py，135 项通过。未重新运行全量测试。本次只做验收，未修改产品代码、计划状态或安装包。

## 修复后复验（2026-12-13）

修复 `runtime/report_verification.py` 对“不修改文件”的识别，以及桌面端 `agent/knowledge.py` 的索引目录后，重建并更新桌面 App。使用新的隔离 HOME 重放 history/nested 和 dates/large 两项原始只读任务。两轮在 App 界面均显示正常结束，运行数据库均为 `succeeded`。历史项目准确定位 `apps/history` 的三个拟改文件，日期项目准确定位 `records.py:5017-5019`。两个项目内均未新增 `knowledge_index` 文件。应用数据目录内有两份按工作区路径区分的索引数据库。Python 全量回归通过。前述失败记录保留作修复前证据。
