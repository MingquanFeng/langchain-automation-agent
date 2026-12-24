"""只读度量脚本：分析 P9 复杂开发评测结果中的 token 构成与耗时分布。

用法：
    .venv/bin/python evals/analyze_p9_efficiency.py
    .venv/bin/python evals/analyze_p9_efficiency.py --out evals/results/p9-efficiency-report-2026-12-23.md
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def build_report(data: dict[str, Any]) -> str:
    """从 p9-flash-v4.json 等评测产物生成精简 Markdown 效率分析报告。"""
    live: list[dict[str, Any]] = list(data.get("live") or [])
    model_name = f"{data.get('provider', 'unknown')}/{data.get('model', 'unknown')}"
    lines = [
        "# P9 复杂开发效率与 Token 度量报告",
        "",
        f"- 模型：`{model_name}` | commit：`{data.get('commit', '-')}` | 样本数：{len(live)}",
        "",
        "| 样本 | 状态 | 交付 | 总耗时(s) | 模型等待(s) | 工具耗时(ms) | 模型调用 | 工具调用 | Input Tokens | Cached Tokens | 命中率 | Output Tokens | 单次平均 Input |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    total_model_ms = 0
    total_tool_ms = 0
    total_in = 0
    total_cached = 0
    cached_in_denom = 0
    total_out = 0
    total_calls = 0
    missing_usage = 0
    for idx, item in enumerate(live, start=1):
        raw_usage = item.get("usage")
        dur_s = (item.get("duration_ms") or 0) / 1000.0
        if raw_usage is None:
            missing_usage += 1
            lines.append(
                f"| {item.get('case', '?')}-{item.get('sample', idx)} "
                f"| {item.get('status', '?')} "
                f"| {'是' if item.get('delivered') else '否'} "
                f"| {dur_s:.1f} | — | — | — | — | — | — | — | — | — |"
            )
            continue
        usage = raw_usage
        m_ms = int(usage.get("model_duration_ms") or 0)
        t_ms = int(usage.get("tool_duration_ms") or 0)
        m_calls = int(usage.get("model_calls") or 0)
        t_calls = int(usage.get("tool_calls") or 0)
        in_tok = int(usage.get("input_tokens") or 0)
        raw_cached = usage.get("cached_tokens")
        out_tok = int(usage.get("output_tokens") or 0)
        avg_in = round(in_tok / m_calls) if m_calls else 0
        if isinstance(raw_cached, int) and raw_cached >= 0 and in_tok > 0:
            cached_str = f"{raw_cached:,}"
            hit_str = f"{raw_cached / in_tok:.1%}"
            total_cached += raw_cached
            cached_in_denom += in_tok
        else:
            cached_str = "—"
            hit_str = "—"
        total_model_ms += m_ms
        total_tool_ms += t_ms
        total_in += in_tok
        total_out += out_tok
        total_calls += m_calls
        lines.append(
            f"| {item.get('case', '?')}-{item.get('sample', idx)} "
            f"| {item.get('status', '?')} "
            f"| {'是' if item.get('delivered') else '否'} "
            f"| {dur_s:.1f} | {m_ms / 1000.0:.1f} | {t_ms} "
            f"| {m_calls} | {t_calls} | {in_tok:,} | {cached_str} | {hit_str} | {out_tok:,} | {avg_in:,} |"
        )

    total_ms = max(total_model_ms + total_tool_ms, 1)
    total_tok = max(total_in + total_out, 1)
    avg_call_in = round(total_in / total_calls) if total_calls else 0
    missing_note = f"（另有 {missing_usage} 个样本因超时/异常未回传 `usage`，表中以 `—` 标记）" if missing_usage else ""
    cache_note = (
        f"，前缀缓存总命中 **{total_cached / cached_in_denom:.1%}**（{total_cached:,} / {cached_in_denom:,}）"
        if cached_in_denom > 0
        else "（未回传 `cached_tokens`）"
    )
    lines.extend([
        "",
        "## 核心瓶颈结论",
        "",
        f"- **耗时分布**：模型等待占 **{total_model_ms / total_ms:.1%}**（工具执行仅 {total_tool_ms} ms），长任务 600s 超时主要源于模型轮次多与单轮响应慢。{missing_note}",
        f"- **Token 分布**：`input_tokens` 占 **{total_in / total_tok:.1%}**（{total_in:,} / {total_tok:,}），平均每次模型调用输入 **{avg_call_in:,}** tokens{cache_note}。",
        "",
        "## 可落地优化优先级",
        "",
        "1. 提高前缀缓存命中率（保持 `system_message` 与单次 Run 内工具 schema 稳定——已由工具分流 + Top-5 收紧覆盖）。",
        "2. 减少重复读取与无效探索轮次（结合 `file_digests` 摘要与更早的 `ClearToolUsesEdit`）。",
        "3. 对超时样本重点观测 `model_calls` 上限与供应商首包延迟，避免盲目拉大单次上下文。",
        "",
    ])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="分析 P9 复杂开发评测效率")
    parser.add_argument(
        "--input",
        type=Path,
        default=Path("evals/results/p9-flash-v4.json"),
        help="输入 JSON 文件路径",
    )
    parser.add_argument("--out", type=Path, default=None, help="可选：输出 Markdown 报告路径")
    args = parser.parse_args()

    data = json.loads(args.input.read_text(encoding="utf-8"))
    report = build_report(data)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding="utf-8")
        print(f"已写入报告: {args.out}")
    else:
        print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
