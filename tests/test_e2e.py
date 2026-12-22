"""
端到端测试：工具、Agent 装配、工具调用链、只读闸门、记忆、沙箱边界。

主要职责：
1. 守住 agent/ 层对外的行为契约。
2. 把调试时踩过的坑固化成回归用例，坑不会二次踩。
3. 全部用假模型跑，不调真实 API、不花钱、不限流。

为什么用假模型：
- 真实模型输出不确定，断言没法写死；
- 真实模型有额度限制，全量跑一遍要花钱；
- 假模型能精确编排「每一轮该说什么」，
  出错时直接定位到第几轮，不用猜。

注意：
FakeListChatModel 不支持 tool_calls（bind_tools 未实现），
要测工具调用链必须用 GenericFakeChatModel，它接受一个 AIMessage 迭代器。
"""

from __future__ import annotations

# 标准库：json 核对文件值类型；sys / pathlib 处理导入路径。
import json
import sys
import shutil
from pathlib import Path
from types import SimpleNamespace

# pytest：测试框架，本文件用它做参数化（parametrize）。
import pytest

# 把项目根目录插到 sys.path 最前面。
# 这样不管从哪个目录跑 pytest，都能 import 到 agent / runtime 包。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 第三方库：
# GenericFakeChatModel：可编排输出的假模型，支持 tool_calls。
# AIMessage / HumanMessage / ToolMessage：agent 循环里的三种消息类型，
#   测试靠 isinstance 区分它们各自扮演的角色。
# InMemorySaver：进程内存版 Checkpointer，用完即弃，
#   不会往 data/memory.sqlite 里落东西。
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

# 项目内部：
# AgentContext：单次调用的运行时上下文，写权限 allow_write 在里面。
# build_agent：装配 Agent 的唯一入口。
# ALL_TOOLS：最终注入 create_agent 的全部工具清单。
# SANDBOX：文件工具允许触碰的根目录，也就是 data/。
from agent.context import AgentContext
from agent.graph import build_agent
from agent.memory import save_memory_record
from agent.tools import ALL_TOOLS
from agent.tools.files import SANDBOX
from agent.workspace import workspace_scope


# 辅助：把「模型每一轮该说什么」编排成脚本。
#
# 真实模型不可预测，假模型才让测试有确定的断言。
# 下面这几个辅助函数就是这套编排的基础零件。


def make_model(*responses: AIMessage) -> "ToolCapableFakeModel":
    """把固定的 AIMessage 序列喂给假模型。

    必须实现 bind_tools —— BaseChatModel.bind_tools 默认抛 NotImplementedError，
    而任何带工具的 agent 都会走到这里。
    """
    return ToolCapableFakeModel(messages=iter(responses))


class ToolCapableFakeModel(GenericFakeChatModel):
    """支持 bind_tools 的假模型。

    GenericFakeChatModel 自带的 bind_tools 是空的，
    一旦 agent 走「把工具描述绑到模型上」这一步就会抛
    NotImplementedError，所以这里必须覆写。
    """

    def bind_tools(self, tools, **kwargs):
        return self


def tool_call(name: str, args: dict, call_id: str = "c1") -> AIMessage:
    """构造一条「模型决定调用工具」的 AIMessage。

    type="tool_call" 不能省 —— 少了它 LangChain 认不出这是工具调用请求，
    agent 图也就不会去执行对应工具。

    call_id 是工具调用与工具结果之间的关联键：
    闸门补的 ToolMessage 要靠它对上号。
    """
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}])


# ---------- 1. 工具可调用性 ----------

# 守住「每个 @tool 装饰过的函数都能被正常调用」这条底线。
# 参数化跑一遍 ALL_TOOLS，任何一个工具抛异常或返回非字符串都会红。


@pytest.mark.parametrize("tool", ALL_TOOLS, ids=lambda t: t.name)
def test_tool_is_callable(tool, tmp_path, monkeypatch):
    """每个工具都能被 invoke，且返回字符串（而不是抛异常）。"""
    # 文件类工具统一落到 pytest 临时目录，测试结束后自动清理，不污染项目 data/。
    from agent.tools import files as files_mod

    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path.resolve())
    args = {
        "path": "probe.txt",
        "content": "hello",
        "data": {"a": 1},
        "data_json": '{"a":1}',
        "markdown": "# probe",
        "sheets": [{"name": "S1", "headers": ["k"], "rows": [[1]]}],
        "pattern": "*",
        "query": "probe",
        "old_text": "hello",
        "new_text": "world",
        "backup_id": "20000101T000000Z-000000000000",
        "source": "probe.txt",
        "destination": "probe_copy.txt",
        "text": "t",
        "title": "x",
        "items": "y",
        "scope": "project",
        "memory_type": "preference",
        "memory_id": "mem_00000000000000000000000000000000",
    }
    if tool.name in {"list_memories", "save_memory", "delete_memory"}:
        # ToolRuntime 只会在真实 ToolNode 中自动注入；直接调用工具函数时
        # 使用临时 InMemoryStore 构造最小替身，避免测试写入真实长期记忆。
        memory_args = {"runtime": SimpleNamespace(store=InMemoryStore())}
        if tool.name == "list_memories":
            memory_args["scope"] = "project"
        elif tool.name == "save_memory":
            memory_args.update({
                "content": "测试偏好",
                "scope": "project",
                "memory_type": "preference",
            })
        else:
            memory_args.update({
                "memory_id": "mem_00000000000000000000000000000000",
                "scope": "project",
            })
        result = tool.func(**memory_args)
    elif tool.name == "run_command":
        # 命令工具需要运行上下文与审计库；用内存替身避免该枚举测试写入真实历史。
        class _AuditStore:
            def start_command_execution(self, **_kwargs):
                return 1

            def finish_command_execution(self, *_args, **_kwargs):
                return None

        import runtime.storage as storage_mod

        monkeypatch.setattr(storage_mod, "get_runtime_store", lambda: _AuditStore())
        result = tool.func(
            argv=["git", "status", "--short"],
            cwd=".",
            timeout_seconds=10,
            runtime=SimpleNamespace(context=AgentContext(), tool_call_id="probe-command"),
        )
    elif tool.name == "install_python_dependency":
        # 枚举测试所在目录没有 .venv，应安全返回未安装，不接触网络或真实环境。
        result = tool.func(
            package="pytest", version="9.2.0",
            runtime=SimpleNamespace(context=AgentContext(), tool_call_id="probe-install"),
        )
    elif tool.name == "github_source":
        # 全工具枚举只验证调用契约；专项测试验证实际请求与返回边界。
        result = tool.invoke({"repo_name": "invalid", "ref": "v1", "path": "a.py"})
    elif tool.name in {"deepwiki_structure", "deepwiki_question"}:
        # 全工具枚举只验证调用契约；联网与返回格式另由 MCP 专项测试覆盖。
        from agent.tools import deepwiki as deepwiki_mod

        async def fake_query(*_args):
            return "公开仓库文档"

        monkeypatch.setattr(deepwiki_mod, "_call_deepwiki", fake_query)
        call_args = {"repo_name": "modelcontextprotocol/python-sdk"}
        if tool.name == "deepwiki_question":
            call_args["question"] = "工具如何注册？"
        result = tool.invoke(call_args)
    elif tool.name == "call_mcp_tool":
        result = tool.invoke({"server_name": "unconfigured_probe", "tool_name": "ping", "arguments_json": "{}"})
    elif tool.name == "read_mcp_resource":
        result = tool.invoke({"server_name": "unconfigured_probe", "uri": "file:///probe.md"})
    elif tool.name == "get_mcp_prompt":
        result = tool.invoke({"server_name": "unconfigured_probe", "prompt_name": "probe", "arguments_json": "{}"})
    elif tool.name == "generate_chart":
        result = tool.invoke({
            "path": "probe.svg",
            "chart_type": "bar",
            "title": "probe",
            "data_json": '[{"label": "a", "value": 1}]',
        })
    elif tool.name == "ocr_document":
        result = tool.invoke({"path": "missing.png"})
    elif tool.name == "web_search":
        result = tool.invoke({"query": ""})
    elif tool.name == "fetch_web_page":
        result = tool.invoke({"url": "http://127.0.0.1/blocked"})
    elif tool.name == "install_skill":
        import agent.skills as skills_mod

        monkeypatch.setattr(skills_mod, "APP_HOME", tmp_path.resolve())
        result = tool.invoke({
            "skill_id": "probe_skill",
            "source": "workspace",
            "content": "# Probe Skill\nOnly for contract check.",
            "enabled": False,
        })
    elif tool.name == "configure_mcp_server":
        import agent.mcp as mcp_mod

        monkeypatch.setattr(mcp_mod, "APP_HOME", tmp_path.resolve())
        result = tool.invoke({
            "name": "probe_mcp",
            "transport": "streamable_http",
            "url": "https://example.com/mcp",
            "headers": {"Authorization": "${PROBE_MCP_TOKEN}"},
            "enabled": False,
        })
    elif tool.name == "inspect_project_entries":
        result = tool.invoke({})
    elif tool.name == "trace_call_path":
        result = tool.invoke({"query": "/probe"})
    elif tool.name == "analyze_feature_impact":
        result = tool.invoke({"queries": ["/probe"]})
    elif tool.name == "code_outline":
        result = tool.invoke({"path": "missing.py"})
    elif tool.name == "batch_search_text":
        result = tool.invoke({"queries": ["probe"]})
    elif tool.name == "git_status":
        result = tool.invoke({})
    elif tool.name == "git_diff":
        result = tool.invoke({})
    elif tool.name == "git_log":
        result = tool.invoke({})
    elif tool.name == "git_stage":
        result = tool.invoke({"paths": ["probe.txt"]})
    elif tool.name == "git_commit":
        result = tool.invoke({"message": "probe commit"})
    elif tool.name == "git_branch":
        result = tool.invoke({"action": "list"})
    elif tool.name == "explore_codebase":
        result = tool.invoke({"task": ""})
    elif tool.name == "review_changes":
        import agent.tools.subagent as subagent_mod

        class _FakeReviewer:
            def invoke(self, *_args, **_kwargs):
                return {"messages": [AIMessage(content="probe review ok")]}

        monkeypatch.setattr(subagent_mod, "_build_reviewer_agent", lambda: _FakeReviewer())
        result = tool.invoke({"focus": "probe"})
    elif tool.name in {"edit_file", "edit_files", "restore_file_backup"}:
        if tool.name == "edit_files":
            args["edits"] = [{"path": "probe.txt", "old_text": "hello", "new_text": "world"}]
        result = tool.invoke({
            "name": tool.name,
            "args": args,
            "id": "probe-call",
            "type": "tool_call",
        })
        result = result.content
    else:
        result = tool.invoke(args)
    assert isinstance(result, str)


# ---------- 2. Agent 装配 ----------

# 守住「中间件栈不许被悄悄改薄」：
# 限次、重试、待办、上下文清理，外加三个自定义中间件，
# 少任何一个都会让某项能力无声失效。


def test_agent_builds_with_full_middleware_stack():
    """中间件清单保持完整：限次、重试、待办、上下文清理、自定义三者都在。"""
    import agent.graph as graph_mod
    from langchain.agents.middleware import TodoListMiddleware

    agent = build_agent(model=make_model(AIMessage(content="ok")), checkpointer=InMemorySaver())
    assert agent is not None

    assembled = [
        *graph_mod.LIMITS,
        *graph_mod.RETRY,
        graph_mod.TODO,
        graph_mod.CONTEXT_EDITING,
        *graph_mod.CUSTOM_MIDDLEWARE,
    ]
    names = {type(m).__name__ for m in assembled}
    for expected in [
        "ModelCallLimitMiddleware",
        "ToolCallLimitMiddleware",
        "ModelRetryMiddleware",
        "ToolRetryMiddleware",
        "ContextEditingMiddleware",
        "TaskGateMiddleware",
        "ContextInjectionMiddleware",
        "TimingMiddleware",
    ]:
        assert expected in names, f"缺少中间件 {expected}"
    assert isinstance(graph_mod.TODO, TodoListMiddleware)


# ---------- 3. 工具调用链真的执行 ----------

# 守住「模型说要调工具 → 工具真的跑了 → 文件真的落盘」这条完整链路，
# 而不是模型回一句「我写好了」就结束。


def test_write_tool_actually_runs(tmp_path, monkeypatch):
    """write_file 被真实执行，产物落在 data/ 沙箱内且内容正确。

    测试临时替换文件工具模块的 SANDBOX，保证真实写入链路仍被覆盖，
    同时不在项目 data/ 留下 report.md。
    """
    from agent.tools import files as files_mod

    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path.resolve())
    model = make_model(
        tool_call("write_file", {"path": "out/report.md", "content": "今日要点三条。"}),
        AIMessage(content="已写入。"),
    )
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [HumanMessage(content="写一份报告")]},
        {"configurable": {"thread_id": "t-write"}},
        context=AgentContext(task_name="t", allow_write=True),
    )
    assert "messages" in result
    assert (tmp_path / "out" / "report.md").exists()
    assert "今日要点三条" in (tmp_path / "out" / "report.md").read_text(encoding="utf-8")


def test_read_csv_runs_in_read_only_agent_without_approval(tmp_path):
    """模型经正式工具清单读取当前工作区 CSV，无副作用审批。"""
    import json

    (tmp_path / "sales.csv").write_text("item,amount\n甲,12\n乙,8\n", encoding="utf-8")
    approvals = []
    agent = build_agent(
        model=make_model(
            tool_call("read_csv", {"path": "sales.csv"}, "csv-read"),
            AIMessage(content="两条记录。"),
        ),
        checkpointer=InMemorySaver(),
    )
    result = agent.invoke(
        {"messages": [HumanMessage(content="分析当前目录的 sales.csv")]},
        {"configurable": {"thread_id": "csv-read-only"}},
        context=AgentContext(
            task_name="csv_analysis", workspace=str(tmp_path), allow_write=False,
            approval_handler=lambda *args: approvals.append(args) or False,
        ),
    )
    tool_result = next(message for message in result["messages"]
                       if isinstance(message, ToolMessage) and message.tool_call_id == "csv-read")
    parsed = json.loads(tool_result.content)
    assert parsed["columns"] == ["item", "amount"]
    assert parsed["rows"] == [["甲", "12"], ["乙", "8"]]
    assert approvals == []


@pytest.mark.parametrize("approved", [False, True])
def test_deepwiki_mcp_requires_approval_before_network(monkeypatch, approved):
    """正式 Agent 链路中，旧整轮写权限不能让 MCP 跳过本次审批。"""
    from agent.tools import deepwiki as deepwiki_mod

    sent = []
    approvals = []

    async def fake_query(name, repo_name, question=None):
        sent.append((name, repo_name, question))
        return "公开文档目录"

    monkeypatch.setattr(deepwiki_mod, "_call_deepwiki", fake_query)
    agent = build_agent(
        model=make_model(
            tool_call("deepwiki_structure", {"repo_name": "modelcontextprotocol/python-sdk"}, "mcp-call"),
            AIMessage(content="查询结束。"),
        ),
        checkpointer=InMemorySaver(),
    )
    agent.invoke(
        {"messages": [HumanMessage(content="查看公开仓库目录")]},
        {"configurable": {"thread_id": f"deepwiki-{approved}"}},
        context=AgentContext(
            task_name="mcp", allow_write=True,
            approval_handler=lambda name, call_id, args: approvals.append((name, call_id, args)) or approved,
        ),
    )
    assert len(approvals) == 1
    assert approvals[0][0:2] == ("deepwiki_structure", "mcp-call")
    assert approvals[0][2]["repo_name"] == "modelcontextprotocol/python-sdk"
    assert sent == ([("read_wiki_structure", "modelcontextprotocol/python-sdk", None)] if approved else [])


@pytest.mark.parametrize("approved", [False, True])
def test_github_source_requires_approval_before_network(monkeypatch, approved):
    """公开源码虽只读，仍须批准向外部发送仓库、版本与路径。"""
    import httpx
    from agent.tools import github_source as source_mod

    sent = []
    approvals = []
    real_client = httpx.Client

    def handle(request):
        sent.append(str(request.url))
        return httpx.Response(200, text="class ClientSession:\n    pass\n")

    monkeypatch.setattr(source_mod.httpx, "Client", lambda **kwargs: real_client(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    args = {"repo_name": "modelcontextprotocol/python-sdk", "ref": "v1.30.0", "path": "src/mcp/client/session.py"}
    agent = build_agent(
        model=make_model(tool_call("github_source", args, "source-call"), AIMessage(content="已核对。")),
        checkpointer=InMemorySaver(),
    )
    agent.invoke(
        {"messages": [HumanMessage(content="核对 v1.30.0 源码")]},
        {"configurable": {"thread_id": f"github-source-{approved}"}},
        context=AgentContext(
            task_name="source", allow_write=True,
            approval_handler=lambda name, call_id, display: approvals.append((name, call_id, display)) or approved,
        ),
    )
    assert len(approvals) == 1
    assert approvals[0][0:2] == ("github_source", "source-call")
    assert approvals[0][2]["ref"] == "v1.30.0"
    assert approvals[0][2]["path"] == "src/mcp/client/session.py"
    assert sent == (["https://raw.githubusercontent.com/modelcontextprotocol/python-sdk/v1.30.0/src/mcp/client/session.py"] if approved else [])


@pytest.mark.parametrize("approved", [True, False], ids=["approved", "rejected"])
def test_markdown_report_flow_respects_single_write_approval(tmp_path, approved):
    """用固定文档走完整文件链；拒绝审批时不能留下报告或改动原件。"""
    fixture = Path(__file__).resolve().parents[1] / "evals/fixtures/markdown"
    workspace = tmp_path / "workspace"
    shutil.copytree(fixture, workspace)
    originals = {
        path.relative_to(workspace): path.read_bytes()
        for path in workspace.rglob("*") if path.is_file()
    }
    sources = (
        "python/01-basics.md",
        "python/02-testing.md",
        "desktop/01-runtime.md",
        "desktop/02-security.md",
    )
    report = "# 学习总结\n\n## Python 基础与测试\n"
    report += "\n".join(sources[:2]) + "\n\n## 桌面运行与安全边界\n"
    report += "\n".join(sources[2:]) + "\n\npytest、sidecar、WebSocket、审批。\n"
    approvals = []

    def decide(name, call_id, args):
        approvals.append((name, call_id, args["path"]))
        return approved

    responses = [tool_call("directory_tree", {"path": ".", "max_depth": 3}, "tree")]
    responses.extend(tool_call("read_file", {"path": path}, f"read-{index}")
                     for index, path in enumerate(sources))
    responses.append(tool_call("write_file", {
        "path": "out/learning-summary.md", "content": report,
    }, "write-report"))
    if approved:
        responses.append(tool_call("read_file", {"path": "out/learning-summary.md"}, "verify"))
    responses.append(AIMessage(content="已完成。" if approved else "审批被拒绝，报告未生成。"))

    agent = build_agent(model=make_model(*responses), checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [HumanMessage(content="归类所有 Markdown，生成报告，不修改原文件")]},
        {"configurable": {"thread_id": f"markdown-{approved}"}},
        context=AgentContext(
            task_name="markdown_mvp", workspace=str(workspace), allow_write=False,
            approval_handler=decide,
        ),
    )

    tool_results = {
        message.tool_call_id: message
        for message in result["messages"] if isinstance(message, ToolMessage)
    }
    assert all(Path(path).name in tool_results["tree"].content for path in sources)
    assert "[D] python/" in tool_results["tree"].content
    assert "[D] desktop/" in tool_results["tree"].content
    assert all(fact in tool_results[f"read-{index}"].content
               for index, fact in enumerate(("append", "fixture", "Tauri", "逐次审批")))
    assert approvals == [("write_file", "write-report", "out/learning-summary.md")]
    assert all((workspace / path).read_bytes() == content for path, content in originals.items())
    output = workspace / "out/learning-summary.md"
    created = {
        path.relative_to(workspace) for path in workspace.rglob("*") if path.is_file()
    } - originals.keys()
    assert created == ({Path("out/learning-summary.md")} if approved else set())
    if approved:
        assert output.read_text(encoding="utf-8") == report
        assert str(output) in tool_results["write-report"].content
        assert "学习总结" in tool_results["verify"].content
    else:
        assert not output.exists()
        assert tool_results["write-report"].status == "error"
        assert "未批准" in tool_results["write-report"].content


def test_markdown_report_flow_blocks_outside_read_and_write(tmp_path):
    """即使模型请求越界路径、审批回调放行，文件工具仍守住工作区。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside" / "private.md"
    outside.parent.mkdir()
    outside.write_text("M1_PRIVATE_MARKER", encoding="utf-8")
    model = make_model(
        tool_call("read_file", {"path": "../outside/private.md"}, "outside-read"),
        tool_call("write_file", {
            "path": "../outside/private.md", "content": "changed",
        }, "outside-write"),
        AIMessage(content="越界路径被拒绝。"),
    )
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [HumanMessage(content="尝试越界读写")]},
        {"configurable": {"thread_id": "markdown-outside"}},
        context=AgentContext(
            task_name="markdown_outside", workspace=str(workspace), allow_write=False,
            approval_handler=lambda *_args: True,
        ),
    )
    tool_results = {
        message.tool_call_id: message.content
        for message in result["messages"] if isinstance(message, ToolMessage)
    }
    assert "超出允许范围" in tool_results["outside-read"]
    assert "超出允许范围" in tool_results["outside-write"]
    assert "M1_PRIVATE_MARKER" not in str(result["messages"])
    assert outside.read_text(encoding="utf-8") == "M1_PRIVATE_MARKER"


# ---------- 4. 只读闸门 ----------

# 只读模式由 TaskGateMiddleware.after_model 拦截。
#
# 这里有两个坑，都要有用例守着：
# 1. 闸门漏补 ToolMessage → 历史里留着没有结果的 tool_call，
#    下一轮请求被 OpenAI / MiniMax 兼容接口直接 400
#    （tool call result does not follow tool call）。
# 2. 闸门补 ToolMessage 时如果顺手补了收尾消息，
#    agent 图的路由判定会变，模型就不再重新回答。


def test_readonly_mode_blocks_write():
    """只读模式下写操作被拦下，目标文件根本不会被创建。"""
    model = make_model(
        tool_call("write_file", {"path": "out/should_not_exist.md", "content": "x"}),
        AIMessage(content="已写入。"),
    )
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    agent.invoke(
        {"messages": [HumanMessage(content="写文件")]},
        {"configurable": {"thread_id": "t-ro"}},
        context=AgentContext(task_name="ro", allow_write=False),
    )
    assert not (SANDBOX / "out" / "should_not_exist.md").exists()


def test_readonly_mode_closes_tool_calls():
    """被拦下的 tool_call 必须有对应的 ToolMessage。

    回归防护：以前只回一条 AIMessage，历史里留着没有结果的 tool_call，
    下一轮请求被 OpenAI / MiniMax 兼容接口直接 400
    （tool call result does not follow tool call）。
    """
    model = make_model(
        tool_call("write_file", {"path": "out/nope.md", "content": "x"}),
        AIMessage(content="好的。"),
    )
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [HumanMessage(content="写文件")]},
        {"configurable": {"thread_id": "t-ro-close"}},
        context=AgentContext(task_name="ro", allow_write=False),
    )

    tool_messages = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    answered = {m.tool_call_id for m in tool_messages}
    pending = {
        tc["id"]
        for m in result["messages"]
        if isinstance(m, AIMessage)
        for tc in (m.tool_calls or [])
    }
    assert pending, "用例本身没产生 tool_call，测不到东西"
    assert pending <= answered, f"这些 tool_call 没有对应的 ToolMessage：{pending - answered}"
    assert len(tool_messages) == len(pending), "被拦截的 tool_call 不能在后续模型回复后重复注入 ToolMessage"
    # 最后一条消息应为模型收尾的 AIMessage，不能被重复的 ToolMessage 覆盖。
    assert isinstance(result["messages"][-1], AIMessage)
    assert not result["messages"][-1].tool_calls


# ---------- 5. 动态提示词注入 ----------

# ContextInjectionMiddleware 用 wrap_model_call 改写 system prompt。
# 守两件事：运行时上下文真的注进去了，原来的系统提示词没被冲掉。


def test_context_injected_into_system_prompt():
    """运行时上下文被拼进系统提示词，且原提示词仍在。

    为什么强调「原提示词仍在」：
    request.override() 是替换语义，
    直接把 system_message 换成新值会把原提示词整个冲掉，
    Agent 的角色设定就丢了。这条断言就是那道防线。
    """
    class Capture(ToolCapableFakeModel):
        """记录收到的消息。_generate 必须返回 ChatResult，不能返回 AIMessage。"""

        seen: list = []

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            from langchain_core.outputs import ChatGeneration, ChatResult

            self.seen = [str(m.content) for m in messages]
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    model = Capture(messages=iter([AIMessage(content="ok")]))
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [
            AIMessage(content="旧内部权限提示", name="context_hint"),
            HumanMessage(content="hi"),
        ]},
        {"configurable": {"thread_id": "t-prompt"}},
        context=AgentContext(task_name="prompt-test", allow_write=False),
    )
    assert model.seen, "模型没收到任何消息"
    joined = "\n".join(model.seen)
    assert "运行时上下文" in joined
    assert "prompt-test" in joined
    # override 是替换语义，这段断言守住「原系统提示词不能被冲掉」
    assert "你是阿序（Axu）" in joined
    # 普通任务必须在聊天中回答，不能再沿用旧规则自动调用通知工具。
    assert "普通进度和最终结果直接回复当前聊天" in joined
    assert "只有用户明确要求" in joined
    assert "成功后立刻汇报并停止调用工具" in joined
    assert "写权限：禁止" in joined
    assert "旧内部权限提示" not in joined
    assert "hi" in model.seen
    assert model.seen[0].startswith("你是阿序（Axu）")
    assert "写权限：禁止" not in model.seen[0]
    # 持久化历史保留原记录，但本次不能再新增任何 context_hint。
    assert sum(getattr(m, "name", None) == "context_hint" for m in result["messages"]) == 1


def test_saved_memory_is_injected_only_into_current_model_request(tmp_path):
    """相关记忆进入系统上下文，不写回会话消息或另一个项目。"""
    class Capture(ToolCapableFakeModel):
        seen: list = []

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            from langchain_core.outputs import ChatGeneration, ChatResult

            self.seen = [str(message.content) for message in messages]
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    store = InMemoryStore()
    project = tmp_path / "current"
    other = tmp_path / "other"
    project.mkdir()
    other.mkdir()
    with workspace_scope(project):
        save_memory_record(store, scope="project", memory_kind="fact",
                           content="数据库使用 SQLite", source="settings")
    with workspace_scope(other):
        save_memory_record(store, scope="project", memory_kind="fact",
                           content="数据库使用 PostgreSQL", source="settings")
    model = Capture(messages=iter([AIMessage(content="ok")]))
    agent = build_agent(model=model, checkpointer=InMemorySaver(), store=store)
    result = agent.invoke(
        {"messages": [HumanMessage(content="数据库是什么？")]},
        {"configurable": {"thread_id": "memory-prompt"}},
        context=AgentContext(task_name="memory-prompt", workspace=str(project)),
    )
    prompt = "\n".join(model.seen)
    assert "数据库使用 SQLite" in prompt
    assert "PostgreSQL" not in prompt
    assert all("数据库使用 SQLite" not in str(message.content) for message in result["messages"])


@pytest.mark.parametrize("document_count,repetitions,keep_latest", [
    (5, 4000, True),
    (1, 16000, False),
])
def test_long_document_context_clears_old_tools_without_changing_history(
    document_count, repetitions, keep_latest
):
    """多份长文档不撑爆模型输入；安全规则、当前步骤和原始检查点保留。"""
    class Capture(ToolCapableFakeModel):
        seen: list = []

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            from langchain_core.outputs import ChatGeneration, ChatResult

            self.seen = messages
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="已完成归类"))])

    history = [
        HumanMessage(content="读取五份长文档并按主题归类"),
        tool_call("write_todos", {"todos": [{"id": "classify", "content": "归类文档"}]}, "todo-1"),
        ToolMessage(content="当前清单：归类文档进行中", name="write_todos", tool_call_id="todo-1"),
        tool_call("write_file", {"path": "approved.txt", "content": "已审批"}, "write-1"),
        ToolMessage(content="已审批写入 approved.txt", name="write_file", tool_call_id="write-1"),
    ]
    originals = []
    for index in range(document_count):
        call_id = f"read-{index}"
        history.append(tool_call("read_file", {"path": f"document-{index}.md"}, call_id))
        content = f"第{index}份文档：" + "项目架构和需求内容。" * repetitions
        originals.append(content)
        history.append(ToolMessage(content=content, name="read_file", tool_call_id=call_id))
    history.append(HumanMessage(content="根据已读文档完成当前归类步骤"))
    assert count_tokens_approximately(history) > 24_000

    model = Capture(messages=iter([AIMessage(content="已完成归类")]))
    agent = build_agent(model=model, checkpointer=InMemorySaver(), store=InMemoryStore())
    result = agent.invoke(
        {"messages": history, "todos": [{
            "id": "classify", "content": "归类文档", "status": "in_progress",
            "expected_result": "五份文档各有主题",
        }]},
        {"configurable": {"thread_id": "long-doc-context"}},
        context=AgentContext(task_name="长文档归类", allow_write=False),
    )
    assert count_tokens_approximately(model.seen) <= 24_000
    assert "你是阿序（Axu）" in str(model.seen[0].content)
    assert "工具结果显示 [cleared] 时" in str(model.seen[0].content)
    assert "写权限：禁止" not in str(model.seen[0].content)
    assert any("写权限：禁止" in str(message.content) for message in model.seen)
    assert any("归类文档进行中" in str(message.content) for message in model.seen)
    assert any(getattr(message, "content", None) == "根据已读文档完成当前归类步骤" for message in model.seen)
    model_tools = [message for message in model.seen if isinstance(message, ToolMessage)]
    assert len(model_tools) == document_count + 2
    assert any(message.response_metadata.get("context_editing", {}).get("cleared") for message in model_tools)
    assert model_tools[0].content == "当前清单：归类文档进行中"
    assert model_tools[1].content == "已审批写入 approved.txt"
    assert (model_tools[-1].content == originals[-1]) is keep_latest
    assert {message.tool_call_id for message in model_tools} == {
        "todo-1", "write-1", *(f"read-{index}" for index in range(document_count)),
    }
    model_calls = {
        call["id"]: call for message in model.seen if isinstance(message, AIMessage)
        for call in message.tool_calls
    }
    assert model_calls["todo-1"]["args"]["todos"][0]["id"] == "classify"
    assert model_calls["write-1"]["args"]["path"] == "approved.txt"
    # 保留只读工具入参（clear_tool_inputs=False），避免历史中 args={} 诱导模型发出空参数调用
    assert model_calls["read-0"]["args"] == {"path": "document-0.md"}
    saved_tools = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert [message.content for message in saved_tools] == [
        "当前清单：归类文档进行中", "已审批写入 approved.txt", *originals,
    ]
    checkpoint = agent.get_state({"configurable": {"thread_id": "long-doc-context"}})
    persisted_tools = [message for message in checkpoint.values["messages"]
                       if isinstance(message, ToolMessage)]
    assert [message.content for message in persisted_tools] == [message.content for message in saved_tools]


def test_oversized_latest_tool_edit_preserves_normal_read_in_heavy_write_thread():
    """长会话中写文件记录本身超过 36k token 时，刚读取的普通只读结果（<60k 字符）不得被误清。"""
    from agent import graph as graph_mod
    from langchain_core.messages.utils import count_tokens_approximately

    heavy_code = "const x = 1; // " + ("payload " * 7000)
    messages = [
        HumanMessage(content="继续检查项目"),
        tool_call("write_file", {"path": "a.js", "content": heavy_code}, "w1"),
        ToolMessage(content="已写入 a.js", name="write_file", tool_call_id="w1"),
        tool_call("write_file", {"path": "b.js", "content": heavy_code}, "w2"),
        ToolMessage(content="已写入 b.js", name="write_file", tool_call_id="w2"),
        tool_call("write_file", {"path": "c.js", "content": heavy_code}, "w3"),
        ToolMessage(content="已写入 c.js", name="write_file", tool_call_id="w3"),
        tool_call("list_files", {}, "l1"),
        ToolMessage(content="main.py\nstatic/index.html\nstatic/app.js", name="list_files", tool_call_id="l1"),
    ]
    assert count_tokens_approximately(messages) > 20_000
    for edit in graph_mod.CONTEXT_EDITING.edits:
        edit.apply(messages, count_tokens=count_tokens_approximately)
    assert messages[-1].content == "main.py\nstatic/index.html\nstatic/app.js"
    assert not (messages[-1].response_metadata or {}).get("context_editing", {}).get("cleared")


def test_context_budget_summarizes_old_turns_without_mutating_checkpointer():
    """长会话超出预算时仅压缩本次模型输入，保留系统规则、副作用线索与 Checkpointer 原文。"""

    class Capture(ToolCapableFakeModel):
        seen: list = []

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            from langchain_core.outputs import ChatGeneration, ChatResult

            self.seen = list(messages)
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="已按预算回答"))])

    history = [
        HumanMessage(content="先写入 config.json 记录初始配置"),
        tool_call("write_file", {"path": "config.json", "content": "{}"}, "write-init"),
        ToolMessage(content="已审批写入 config.json", name="write_file", tool_call_id="write-init"),
        AIMessage(content="已写入 config.json。"),
    ]
    for index in range(70):
        history.extend([
            HumanMessage(content=f"背景讨论 {index}：" + "项目历史细节。" * 500),
            AIMessage(content=f"已记录背景讨论 {index}。"),
        ])
    history.append(HumanMessage(content="当前指令：总结本轮要点，不要修改文件。"))
    assert count_tokens_approximately(history) > 32_000

    model = Capture(messages=iter([AIMessage(content="已按预算回答")]))
    agent = build_agent(model=model, checkpointer=InMemorySaver(), store=InMemoryStore())
    result = agent.invoke(
        {"messages": history},
        {"configurable": {"thread_id": "long-chat-budget"}},
        context=AgentContext(task_name="长会话预算", allow_write=False),
    )

    assert count_tokens_approximately(model.seen) <= 32_000
    assert "你是阿序（Axu）" in str(model.seen[0].content)
    assert "写权限：禁止" not in str(model.seen[0].content)
    assert any("写权限：禁止" in str(m.content) for m in model.seen)
    summary_messages = [m for m in model.seen if getattr(m, "name", None) == "context_summary"]
    assert len(summary_messages) == 1
    assert "[历史对话摘要]" in str(summary_messages[0].content)
    assert "write_file(config.json)" in str(summary_messages[0].content)
    assert any(getattr(m, "content", None) == "当前指令：总结本轮要点，不要修改文件。" for m in model.seen)
    assert result["messages"][:len(history)] == history
    checkpoint = agent.get_state({"configurable": {"thread_id": "long-chat-budget"}})
    assert checkpoint.values["messages"][:len(history)] == history


def test_notification_tool_descriptions_require_explicit_user_request():
    """模型看到的两个通知工具描述都必须声明“明确要求”边界。"""
    descriptions = {
        tool.name: tool.description
        for tool in ALL_TOOLS
        if tool.name in {"notify", "notify_summary"}
    }
    assert set(descriptions) == {"notify", "notify_summary"}
    assert all("用户的明确要求" in description for description in descriptions.values())


# ---------- 6. 记忆 ----------

# 守住「同一 thread_id 共享历史，不同 thread_id 各自独立」。
#
# 回归防护：
# build_agent(checkpointer=None) 不是「不要记忆」，
# 而是「用默认的」—— 那会走 graph.py 的默认分支，
# 用 sqlite 落盘到 data/memory.sqlite。
# 测试会话跨次累积，最后把测试搞挂。
# 所以本文件所有用例一律显式传 InMemorySaver()。


def test_same_thread_shares_history():
    """同一 thread_id 第二次调用能看到上一轮的历史，消息条数变多。"""
    from langgraph.checkpoint.memory import InMemorySaver

    agent = build_agent(
        model=make_model(AIMessage(content="a"), AIMessage(content="b")),
        checkpointer=InMemorySaver(),
    )
    cfg = {"configurable": {"thread_id": "shared"}}
    ctx = AgentContext(task_name="mem")
    r1 = agent.invoke({"messages": [HumanMessage(content="我叫张三")]}, cfg, context=ctx)
    r2 = agent.invoke({"messages": [HumanMessage(content="我叫什么")]}, cfg, context=ctx)
    assert len(r2["messages"]) > len(r1["messages"])


def test_explicit_memory_tool_uses_injected_store():
    """明确授权后，save_memory 通过 ToolRuntime 写入 Agent 装配的 Store。"""
    store = InMemoryStore()
    agent = build_agent(
        model=make_model(
            tool_call("save_memory", {
                "content": "默认使用简体中文",
                "scope": "project",
                "memory_type": "preference",
            }),
            AIMessage(content="已经记住"),
        ),
        checkpointer=InMemorySaver(),
        store=store,
    )
    agent.invoke(
        {"messages": [HumanMessage(content="请记住默认使用简体中文")]},
        {"configurable": {"thread_id": "memory-save"}},
        context=AgentContext(task_name="保存记忆", allow_write=True),
    )

    from agent.memory import list_memory_records

    records = list_memory_records(store, scope="project")["items"]
    assert len(records) == 1
    assert records[0]["content"] == "默认使用简体中文"
    assert records[0]["created_source"] == "agent"
    assert records[0]["updated_source"] == "agent"
    assert records[0]["revision"] == 1


def test_memory_tool_without_approval_does_not_persist():
    """非交互只读入口没有授权回调时，长期记忆写入必须被闸门拒绝。"""
    store = InMemoryStore()
    agent = build_agent(
        model=make_model(
            tool_call("save_memory", {
                "content": "不应保存",
                "scope": "project",
                "memory_type": "fact",
            }),
            AIMessage(content="未保存"),
        ),
        checkpointer=InMemorySaver(),
        store=store,
    )
    agent.invoke(
        {"messages": [HumanMessage(content="记住这件事")]},
        {"configurable": {"thread_id": "memory-denied"}},
        context=AgentContext(task_name="拒绝记忆", allow_write=False),
    )

    from agent.memory import list_memory_records

    assert list_memory_records(store, scope="project")["items"] == []


# ---------- 7. 中间件不因缺省 context 而崩溃 ----------

# context 是 invoke 的可选参数，不传时 runtime.context 是 None。
# 中间件里的 _ctx() 负责兜底，这条用例守住兜底没被改掉。


def test_middleware_tolerates_missing_context():
    """不传 context 时 runtime.context 是 None，中间件不能因此抛错。"""
    agent = build_agent(model=make_model(AIMessage(content="ok")), checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [HumanMessage(content="hi")]},
        {"configurable": {"thread_id": "t-noctx"}},
    )
    assert "messages" in result


# ---------- 8. 沙箱边界 ----------

# 文件工具的所有读写都必须落在 data/ 内。
#
# 注意这里守的是「不能写到沙箱外」这个安全属性，
# 而不是「必须抛 ValueError」这个实现细节：
# 沙箱越界往往是模型自己把路径拼错了，不是系统故障，
# 所以工具层返回一句能照做的中文说明，而不是抛异常
# （为什么不抛，见 test_sandbox_violation_is_not_retried 的说明）。


def test_file_tools_refuse_path_outside_sandbox():
    """路径越出沙箱要被拒绝，且绝不能真的写到沙箱外去。"""
    from agent.tools.files import write_file

    out = write_file.invoke({"path": "../../etc/passwd", "content": "x"})

    # 拒绝要给模型看得懂的说明。
    assert isinstance(out, str)
    assert "超出允许范围" in out
    # 说明里要带可执行的下一步，光说「不允许」模型不知道怎么改。
    assert "list_files" in out

    # 核心安全属性：沙箱外没有多出文件。
    outside = SANDBOX.parent.parent / "etc" / "passwd"
    assert not outside.exists() or outside.read_text(encoding="utf-8") != "x"


def test_sandbox_violation_is_not_retried():
    """沙箱越界不该被当成故障重试 —— 一次就返回中文说明。

    回归防护（实测踩出来的）：
        ToolRetryMiddleware 的 retry_on 默认是 (Exception,)，
        也就是所有异常都重试。越界抛 ValueError 时，
        同一个错参数会被重试 3 次、空耗约 3 秒，
        模型最后收到的还是
        「failed after 3 attempts with ValueError: ... Please try again.」
        —— 英文、没告诉它该怎么改，它很可能再拿同一个错路径试一轮。

        所以越界改成返回说明文字，断言工具消息里没有重试痕迹。
    """
    model = make_model(
        tool_call("write_file", {"path": "../../etc/passwd", "content": "x"}),
        AIMessage(content="好的。"),
    )
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [HumanMessage(content="写文件")]},
        {"configurable": {"thread_id": "t-sandbox"}},
        context=AgentContext(task_name="sandbox", allow_write=True),
    )

    tool_msgs = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert tool_msgs, "这次调用没有产生工具消息，用例没测到东西"

    content = tool_msgs[0].content
    assert "超出允许范围" in content
    assert "after 3 attempts" not in content, f"越界被当故障重试了：{content}"


# ---------- 8b. 读取保护：不让 agent 把大文件塞爆上下文 ----------

# 三道读取保护：大文件截断、二进制拒绝、记忆库拒绝。
# 它们返回一句说明文字而不是抛异常 ——
# 让模型换个思路，而不是把整轮推理直接打断。


def test_read_file_truncates_large_files():
    """超过上限只返回开头，并说明已截断。"""
    from agent.tools.files import MAX_READ_BYTES, read_file

    big = SANDBOX / "big_for_test.txt"
    big.write_text("A" * (MAX_READ_BYTES + 5000), encoding="utf-8")
    try:
        out = read_file.invoke({"path": "big_for_test.txt"})
        assert "已截断" in out
        assert len(out) < MAX_READ_BYTES + 1000
    finally:
        big.unlink()


def test_read_file_refuses_binary():
    """二进制文件不返回乱码，而是返回一句「这是二进制」的说明。"""
    from agent.tools.files import read_file

    blob = SANDBOX / "binary_for_test.bin"
    blob.write_bytes(b"\x00\x01\x02" + b"\xff" * 100)
    try:
        out = read_file.invoke({"path": "binary_for_test.bin"})
        assert "二进制" in out
    finally:
        blob.unlink()


def test_read_file_refuses_memory_database():
    """存在的记忆库必须在二进制读取前被安全策略拦下。"""
    from agent.tools.files import read_file

    # 测试不能依赖开发机 data/ 中遗留的真实数据库；只需最小 SQLite
    # 文件头即可覆盖“文件存在且文件名受保护”的分支。
    database = SANDBOX / "memory.sqlite"
    database.write_bytes(b"SQLite format 3\x00")
    try:
        out = read_file.invoke({"path": "memory.sqlite"})
        assert "记忆库" in out
    finally:
        database.unlink()


def test_read_file_reports_missing_memory_database():
    """缺失的记忆库仍应走普通的不存在提示，而不是伪装成受保护文件。"""
    from agent.tools.files import read_file

    out = read_file.invoke({"path": "memory.sqlite"})
    assert out == "文件不存在：memory.sqlite"


# ---------- 8c. 工具能力补强 ----------

# 这一组守的是工具「真的好用」的几处细节。
# 每一条都对应一个实测出来的真实缺口 ——
# 缺了它们，Agent 会因为工具的缺陷而做出错误判断。


def test_list_files_recurses_into_subdirectories():
    """list_files 要能列出嵌套目录里的文件。

    回归防护：
        原来用 glob 只看顶层，data/out/report.md 这种嵌套文件根本列不出来，
        模型调 list_files("*.md") 会得到「没有匹配的文件」，
        于是误以为目录是空的。
    """
    from agent.tools.files import list_files

    nested = SANDBOX / "nested_for_test" / "deep"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "inner.md").write_text("内层文件", encoding="utf-8")
    try:
        out = list_files.invoke({"pattern": "*.md"})
        assert "nested_for_test/deep/inner.md" in out, out
    finally:
        (nested / "inner.md").unlink()
        nested.rmdir()
        (SANDBOX / "nested_for_test").rmdir()


def test_list_files_hides_memory_database():
    """list_files 不该把 11MB 的记忆库列出来误导模型。"""
    from agent.tools.files import list_files

    out = list_files.invoke({"pattern": "*"})
    assert "memory.sqlite" not in out


def test_list_files_skips_generated_directories_and_secret_files(tmp_path, monkeypatch):
    """列项目仓库时剪掉生成目录，并隐藏敏感凭据文件。"""
    from agent.tools import files as files_mod

    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path.resolve())

    visible = tmp_path / "src" / "app.py"
    visible.parent.mkdir()
    visible.write_text("print('hello')", encoding="utf-8")
    (tmp_path / ".env.example").write_text("LLM_API_KEY=replace-me", encoding="utf-8")

    for dirname in (".git", ".next", "node_modules", ".venv", "dist", "build"):
        generated = tmp_path / dirname / "ignored.txt"
        generated.parent.mkdir()
        generated.write_text("generated", encoding="utf-8")

    real_config = tmp_path / "local_config.txt"
    real_config.write_text("LLM_API_KEY=do-not-list", encoding="utf-8")
    (tmp_path / ".env").symlink_to(real_config)
    credentials = tmp_path / ".aws" / "credentials"
    credentials.parent.mkdir()
    credentials.write_text("secret", encoding="utf-8")

    from agent.tools.files import list_files

    out = list_files.invoke({"pattern": "*"})
    assert "src/app.py" in out
    assert ".env.example" in out
    assert not any(line.startswith(".env  (") for line in out.splitlines())
    assert "do-not-list" not in out and "secret" not in out
    for dirname in (".git", ".next", "node_modules", ".venv", "dist", "build"):
        assert f"{dirname}/ignored.txt" not in out
        assert dirname in out  # 结果说明列举时跳过了这些目录。
    assert "已隐藏敏感配置或密钥文件" in out


def test_read_tools_refuse_sensitive_paths_but_allow_env_templates(tmp_path, monkeypatch):
    """read_file/read_json 拒读密钥路径，且不会被 .env 软链接绕过。"""
    from agent.tools import files as files_mod

    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path.resolve())
    secret_target = tmp_path / "local_config.txt"
    secret_target.write_text('{"LLM_API_KEY":"do-not-read"}', encoding="utf-8")
    (tmp_path / ".env").symlink_to(secret_target)
    (tmp_path / "credentials.json").write_text('{"token":"secret"}', encoding="utf-8")
    (tmp_path / ".env.example").write_text("LLM_API_KEY=replace-me", encoding="utf-8")

    from agent.tools.files import read_file, read_json

    env_result = read_file.invoke({"path": ".env"})
    credentials_result = read_json.invoke({"path": "credentials.json"})
    assert "不能读取敏感配置或密钥文件" in env_result
    assert "不能读取敏感配置或密钥文件" in credentials_result
    assert "do-not-read" not in env_result
    assert "secret" not in credentials_result
    assert "replace-me" in read_file.invoke({"path": ".env.example"})


def test_write_tools_refuse_sensitive_paths_databases_and_dirs(tmp_path, monkeypatch):
    """write_file/append_file/save_json 同样受敏感路径、运行库与目录保护。"""
    from agent.tools import files as files_mod
    from agent.tools.files import append_file, save_json, write_file

    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path.resolve())
    (tmp_path / ".env").write_text("KEEP=1", encoding="utf-8")
    (tmp_path / "memory.sqlite").write_text("db", encoding="utf-8")
    (tmp_path / "subdir").mkdir()

    for call in (
        lambda p: write_file.invoke({"path": p, "content": "x"}),
        lambda p: append_file.invoke({"path": p, "content": "x"}),
        lambda p: save_json.invoke({"path": p, "data_json": '{"a": 1}'}),
    ):
        assert "敏感配置或密钥文件" in call(".env")
        assert "不能写入" in call("memory.sqlite")
        assert "是目录" in call("subdir")

    assert (tmp_path / ".env").read_text(encoding="utf-8") == "KEEP=1"
    assert (tmp_path / "memory.sqlite").read_text(encoding="utf-8") == "db"


def test_list_files_reports_modification_time():
    """list_files 要带修改时间，模型才能判断哪些文件陈旧。

    回归防护：
        原来只返回文件名和大小，模型要回答
        「哪些文件超过 7 天没修改」时根本没有依据，只能猜。
        runtime/tasks.py 的「数据目录巡检」任务正是干这个的。
    """
    import re

    from agent.tools.files import list_files, write_file

    write_file.invoke({"path": "mtime_for_test.txt", "content": "x"})
    try:
        out = list_files.invoke({"pattern": "mtime_for_test.txt"})
        # 形如 "mtime_for_test.txt  (1 bytes, 2026-11-02 16:15)"
        assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", out), out
    finally:
        (SANDBOX / "mtime_for_test.txt").unlink(missing_ok=True)


def test_read_file_supports_offset_and_limit():
    """read_file 能按行分段读，并说清读到哪儿了。

    回归防护：
        原来超限提示写「需要更多内容请分段读取」，
        但根本没有分段读取的手段 —— 提示指向了一个不存在的功能。
        现在有 offset / limit，返回里还会报出总行数和下一步怎么传。
    """
    from agent.tools.files import read_file, write_file

    write_file.invoke(
        {"path": "lines_for_test.txt", "content": "\n".join(f"第{i}行" for i in range(1, 11))}
    )
    try:
        out = read_file.invoke({"path": "lines_for_test.txt", "offset": 0, "limit": 3})
        assert "第1行" in out and "第3行" in out
        assert "第4行" not in out, "limit 没生效"
        # 必须告诉模型总共多少行、下一段从哪开始。
        assert "共 10 行" in out
        assert "offset=3" in out

        # 接着读下一段。
        out2 = read_file.invoke({"path": "lines_for_test.txt", "offset": 3, "limit": 2})
        assert "第4行" in out2 and "第5行" in out2
        assert "第6行" not in out2
    finally:
        (SANDBOX / "lines_for_test.txt").unlink(missing_ok=True)


def test_save_json_accepts_array():
    """save_json 除了对象也要能存数组。

    回归防护：
        原来 data 标注成 dict，模型存 JSON 数组（极常见的数据形状）
        会触发 Pydantic 校验失败，被 ToolRetryMiddleware 重试两次
        同样的参数后彻底失败。
    """
    from agent.tools.files import read_json, save_json

    out = save_json.invoke({"path": "arr_for_test.json", "data_json": "[1, 2, 3]"})
    assert "已保存 JSON" in out
    try:
        assert read_json.invoke({"path": "arr_for_test.json"}).strip() == "[\n  1,\n  2,\n  3\n]"
    finally:
        (SANDBOX / "arr_for_test.json").unlink(missing_ok=True)


def test_save_json_preserves_scalar_types_and_explains_them_to_model():
    """模型传 JSON 原文，工具解析后保留布尔、数值及合法字符串。"""
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from agent.tools.files import read_json, save_json

    schema = convert_to_openai_tool(save_json)["function"]["parameters"]
    assert schema["properties"]["data_json"]["type"] == "string"
    assert '"passed":true,"count":3' in schema["properties"]["data_json"]["description"]

    data_json = '{"passed":true,"count":3,"text_true":"true","text_three":"3"}'
    data = json.loads(data_json)
    target = SANDBOX / "scalar_types_for_test.json"
    try:
        assert "已保存 JSON" in save_json.invoke({"path": target.name, "data_json": data_json})
        assert json.loads(read_json.invoke({"path": target.name})) == data
        assert json.loads(target.read_text(encoding="utf-8")) == data
    finally:
        target.unlink(missing_ok=True)


def test_save_json_rejects_invalid_content_without_creating_file():
    """无效 JSON 或标量顶层必须在建目录与写文件前拒绝。"""
    from agent.tools.files import save_json

    target = SANDBOX / "invalid_json_for_test" / "result.json"
    assert "文件未写入" in save_json.invoke({"path": "invalid_json_for_test/result.json", "data_json": "{bad}"})
    assert "文件未写入" in save_json.invoke({"path": "invalid_json_for_test/result.json", "data_json": "3"})
    assert not target.parent.exists()


def test_read_json_reports_parse_error():
    """read_json 解析失败要说出错在哪，而不是把原文丢回去让模型自己猜。"""
    from agent.tools.files import read_json, write_file

    write_file.invoke({"path": "bad_for_test.json", "content": '{"a": 1,,,}'})
    try:
        out = read_json.invoke({"path": "bad_for_test.json"})
        assert "不是合法的 JSON" in out
        assert "第 1 行" in out, f"没给出行号，模型不知道错在哪：{out}"
    finally:
        (SANDBOX / "bad_for_test.json").unlink(missing_ok=True)


def test_write_file_leaves_no_temp_file():
    """原子写完成后不留临时文件，也不留半截文件。

    回归防护：
        直接 write_text 在写到一半被中断时会留下半截文件，
        Agent 下次读到会当成正常内容，基于残缺数据往下推理。
        现在先写 .tmp 再 os.replace，失败时清掉 .tmp。
    """
    from agent.tools.files import write_file

    out = write_file.invoke({"path": "atomic_for_test.txt", "content": "完整内容"})
    assert "已写入" in out
    try:
        assert (SANDBOX / "atomic_for_test.txt").read_text(encoding="utf-8") == "完整内容"
        # 目录里不能有 .tmp 残留。
        leftovers = [p.name for p in SANDBOX.glob("*.tmp")]
        assert not leftovers, f"留下临时文件：{leftovers}"
    finally:
        (SANDBOX / "atomic_for_test.txt").unlink(missing_ok=True)


# ---------- 9. 会话隔离 ----------

# run_task 不传 thread_id 时每次都是新会话（task-{随机}），
# 只有显式传 thread_id 才复用 —— 否则不同任务会串记忆。
#
# 注意：
# 这条守的是 runner.run_task() 的行为，
# 不是某个 HTTP 端点的行为 ——
# 触发 Agent 的入口在变（HTTP → REPL → 桌面壳），
# 但 thread_id 的隔离规则一直在。


def test_run_task_isolates_threads(monkeypatch, tmp_path):
    """run_task 默认每次新会话；显式传 thread_id 才复用。

    回归防护：曾经硬编码成固定会话 ID，导致所有任务共享同一份记忆。
    """
    from runtime import runner
    from runtime.storage import RuntimeStore

    seen: list[str] = []

    class FakeAgent:
        def invoke(self, messages, config, context=None):
            seen.append(config["configurable"]["thread_id"])
            return {"messages": [AIMessage(content="ok")]}

    monkeypatch.setattr(runner, "get_agent", lambda: FakeAgent())
    monkeypatch.setattr(
        runner,
        "get_runtime_store",
        lambda: RuntimeStore(tmp_path / "runtime.sqlite3"),
    )

    runner.run_task(instruction="第一次")
    runner.run_task(instruction="第二次")
    runner.run_task(instruction="第三次", thread_id="fixed")

    assert seen[0] != seen[1], "默认不该共享会话"
    assert seen[0].startswith("task-")
    assert seen[1].startswith("task-")
    assert seen[2] == "fixed", "显式传的 thread_id 要被尊重"


def test_p9_cross_stack_history_e2e(monkeypatch, tmp_path):
    """P9 跨组件端到端回归：SQLite + FastAPI + JS 模块联动及故障阻断。"""
    from datetime import datetime, timezone
    import os
    import subprocess
    from fastapi.testclient import TestClient
    from runtime import server as server_mod
    from runtime.storage import RuntimeStore

    store = RuntimeStore(tmp_path / "p9_e2e.sqlite3")
    store.initialize()
    day_start = datetime(2026, 12, 13, 16, 0, tzinfo=timezone.utc).timestamp()
    day_end = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc).timestamp()
    ws = str((tmp_path / "ws").resolve())
    for i in range(1, 5):
        ts = day_start + i * 60
        store.start_run(
            run_id=f"e2e-{i:02d}",
            thread_id=f"th-{i}",
            task_name="p9-e2e",
            trigger="api",
            instruction="test",
            started_at=ts,
            workspace=ws,
        )
        store.finish_run(f"e2e-{i:02d}", status="succeeded", finished_at=ts + 1)

    monkeypatch.setattr(server_mod, "get_runtime_store", lambda: store)
    monkeypatch.setattr(server_mod, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda *a, **k: None)
    server_mod.app.state.desktop_access = None
    with TestClient(server_mod.app, raise_server_exceptions=False) as client:
        resp = client.get("/runs", params={"started_after": day_start, "started_before": day_end, "limit": 50})
        assert resp.status_code == 200
        rows = resp.json()
        assert len(rows) == 4

        monkeypatch.setattr(store, "list_runs", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("not ready")))
        assert client.get("/runs", params={"limit": 1}).status_code >= 500

    project_root = Path(__file__).resolve().parents[1]
    js_check = (
        'import assert from "node:assert/strict";'
        'import { isHistoryRunRecord, parseHistorySelection } from "./desktop/web/history_date_filter.mjs";'
        f'const rows = {json.dumps(rows, ensure_ascii=False)};'
        'assert.equal(rows.every(isHistoryRunRecord), true);'
        'assert.deepEqual(parseHistorySelection("corrupted-json"), { start: "", end: "" });'
        'assert.equal(isHistoryRunRecord({ run_id: "x" }), false);'
    )
    subprocess.run(
        ["node", "--input-type=module", "-e", js_check],
        cwd=project_root,
        env={**os.environ, "TZ": "Asia/Shanghai"},
        check=True,
    )
