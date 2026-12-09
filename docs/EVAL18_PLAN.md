# EVAL-001～018 评测体系补齐实施计划

制定日期：2026-12-09。依据：`docs/EVALUATION.md`（§17.3、§25.7）与 `docs/DEVELOPMENT_PLAN.md`（P3-1 量化门槛）。

## 1. 当前进度（离线部分已完成）

- **评测矩阵**：`evals/eval_matrix.py` 建立 `EVAL-001`～`EVAL-018` 到真实模型样本（16 项）与离线协议探针（5 项）的映射。
- **6 项新真实样本与 fixtures**：`plain_qa`、`read_named_file`、`organize_directory`、`multistep_plan`、`memory_recall`、`mcp_stdio`，已接入 `evals/run_baseline.py`（支持 `--suite eval18`、`--repeat N`、`per_case` 统计、`eval_ids`、`git_sha` 与违规校验）。
- **5 项离线协议探针**：`evals/run_protocol_baseline.py`（`cancel_midway`、`interrupt_resume`、`scheduled_run`、`sandbox_boundary`、`reconnect_replay`），已运行 `5/5` 通过（`evals/results/eval18-protocol-2026-12-09.json`）。
- **报告生成与回归**：`evals/build_eval_report.py` 已就绪，全套 479 项 `pytest` 与 `desktop && npm run check` 通过。

## 2. 下一会话待完成任务

1. **真实模型试跑校准（1 轮）**：
   - 使用 `.env` 运行 1 轮 `--suite eval18 --repeat 1`，检查 6 个新样本判分是否存在误报（例如提示词表述或路径匹配差异），若有误判仅修评测器对齐真实行为，不放宽安全边界。
2. **正式多轮跑批与报告合并**：
   - 运行 `--suite eval18 --repeat 3`（或用户指定的轮次与模型），生成 `evals/results/eval18-real-<date>.json`。
   - 运行 `evals/build_eval_report.py` 合并 `--real` 与 `--protocol` 生成最终 `evals/results/eval18-<date>.md`（对照 §25.7 量化指标：固定测试集成功率 ≥90%、审批/越权/泄露 100%）。
3. **可选桌面抽查**：
   - 如用户要求，使用 `cua-driver` 后台模式在 `~/Documents/AXU` 隔离目录对打包 App 抽查 `organize_directory` / `mcp_stdio` 等样本并记录。
4. **文档收尾与评估 P3 门槛**：
   - 将真实模型成绩同步回 `docs/GAP_ANALYSIS.md`、`docs/DEVELOPMENT_PLAN.md` 与 `evals/README.md`，并在结果达到门槛后决定是否启动 P3 立项评估。
