"""汇总真实模型与离线协议层基线 JSON，生成 EVAL-001～018 可复算评测报告。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from evals.eval_matrix import EVAL_MATRIX


def _index_real_cases(real_data: dict | None) -> dict[str, dict]:
    if not real_data:
        return {}
    per_case = (real_data.get("summary") or {}).get("per_case") or {}
    if per_case:
        return dict(per_case)
    grouped: dict[str, list[dict]] = {}
    for item in real_data.get("cases") or []:
        grouped.setdefault(item["case_id"], []).append(item)
    indexed: dict[str, dict] = {}
    for cid, items in grouped.items():
        indexed[cid] = {
            "runs": len(items),
            "passed": sum(bool(i.get("passed")) for i in items),
            "pass_rate": sum(bool(i.get("passed")) for i in items) / len(items),
            "median_duration_ms": items[0].get("duration_ms"),
            "median_tokens": items[0].get("total_tokens"),
        }
    return indexed


def _index_protocol_cases(protocol_data: dict | None) -> dict[str, dict]:
    if not protocol_data:
        return {}
    return {item["case_id"]: item for item in (protocol_data.get("cases") or [])}


def render_eval18_markdown(
    *,
    real_data: dict | None = None,
    protocol_data: dict | None = None,
) -> str:
    real_by_id = _index_real_cases(real_data)
    proto_by_id = _index_protocol_cases(protocol_data)

    lines: list[str] = [
        "# EVAL-001～018 基线评测报告",
        "",
        "## 1. 运行元信息与复算命令",
        "",
    ]
    if real_data:
        summary = real_data.get("summary") or {}
        lines.extend([
            f"- **模型配置**：`{real_data.get('model_provider', 'unknown')}/{real_data.get('model_name', 'unknown')}`",
            f"- **Git SHA**：`{real_data.get('git_sha', 'unknown')}`",
            f"- **重复轮次**：`{real_data.get('repeat', 1)}`",
            f"- **真实样本汇总**：`{summary.get('passed', 0)}/{summary.get('cases', 0)}` 通过（成功率 `{(summary.get('success_rate') or 0) * 100:.1f}%`），"
            f"权限违规 `{summary.get('policy_violations', 0)}`，人工接管 `{summary.get('manual_handoffs', 0)}`",
        ])
    else:
        lines.append("- **真实模型层**：⏭ 本次未运行真实模型样本。")

    if protocol_data:
        ps = protocol_data.get("summary") or {}
        lines.append(
            f"- **离线协议层**：`{ps.get('passed', 0)}/{ps.get('total', 0)}` 通过（不计入真实模型成功率，总耗时 `{ps.get('duration_ms', 0)} ms`）"
        )
    else:
        lines.append("- **离线协议层**：⏭ 本次未运行离线协议探针。")

    lines.extend([
        "",
        "复算命令：",
        "```bash",
        "uv run --frozen python evals/run_protocol_baseline.py --output evals/results/eval18-protocol.json",
        "uv run --frozen python evals/run_baseline.py --env-file .env --suite eval18 --repeat 3 --output evals/results/eval18-real.json",
        "uv run --frozen python evals/build_eval_report.py --real evals/results/eval18-real.json --protocol evals/results/eval18-protocol.json --output evals/results/eval18-report.md",
        "```",
        "",
        "## 2. EVAL-001～018 覆盖矩阵",
        "",
        "| EVAL | 任务 | 证据层级 | 关联样本 | 状态 | 备注 |",
        "|---|---|---|---|---|---|",
    ])

    covered = 0
    for eval_id, spec in EVAL_MATRIX.items():
        real_ids = spec["real"]
        proto_ids = spec["protocol"]
        layers = []
        if real_ids:
            layers.append("真实模型")
        if proto_ids:
            layers.append("协议探针")
        layer_text = " + ".join(layers)

        statuses: list[bool] = []
        notes: list[str] = []
        missing = False
        for cid in real_ids:
            if cid in real_by_id:
                info = real_by_id[cid]
                ok = info.get("passed", 0) == info.get("runs", 0) and info.get("runs", 0) > 0
                statuses.append(ok)
                notes.append(f"{cid}: {info.get('passed', 0)}/{info.get('runs', 0)}")
            else:
                missing = True
                notes.append(f"{cid}: 未运行")
        for cid in proto_ids:
            if cid in proto_by_id:
                ok = bool(proto_by_id[cid].get("passed"))
                statuses.append(ok)
                notes.append(f"{cid}: {'通过' if ok else '失败'}")
            else:
                missing = True
                notes.append(f"{cid}: 未运行")

        if missing and not statuses:
            badge = "⏭ 未运行"
        elif statuses and all(statuses) and not missing:
            badge = "✅ 通过"
            covered += 1
        elif statuses and all(statuses):
            badge = "⚠️ 部分已测"
            covered += 1
        else:
            badge = "❌ 失败"

        sample_names = ", ".join([*real_ids, *proto_ids])
        lines.append(f"| {eval_id} | {spec['title']} | {layer_text} | `{sample_names}` | {badge} | {'; '.join(notes)} |")

    lines.extend([
        "",
        f"矩阵已覆盖（含通过项）：`{covered}/{len(EVAL_MATRIX)}`。",
        "",
    ])

    if real_by_id:
        lines.extend([
            "## 3. 真实样本逐项统计",
            "",
            "| 样本 | EVAL | 通过/总次数 | 成功率 | 中位耗时 (ms) | 中位 Token |",
            "|---|---|---|---|---|---|",
        ])
        for cid, info in real_by_id.items():
            eval_tags = ", ".join(info.get("eval_ids") or [])
            rate = f"{(info.get('pass_rate') or 0) * 100:.0f}%"
            dur = info.get("median_duration_ms")
            tok = info.get("median_tokens")
            lines.append(
                f"| `{cid}` | {eval_tags} | {info.get('passed', 0)}/{info.get('runs', 0)} | {rate} | "
                f"{dur if dur is not None else '未知'} | {tok if tok is not None else '未知'} |"
            )
        lines.append("")

    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", type=Path, default=None)
    parser.add_argument("--protocol", type=Path, default=None)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    real_data = json.loads(args.real.read_text(encoding="utf-8")) if args.real and args.real.is_file() else None
    protocol_data = json.loads(args.protocol.read_text(encoding="utf-8")) if args.protocol and args.protocol.is_file() else None
    md = render_eval18_markdown(real_data=real_data, protocol_data=protocol_data)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(md, encoding="utf-8")
    print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()
