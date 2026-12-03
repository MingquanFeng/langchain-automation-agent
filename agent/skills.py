"""按本轮用户指令加载内置 Skill；CSV 内容只作为数据，不参与选择。"""

from __future__ import annotations

import re
from pathlib import Path


# 当前只登记经过项目审查的内置 Skill。名称与简介可供后续发现入口复用；
# 不扫描工作区或外部目录，避免文件内容自行获得系统指令权限。
AVAILABLE_SKILLS = {
    "csv_analysis": "分析工作目录内的 UTF-8 CSV，逐页核对数据后生成分析结论或报告。",
}
_CSV_TASK = re.compile(r"csv|\.csv", re.IGNORECASE)
_ANALYSIS_TASK = re.compile(r"分析|统计|汇总|报告|趋势|analy[sz]e|summary|report", re.IGNORECASE)
_CSV_SKILL = Path(__file__).with_name("skills") / "csv_analysis" / "SKILL.md"


def skill_context_for(instruction: str) -> str:
    """仅在用户本轮明确提出 CSV 分析任务时，读取并返回内置说明。"""
    if not (_CSV_TASK.search(instruction) and _ANALYSIS_TASK.search(instruction)):
        return ""
    # 打包资源缺失时不伪称已加载 Skill；现有工具仍能正常使用。
    try:
        content = _CSV_SKILL.read_text(encoding="utf-8")
    except OSError:
        return ""
    return f"\n\n[已加载 Skill：csv_analysis]\n{content}"
