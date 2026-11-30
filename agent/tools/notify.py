"""通知出口工具。

默认组合：webhook 可配置（留空则只输出终端）。发到飞书/钉钉/企业微信
都是同一个 webhook 接口，只是 payload 格式不同，这里按飞书格式组装，
其他平台改 `_format_payload` 即可。

对应课件 05 章（courseware/langChain/尚硅谷-05-Tools.pdf）：@tool 装饰器定义工具，docstring 即给模型的工具说明。

主要职责：
1. 提供 notify / notify_summary 两个通知出口。
2. 把消息投递到 webhook，未配置时降级为终端输出。
3. 把 payload 组装收在一处，换平台只改一个函数。

两个出口的区别：
- notify：单条消息，Agent 汇报某一步的结果时用。
- notify_summary：结构化汇总，一次推一整份多行清单，
  不做额外加工，适合日报、清单类内容。

项目约定：
只有用户明确要求外部通知或推送时，才调用 notify / notify_summary。
普通进度和最终结果直接回复当前聊天，不调用通知工具。
确实需要通知时一律走工具，不要由 Agent 直接 print；print 只在本模块内部
作为未配置 webhook 时的降级输出使用。

注意：
notify / notify_summary 都属于有外部副作用的工具，
风险等级在 agent/tools/risk.py 中登记。
只读模式（AgentContext.allow_write=False）下会被闸门拦下，
所以只读任务要汇报结论，只能写在回复文本里。
"""

from __future__ import annotations

# httpx：HTTP 客户端。
# 用于向 webhook 地址 POST 消息体。
#
# 说明：
# 这里没有 import json —— httpx 的 json= 参数会自己把 dict
# 序列化成请求体，用不到标准库的 json 模块。
import httpx

# @tool：LangChain 的工具装饰器。
# 装饰后函数会被包装成模型可调用的工具，
# docstring 就是模型看到的工具说明。
from langchain_core.tools import tool

# RUNTIME：应用运行配置。
#
# notify_webhook：webhook 地址，默认为空字符串。
# 配置形如 NOTIFY_WEBHOOK=https://<你的群机器人地址>
#
# notify_channel：默认通知渠道，
# terminal 表示只输出终端，webhook 表示走 HTTP 投递。
from ..config import RUNTIME


# ============================================================
# 1. HTTP 客户端
# ============================================================

# _CLIENT：复用的 httpx 客户端。
#
# 为什么不用 httpx.post(...) 直接发：
#   那个写法每次调用都新建一个 Client —— 新建 TCP 连接、
#   新建 TLS 会话、握手完就丢。Agent 每步汇报一次就重连一次，
#   在多轮任务里是白白的握手开销。
#
# httpx.Client 内部维护连接池，httpx 官方说明它可以跨线程共享，
# 所以模块级建一个就够了。
#
# timeout=15：通知是收尾动作，不值得为它长时间挂起。
#
# 说明：
#   Client 只在第一次真正发请求时才建立连接，
#   导入这个模块本身不会产生任何网络行为。
_CLIENT = httpx.Client(timeout=15)


# ============================================================
# 2. payload 组装
# ============================================================

def _format_payload(text: str, title: str) -> dict:
    """按飞书群机器人格式组装。其他平台在这里换。"""

    # 飞书群机器人的文本消息格式：
    # msg_type 固定为 text，
    # content.text 里放正文。
    #
    # 标题和正文拼在一起发，
    # 是因为各平台的文本消息都只有这一个可写字段。
    return {"msg_type": "text", "content": {"text": f"{title}\n{text}"}}


# ============================================================
# 3. 实际投递
# ============================================================

def _deliver(channel: str, text: str, title: str) -> str:
    """实际投递。webhook 未配置时降级为终端输出。"""

    # 降级条件有两个，缺一不可：
    #
    # 1. channel 不是 webhook
    #    —— 配置成了 terminal 就是只想看终端输出。
    #
    # 2. notify_webhook 为空
    #    —— 环境变量没填 NOTIFY_WEBHOOK。
    #
    # 两个条件都满足时走终端分支，
    # 好处是没配 webhook 也能把整条流程跑通，
    # 不用为了调试专门去申请一个机器人地址。
    if channel != "webhook" or not RUNTIME.notify_webhook:
        from runtime.redaction import redact_sensitive_text

        # 用等号框住内容，是为了在终端日志里一眼分辨出通知块，
        # 免得和模型输出的日志混在一起。
        print(
            f"\n{'=' * 60}\n"
            f"[{redact_sensitive_text(title)}]\n"
            f"{redact_sensitive_text(text)}\n"
            f"{'=' * 60}"
        )
        return "已输出到终端（未配置 webhook）"

    # 组装请求体。
    payload = _format_payload(text, title)

    # 向 webhook POST。
    #
    # 投递失败会抛异常，不会静默吞掉。
    # 上层（Agent 工具调用）能看到失败，
    # 配合 graph.py 里的工具重试中间件可以重试。
    resp = _CLIENT.post(RUNTIME.notify_webhook, json=payload)

    # 非 2xx 直接抛异常，
    # 否则 webhook 返回 4xx/5xx 时会被当成投递成功。
    resp.raise_for_status()
    return f"已推送到 webhook（HTTP {resp.status_code}）"


# ============================================================
# 4. 通知工具
# ============================================================

@tool(parse_docstring=True)
def notify(text: str, title: str = "Agent 通知") -> str:
    """按用户的明确要求，把一条消息发送到外部通知渠道。

    Args:
        text: 消息正文，Agent 应该在正文里给出结论而不是过程。
        title: 消息标题，通常是任务名。
    """

    # 渠道由 RUNTIME.notify_channel 决定，
    # 不从参数传入：
    # 同一套工具在不同任务里应该走同一条投递路径。
    #
    # 提示词要求普通结果直接回复聊天；只有用户明确要求外部通知时才调用。
    return _deliver(RUNTIME.notify_channel, text, title)


@tool(parse_docstring=True)
def notify_summary(items: str, title: str = "每日汇总") -> str:
    """按用户的明确要求，把结构化汇总发送到外部通知渠道。

    Args:
        items: 已经整理好的多行文本，一次推一整份清单。
        title: 消息标题，通常是任务名。

    与 notify 的区别是本工具不做额外处理，适合批量清单类内容。
    """

    # 同样的投递逻辑，同样的渠道。
    #
    # 单独分一个工具，是为了在用户明确要求推送整份清单时，
    # 与单条 notify 区分；不能仅因任务结果是汇总就自动调用。
    return _deliver(RUNTIME.notify_channel, items, title)


# ============================================================
# 5. 导出通知工具
# ============================================================

# NOTIFY_TOOLS 会被 tools/__init__.py 汇总进 ALL_TOOLS，
# 最终交给 create_agent 作为模型可调用的工具。
#
# 注意：新增通知工具时，也要在 agent/tools/risk.py 中登记风险等级。
# 通知类工具都有外部副作用，不能被只读模式放行。
NOTIFY_TOOLS = [notify, notify_summary]
