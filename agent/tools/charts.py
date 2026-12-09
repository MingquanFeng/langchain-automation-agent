"""零依赖 SVG 图表生成工具（柱状图 / 折线图 / 饼图）。

仅使用 Python 标准库生成自包含矢量 SVG 并写入当前工作区，
复用 files.py 的工作区沙箱与原子写入逻辑，并在风险表中登记为 workspace_write。
"""

from __future__ import annotations

import html
import json
import math
from typing import Any

from langchain_core.tools import tool

from . import files as files_mod

MAX_DATA_POINTS = 50
_PALETTE = (
    "#2563eb",
    "#059669",
    "#d97706",
    "#dc2626",
    "#7c3aed",
    "#0891b2",
    "#db2777",
    "#4f46e5",
)


def _parse_series(data_json: str) -> tuple[list[tuple[str, float]] | None, str]:
    try:
        raw: Any = json.loads((data_json or "").strip())
    except json.JSONDecodeError as exc:
        return None, f"data_json 不是合法的 JSON：{exc}"
    if not isinstance(raw, list) or not raw:
        return None, "data_json 必须是非空 JSON 数组，每项包含 label 与 value。"
    if len(raw) > MAX_DATA_POINTS:
        return None, f"数据点数量不能超过 {MAX_DATA_POINTS} 项。"
    series: list[tuple[str, float]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            return None, f"第 {idx + 1} 项必须是对象（{{\"label\": ..., \"value\": ...}}）。"
        label = str(item.get("label", "")).strip()
        val = item.get("value")
        if not label:
            return None, f"第 {idx + 1} 项缺少非空 label。"
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            return None, f"第 {idx + 1} 项的 value 必须是有限数值。"
        series.append((label[:40], float(val)))
    return series, ""


def _fmt_num(value: float) -> str:
    return str(int(value)) if value.is_integer() else f"{value:.2f}".rstrip("0").rstrip(".")


def _render_bar_or_line(
    chart_type: str,
    title: str,
    series: list[tuple[str, float]],
    x_label: str,
    y_label: str,
) -> str:
    width, height = 760, 440
    left, right, top, bottom = 76, 32, 64, 86
    plot_w = width - left - right
    plot_h = height - top - bottom

    values = [v for _, v in series]
    min_v = min(0.0, min(values))
    max_v = max(0.0, max(values))
    if math.isclose(max_v, min_v):
        max_v = min_v + 1.0
    span = max_v - min_v

    def y_pos(val: float) -> float:
        return top + plot_h * (max_v - val) / span

    zero_y = y_pos(0.0)
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        f'<text x="{width / 2:.1f}" y="34" text-anchor="middle" font-family="sans-serif" font-size="18" font-weight="600" fill="#111827">{html.escape(title)}</text>',
    ]

    for i in range(5):
        tick_val = min_v + span * i / 4
        ty = y_pos(tick_val)
        parts.append(f'<line x1="{left}" y1="{ty:.1f}" x2="{width - right}" y2="{ty:.1f}" stroke="#e5e7eb" stroke-width="1"/>')
        parts.append(
            f'<text x="{left - 8}" y="{ty + 4:.1f}" text-anchor="end" font-family="sans-serif" font-size="11" fill="#6b7280">{html.escape(_fmt_num(tick_val))}</text>'
        )

    parts.append(f'<line x1="{left}" y1="{zero_y:.1f}" x2="{width - right}" y2="{zero_y:.1f}" stroke="#374151" stroke-width="1.2"/>')
    parts.append(f'<line x1="{left}" y1="{top}" x2="{left}" y2="{top + plot_h}" stroke="#374151" stroke-width="1.2"/>')

    n = len(series)
    step = plot_w / n
    if chart_type == "bar":
        bar_w = max(8.0, min(48.0, step * 0.6))
        for idx, (label, val) in enumerate(series):
            cx = left + step * (idx + 0.5)
            bx = cx - bar_w / 2
            vy = y_pos(val)
            by = min(vy, zero_y)
            bh = max(1.0, abs(zero_y - vy))
            color = _PALETTE[idx % len(_PALETTE)]
            parts.append(f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" rx="3" fill="{color}"/>')
            val_y = by - 6 if val >= 0 else by + bh + 14
            parts.append(
                f'<text x="{cx:.1f}" y="{val_y:.1f}" text-anchor="middle" font-family="sans-serif" font-size="11" fill="#1f2937">{html.escape(_fmt_num(val))}</text>'
            )
            parts.append(
                f'<text x="{cx:.1f}" y="{top + plot_h + 20}" text-anchor="middle" font-family="sans-serif" font-size="11" fill="#374151">{html.escape(label[:14])}</text>'
            )
    else:
        points: list[tuple[float, float, str, float]] = []
        for idx, (label, val) in enumerate(series):
            cx = left + step * (idx + 0.5)
            cy = y_pos(val)
            points.append((cx, cy, label, val))
        poly = " ".join(f"{cx:.1f},{cy:.1f}" for cx, cy, _, _ in points)
        parts.append(f'<polyline fill="none" stroke="{_PALETTE[0]}" stroke-width="2.5" points="{poly}"/>')
        for cx, cy, label, val in points:
            parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="4" fill="{_PALETTE[0]}" stroke="#ffffff" stroke-width="1.5"/>')
            parts.append(
                f'<text x="{cx:.1f}" y="{cy - 9:.1f}" text-anchor="middle" font-family="sans-serif" font-size="11" fill="#1f2937">{html.escape(_fmt_num(val))}</text>'
            )
            parts.append(
                f'<text x="{cx:.1f}" y="{top + plot_h + 20}" text-anchor="middle" font-family="sans-serif" font-size="11" fill="#374151">{html.escape(label[:14])}</text>'
            )

    if x_label:
        parts.append(
            f'<text x="{left + plot_w / 2:.1f}" y="{height - 16}" text-anchor="middle" font-family="sans-serif" font-size="12" fill="#4b5563">{html.escape(x_label)}</text>'
        )
    if y_label:
        parts.append(
            f'<text x="20" y="{top + plot_h / 2:.1f}" text-anchor="middle" font-family="sans-serif" font-size="12" fill="#4b5563" transform="rotate(-90 20 {top + plot_h / 2:.1f})">{html.escape(y_label)}</text>'
        )
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def _render_pie(title: str, series: list[tuple[str, float]]) -> tuple[str | None, str]:
    if any(v < 0 for _, v in series):
        return None, "饼图不支持负数数据。"
    total = sum(v for _, v in series)
    if total <= 0:
        return None, "饼图数据总和必须大于 0。"

    width, height = 760, 440
    cx, cy, r = 220.0, 235.0, 145.0
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        f'<text x="{width / 2:.1f}" y="34" text-anchor="middle" font-family="sans-serif" font-size="18" font-weight="600" fill="#111827">{html.escape(title)}</text>',
    ]
    angle = -math.pi / 2
    for idx, (label, val) in enumerate(series):
        color = _PALETTE[idx % len(_PALETTE)]
        frac = val / total
        sweep = frac * 2 * math.pi
        if math.isclose(frac, 1.0):
            parts.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{color}"/>')
        elif val > 0:
            x1 = cx + r * math.cos(angle)
            y1 = cy + r * math.sin(angle)
            x2 = cx + r * math.cos(angle + sweep)
            y2 = cy + r * math.sin(angle + sweep)
            large = 1 if sweep > math.pi else 0
            d = f"M {cx:.2f} {cy:.2f} L {x1:.2f} {y1:.2f} A {r:.2f} {r:.2f} 0 {large} 1 {x2:.2f} {y2:.2f} Z"
            parts.append(f'<path d="{d}" fill="{color}" stroke="#ffffff" stroke-width="1.5"/>')
        angle += sweep

        ly = 88 + idx * 24
        if ly < height - 20:
            parts.append(f'<rect x="420" y="{ly - 11}" width="14" height="14" rx="2" fill="{color}"/>')
            parts.append(
                f'<text x="442" y="{ly}" font-family="sans-serif" font-size="12" fill="#1f2937">{html.escape(label[:20])}: {_fmt_num(val)} ({frac * 100:.1f}%)</text>'
            )

    parts.append("</svg>")
    return "\n".join(parts) + "\n", ""


@tool(parse_docstring=True)
def generate_chart(
    path: str,
    chart_type: str,
    title: str,
    data_json: str,
    x_label: str = "",
    y_label: str = "",
) -> str:
    """根据结构化数据生成矢量 SVG 图表文件并保存到工作目录。

    Args:
        path: 目标 SVG 路径（必须以 .svg 结尾，相对于工作目录）。
        chart_type: 图表类型，仅支持 bar（柱状图）、line（折线图）或 pie（饼图）。
        title: 图表标题。
        data_json: JSON 数组字符串，每项形如 {"label": "类别", "value": 12.5}，最多 50 项。
        x_label: 可选横轴说明（仅 bar/line 使用）。
        y_label: 可选纵轴说明（仅 bar/line 使用）。
    """
    kind = (chart_type or "").strip().lower()
    if kind not in {"bar", "line", "pie"}:
        return "chart_type 仅支持 bar、line 或 pie。"
    if not str(path or "").strip().lower().endswith(".svg"):
        return "图表输出路径必须以 .svg 结尾。"

    target, err = files_mod._resolve_writable(path)
    if target is None:
        return err

    series, parse_err = _parse_series(data_json)
    if series is None:
        return parse_err

    clean_title = (title or "").strip()[:100] or "图表"
    if kind == "pie":
        svg, render_err = _render_pie(clean_title, series)
        if svg is None:
            return render_err
    else:
        svg = _render_bar_or_line(kind, clean_title, series, (x_label or "").strip()[:60], (y_label or "").strip()[:60])

    target.parent.mkdir(parents=True, exist_ok=True)
    files_mod._atomic_write(target, svg)
    return (
        f"已生成 {kind} 图表 {target.relative_to(files_mod.workspace_root())}（{len(series)} 项数据，{len(svg)} 字符）；"
        f"绝对路径：{target}"
    )


CHART_TOOLS = [generate_chart]
