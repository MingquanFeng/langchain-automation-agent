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
import os
import subprocess
import sys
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

VALID_NOTIFY_CHANNELS = frozenset({"terminal", "desktop", "webhook", "all"})
VALID_WEBHOOK_FORMATS = frozenset({"feishu", "dingtalk", "wecom", "slack"})


def _format_payload(text: str, title: str, fmt: str | None = None) -> dict:
    """按配置平台组装 Webhook 消息体（默认飞书格式）。"""
    kind = (fmt or getattr(RUNTIME, "notify_webhook_format", "feishu") or "feishu").strip().lower()
    merged = f"{title}\n{text}" if title else text
    if kind in {"dingtalk", "wecom"}:
        return {"msgtype": "text", "text": {"content": merged}}
    if kind == "slack":
        return {"text": merged}
    return {"msg_type": "text", "content": {"text": merged}}


def _print_terminal(title: str, text: str) -> None:
    from ..redaction import redact_sensitive_text

    print(
        f"\n{'=' * 60}\n"
        f"[{redact_sensitive_text(title)}]\n"
        f"{redact_sensitive_text(text)}\n"
        f"{'=' * 60}"
    )


def _deliver_desktop(title: str, text: str) -> bool:
    """发送本地系统通知并向流式前端发射 notify.sent 事件。"""
    from ..redaction import redact_sensitive_text

    clean_title = "".join(c for c in redact_sensitive_text(title or "阿序通知") if ord(c) >= 32)[:120].strip() or "阿序通知"
    clean_body = "".join(c for c in redact_sensitive_text(text or "") if ord(c) >= 32)[:300].strip()
    try:
        from langgraph.config import get_stream_writer

        writer = get_stream_writer()
        if callable(writer):
            writer({"type": "notify.sent", "title": clean_title, "text": clean_body})
    except Exception:
        pass
    if sys.platform == "darwin" and os.getenv("AUTOMATION_AGENT_TEST_MODE") != "1":
        try:
            res = subprocess.run(
                [
                    "/usr/bin/osascript",
                    "-e",
                    "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                    "--",
                    clean_title,
                    clean_body or clean_title,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            return res.returncode == 0
        except Exception:
            return False
    return False


# ============================================================
# 3. 实际投递
# ============================================================

def _deliver(
    channel: str,
    text: str,
    title: str,
    *,
    webhook_url: str | None = None,
    webhook_format: str | None = None,
) -> str:
    """实际投递。支持 terminal / desktop / webhook / all，未配置 webhook 时降级。"""
    ch = (channel or "terminal").strip().lower()
    url = (RUNTIME.notify_webhook if webhook_url is None else webhook_url).strip()
    fmt = (
        getattr(RUNTIME, "notify_webhook_format", "feishu")
        if webhook_format is None
        else webhook_format
    )

    if ch == "desktop":
        _print_terminal(title, text)
        _deliver_desktop(title, text)
        return "已发送桌面系统通知"

    if ch == "all":
        _print_terminal(title, text)
        _deliver_desktop(title, text)
        if not url:
            return "已发送桌面系统通知（未配置 webhook）"
        payload = _format_payload(text, title, fmt)
        resp = _CLIENT.post(url, json=payload)
        resp.raise_for_status()
        return f"已发送桌面系统通知并推送到 webhook（HTTP {resp.status_code}）"

    if ch != "webhook" or not url:
        _print_terminal(title, text)
        return "已输出到终端（未配置 webhook）"

    payload = _format_payload(text, title, fmt)
    resp = _CLIENT.post(url, json=payload)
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
