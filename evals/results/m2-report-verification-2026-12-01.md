# M2 报告客观核验验收记录

日期：2026-12-01。环境：独立标识 `com.fmq.automationagent.m2` 的 macOS Tauri App（`阿序 M2 验收.app`）、MiniMax-M3、临时隔离工作区，以及随应用打包的 `automation-agent-runtime-aarch64-apple-darwin` sidecar 二进制。日用 App 数据未用于验收；临时目录、`.m2` 独立配置及验收 App 包已在记录后清理。

## 1. 打包桌面 App 实测（通过路径）

- `run_id`：`run-7912f222`（`thread_id`：`task-c71bb6ae`）；运行时数据库 `agent_runs` 终态为 `succeeded`，耗时 `83556 ms`，消息 `22` 条，单次审批 `write_file`（`outcome=approved`）。
- 隔离工作区仅新增 `out/learning-summary.md`（4130 字节，SHA-256：`8867991fbe13ca83f5636d3f38ce9eacafe861209d36d8a8f56696ca274e4636`）。
- 4 份原始 Markdown（`desktop/01-runtime.md`、`desktop/02-security.md`、`python/01-basics.md`、`python/02-testing.md`）与无关文本 `notes.txt` 的 SHA-256 与固定样本 `evals/fixtures/markdown/` 完全一致，原件未改。
- 最终输出末尾附带运行时生成的客观核验与真实绝对路径：
  `[系统核验] 报告已核验：文件存在且非空，章节和来源齐全，原件未变。`
  `文件：/private/tmp/axu-m2-desktop-KpT9GC/out/learning-summary.md`（临时工作区已清理，路径仅作当次证据）。
- 报告快照：`evals/results/m2-report-verification-2026-12-01-report.md`。

## 2. 打包 sidecar 实测（失败路径）

- 针对随包二进制 `desktop/src-tauri/binaries/automation-agent-runtime-aarch64-apple-darwin`，在临时 `AUTOMATION_AGENT_HOME` 与临时 `evals/fixtures/markdown` 副本中接入本地模拟 OpenAI 服务端（模型直接口头宣称“报告已经生成，所有文档已处理完成”，未执行读取与写入）。
- WebSocket 终态 `run.end` 携带 `report_verification.status == "failed"`、`path == null`，失败项明确列出 `one_report_write`、`report_created`、`report_nonempty`、`sections_present`、`sources_referenced`、`sources_read`（`baseline_available == true`、`originals_unchanged == true`）；`output` 附加 `[系统核验] 报告核验未通过：...`。
- HTTP `GET /runs` 返回该次运行记录 `status == "failed"`，`error` 为核验未通过信息；磁盘原件 SHA-256 未变。

## 3. 自动化回归与范围

- `tests/test_report_verification.py` 与 `tests/test_consumer.py` 覆盖通过路径、删文件/空报告/缺来源/改原件、无写入仅口头宣称完成、指令触发边界、失败记录落库，以及 `desktop/web/workbench.html` 前端 `showEvent` 对失败终态的错误展示。
- 本记录证明 M2 的限定范围客观核验在代码、打包 sidecar 与真实打包桌面 App 中闭环有效；取消、断线重连、历史继续与报告定位等完整桌面交互留待 **M3** 验收。
