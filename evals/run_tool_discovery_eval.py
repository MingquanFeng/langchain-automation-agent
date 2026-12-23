"""工具智能发现（search_tools）离线召回与 schema 开销评测脚本。

度量纯 BM25 基线（未启用 Embedding）在 30 条自然语言意图样本上的：
- Hit@1 / Hit@3 / Hit@5 / Hit@8
- MRR（平均倒数排名）
- 单次解锁工具的平均/最大 tool_schema_chars 增量开销

用法：
    .venv/bin/python evals/run_tool_discovery_eval.py
    .venv/bin/python evals/run_tool_discovery_eval.py --json-out evals/results/tool-discovery-2026-12-23.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.context import AgentContext
from agent.middleware.custom import _tool_schema_chars
from agent.tools import ALL_TOOLS
from agent.tools.capabilities import search_tools

_TOOL_LINE_RE = re.compile(r"^- ([a-zA-Z0-9_]+) \[")

# 30 条覆盖办公、OCR、图表、联网、文件/备份、代码/Git、记忆、通知与扩展能力的自然语言样本。
# 格式：(query, expected_tool_names)
EVAL_CASES: list[tuple[str, tuple[str, ...]]] = [
    ("读取 Excel 表格数据", ("read_xlsx",)),
    ("生成 xlsx 汇总表", ("write_xlsx",)),
    ("查看 Word 文档内容", ("read_docx",)),
    ("创建 docx 报告", ("write_docx",)),
    ("解析 PDF 文本", ("read_pdf",)),
    ("读取 CSV 销售数据", ("read_csv",)),
    ("提取扫描图片文字", ("ocr_document",)),
    ("识别截图中的汉字", ("ocr_document",)),
    ("生成柱状图可视化", ("generate_chart",)),
    ("画一张 SVG 图表", ("generate_chart",)),
    ("联网搜索最新资料", ("web_search",)),
    ("抓取网页正文内容", ("fetch_web_page",)),
    ("查看 GitHub 源码文件", ("github_source",)),
    ("向 DeepWiki 提问仓库结构", ("deepwiki_question", "deepwiki_structure")),
    ("读取文件内容", ("read_file",)),
    ("查看文件历史备份", ("list_file_backups",)),
    ("从备份恢复被改坏的文件", ("restore_file_backup",)),
    ("复制单个文件", ("copy_file",)),
    ("移动或重命名文件", ("move_file",)),
    ("删除不需要的文件", ("delete_file",)),
    ("查看代码文件结构大纲", ("code_outline",)),
    ("查找函数或类符号定义", ("find_symbol",)),
    ("查看当前 git 改动差异", ("git_diff",)),
    ("查看 git 提交历史记录", ("git_log",)),
    ("创建一次 git 提交", ("git_commit",)),
    ("新建或切换 git 分支", ("git_branch",)),
    ("保存一条长期记忆偏好", ("save_memory",)),
    ("查看已保存的记忆", ("list_memories",)),
    ("发送外部通知推送", ("notify", "notify_summary")),
    ("安装自定义 Skill 技能", ("install_skill",)),
    ("配置外部 MCP 服务", ("configure_mcp_server",)),
]


def _extract_ranked_tool_names(output: str) -> list[str]:
    names: list[str] = []
    for line in str(output or "").splitlines():
        m = _TOOL_LINE_RE.match(line.strip())
        if m:
            names.append(m.group(1))
    return names


def run_eval(*, mode: str = "bm25") -> dict[str, Any]:
    """运行全部离线召回样本并返回聚合指标与逐条明细。

    mode: "bm25"（默认，强制关闭 Embedding）或 "hybrid"（保留当前 TOOL_EMBEDDING_MODEL）。
    """
    from agent import config as config_mod

    tools_by_name = {t.name: t for t in ALL_TOOLS}
    prev_emb = os.environ.pop("TOOL_EMBEDDING_MODEL", None) if mode == "bm25" else os.environ.get("TOOL_EMBEDDING_MODEL")
    prev_disabled = config_mod.RUNTIME.disabled_tool_groups
    object.__setattr__(config_mod.RUNTIME, "disabled_tool_groups", ())
    details: list[dict[str, Any]] = []
    try:
        for query, expected in EVAL_CASES:
            ctx = AgentContext(task_name="eval-tool-discovery")
            out = search_tools.func(query=query, runtime=SimpleNamespace(context=ctx))
            ranked = _extract_ranked_tool_names(out)
            first_rank: int | None = None
            for idx, name in enumerate(ranked, start=1):
                if name in expected:
                    first_rank = idx
                    break
            unlocked_objs = [tools_by_name[n] for n in sorted(ctx.unlocked_tools) if n in tools_by_name]
            schema_chars = _tool_schema_chars(unlocked_objs)
            details.append({
                "query": query,
                "expected": list(expected),
                "ranked": ranked,
                "first_rank": first_rank,
                "hit_1": first_rank == 1,
                "hit_3": first_rank is not None and first_rank <= 3,
                "hit_5": first_rank is not None and first_rank <= 5,
                "hit_8": first_rank is not None and first_rank <= 8,
                "reciprocal_rank": round(1.0 / first_rank, 4) if first_rank else 0.0,
                "unlocked_count": len(unlocked_objs),
                "unlocked_schema_chars": schema_chars,
            })
    finally:
        object.__setattr__(config_mod.RUNTIME, "disabled_tool_groups", prev_disabled)
        if mode == "bm25" and prev_emb is not None:
            os.environ["TOOL_EMBEDDING_MODEL"] = prev_emb

    total = len(details)
    schema_list = [d["unlocked_schema_chars"] for d in details]
    return {
        "mode": "bm25_offline" if mode == "bm25" else "hybrid_embedding",
        "total_cases": total,
        "hit_at_1": round(sum(1 for d in details if d["hit_1"]) / total, 4),
        "hit_at_3": round(sum(1 for d in details if d["hit_3"]) / total, 4),
        "hit_at_5": round(sum(1 for d in details if d["hit_5"]) / total, 4),
        "hit_at_8": round(sum(1 for d in details if d["hit_8"]) / total, 4),
        "mrr": round(sum(d["reciprocal_rank"] for d in details) / total, 4),
        "avg_unlocked_count": round(sum(d["unlocked_count"] for d in details) / total, 2),
        "avg_unlocked_schema_chars": round(sum(schema_list) / total, 1),
        "max_unlocked_schema_chars": max(schema_list) if schema_list else 0,
        "missed_or_low_rank": [
            d for d in details if d["first_rank"] is None or d["first_rank"] > 3
        ],
        "details": details,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="运行工具智能发现离线召回评测")
    parser.add_argument("--mode", choices=("bm25", "hybrid"), default="bm25", help="bm25 或 hybrid（使用当前 TOOL_EMBEDDING_*）")
    parser.add_argument("--json-out", type=Path, default=None, help="可选：保存 JSON 报告路径")
    args = parser.parse_args()

    report = run_eval(mode=args.mode)
    print(
        f"样本数: {report['total_cases']} | "
        f"Hit@1: {report['hit_at_1']:.1%} | "
        f"Hit@3: {report['hit_at_3']:.1%} | "
        f"Hit@5: {report['hit_at_5']:.1%} | "
        f"Hit@8: {report['hit_at_8']:.1%} | "
        f"MRR: {report['mrr']:.4f}"
    )
    print(
        f"平均解锁工具数: {report['avg_unlocked_count']} | "
        f"平均 schema 增量: {report['avg_unlocked_schema_chars']} chars | "
        f"最大 schema 增量: {report['max_unlocked_schema_chars']} chars"
    )
    if report["missed_or_low_rank"]:
        print("未进入 Top-3 的样本:")
        for item in report["missed_or_low_rank"]:
            print(
                f"  - [{item['first_rank']}] {item['query']} "
                f"| expected={item['expected']} | got={item['ranked'][:5]}"
            )
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入报告: {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
