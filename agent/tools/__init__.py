"""
Agent 工具集合的统一导出入口。

对应课件 05 章（courseware/langChain/尚硅谷-05-Tools.pdf）：@tool 定义工具，docstring 就是给模型看的说明。

主要职责：
1. 汇总文件、结构化编辑、长期记忆和通知工具。
2. 提供 ALL_TOOLS 列表，供 graph.py 注入 create_agent。
3. 作为「Agent 能调用哪些工具」的唯一白名单。

注意：
ALL_TOOLS 是 Agent 能拿到的**全部**工具。
用 @tool 装饰过的函数如果不登记进这里，
模型根本看不到它 —— 工具写好了不登记，等于没写。
"""

# ============================================================
# 1. 导入各工具分组
# ============================================================

# FILE_TOOLS：本地文件读写工具。
# 来自 files.py，全部被沙箱限制在当前 Agent 工作目录内。
from .files import FILE_TOOLS

# EDIT_TOOLS：带 diff 审批、备份和恢复能力的结构化编辑工具。
from .edits import EDIT_TOOLS

# NOTIFY_TOOLS：通知出口工具。
# 来自 notify.py，webhook 未配置时降级为终端输出。
from .notify import NOTIFY_TOOLS

# MEMORY_TOOLS：显式查看、保存、修改和删除长期记忆。
from .memories import MEMORY_TOOLS
from .acceptance import ACCEPTANCE_TOOLS
from .capabilities import CAPABILITY_TOOLS
from .charts import CHART_TOOLS
from .code_nav import CODE_NAV_TOOLS, GIT_WRITE_TOOLS
from .commands import COMMAND_TOOLS
from .deepwiki import DEEPWIKI_TOOLS
from .github_source import GITHUB_SOURCE_TOOLS
from .mcp_tool import MCP_TOOLS
from .ocr import OCR_TOOLS
from .schedule import SCHEDULE_TOOLS
from .subagent import SUBAGENT_TOOLS
from .web import WEB_TOOLS
from .risk import (
    PermissionDecision,
    TOOL_RISK_LEVELS,
    ToolRiskLevel,
    decide_tool_permission,
    validate_tool_risk_levels,
)


# ============================================================
# 2. 汇总全部工具
# ============================================================

# ALL_TOOLS 是传给 create_agent(tools=...) 的列表，
# 也是模型能看到的工具全集。
#
# * 是列表解包：
# 把 FILE_TOOLS、EDIT_TOOLS 和 NOTIFY_TOOLS 里的元素摊平到同一个列表。
#
# 用 *FILE_TOOLS, *NOTIFY_TOOLS 而不是直接拼接 +，
# 是因为 + 只能连接两个列表，解包的方式可以继续加第三组。
ALL_TOOLS = [*FILE_TOOLS, *EDIT_TOOLS, *MEMORY_TOOLS, *CHART_TOOLS, *OCR_TOOLS, *COMMAND_TOOLS, *ACCEPTANCE_TOOLS, *NOTIFY_TOOLS, *DEEPWIKI_TOOLS, *GITHUB_SOURCE_TOOLS, *MCP_TOOLS, *WEB_TOOLS, *CAPABILITY_TOOLS, *CODE_NAV_TOOLS, *GIT_WRITE_TOOLS, *SUBAGENT_TOOLS, *SCHEDULE_TOOLS]

# 启动时校验工具清单和风险登记表完全一致。
# 新增、移除或重命名工具却未同步风险表时，尽早失败，避免权限策略漏项。
validate_tool_risk_levels(ALL_TOOLS)


# ============================================================
# 3. 定义通配符导出列表
# ============================================================

# __all__ 主要控制：
#
# from agent.tools import *
#
# 这种写法会导入哪些名称。
#
# 它不会禁止其他代码显式导入未列出的公开对象。
#
# FILE_TOOLS、EDIT_TOOLS 和 NOTIFY_TOOLS 一并导出，
# 是为了让调用方能只装配某一组工具
# （比如只给只读任务挂文件工具，不给通知工具）。
__all__ = [
    "ALL_TOOLS",
    "FILE_TOOLS",
    "EDIT_TOOLS",
    "MEMORY_TOOLS",
    "CHART_TOOLS",
    "COMMAND_TOOLS",
    "ACCEPTANCE_TOOLS",
    "NOTIFY_TOOLS",
    "DEEPWIKI_TOOLS",
    "GITHUB_SOURCE_TOOLS",
    "MCP_TOOLS",
    "OCR_TOOLS",
    "WEB_TOOLS",
    "CAPABILITY_TOOLS",
    "CODE_NAV_TOOLS",
    "GIT_WRITE_TOOLS",
    "SUBAGENT_TOOLS",
    "SCHEDULE_TOOLS",
    "TOOL_RISK_LEVELS",
    "ToolRiskLevel",
    "PermissionDecision",
    "decide_tool_permission",
    "validate_tool_risk_levels",
]


# ============================================================
# 4. 使用示例
# ============================================================

# 默认装配（graph.py 的做法）：
#
# from .tools import ALL_TOOLS
#
# agent = create_agent(
#     model=model,
#     tools=ALL_TOOLS,
# )
#
# 只装配文件工具：
#
# from agent.tools import FILE_TOOLS
#
# agent = create_agent(model=model, tools=FILE_TOOLS)
#
# 注意：
# 新增工具时，除了登记进 ALL_TOOLS，
# 还要在 risk.py 中声明风险等级。
# 模块导入时会自动检查两份清单是否一致。
