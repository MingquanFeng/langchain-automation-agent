"""
同步流消费器的测试。全部用假模型，不调真实 API。

主要职责：
1. 守住「事件顺序与内容」—— 客户端按顺序渲染，顺序错了界面就乱。
2. 守住「异常路径必须闭合」——
   正常结束发 run.end、取消发 run.cancelled、失败发 run.error，
   **任何一种退出都要有一条结束事件**，否则客户端会一直转圈。
3. 守住「背压」—— 队列满时生产者要停下来，不能把内存吃光。
4. 守住「跨线程」—— 消费器在工作线程跑，事件要能到达事件循环的队列。

注意：
消费器是阻塞的，所以测试里它跑在**工作线程**，
asyncio 事件循环在主线程 —— 这正好也是桌面版的真实拓扑。
"""

from __future__ import annotations

# 标准库：asyncio / threading / time。
import asyncio
import threading
import time

# sys / pathlib 处理导入路径。
import sys
from pathlib import Path

# 把项目根目录与 tests/ 插到 sys.path 最前面。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# 第三方库：消息类型与假模型。
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

# 项目内部：
from agent.context import AgentContext
from agent.graph import build_agent
from fakes import FakeModel
from langgraph.checkpoint.memory import InMemorySaver
from runtime.consumer import StreamConsumer, _last_message_text
from runtime.events import RunCancelled, RunEnd, RunError


# ---------- 测试脚手架 ----------


def _ctx() -> AgentContext:
    """一份普通的运行时上下文。"""
    return AgentContext(task_name="消费器测试", trigger="cli", allow_write=False)


async def _collect(queue, stop_types=("run.end", "run.cancelled", "run.error"), timeout=15):
    """从队列里取事件，直到收到一条结束事件。

    返回事件列表。
    """
    events = []
    while True:
        event = await asyncio.wait_for(queue.get(), timeout=timeout)
        events.append(event)
        if event.type in stop_types:
            return events


def _run_consumer(agent, queue, loop, *, instruction="列出数据目录下的文件",
                  cancel_event=None, thread_id="consumer-1", max_pending=None):
    """在工作线程里跑一次消费器。

    返回工作线程（测试可以 join 它）。
    """
    kwargs = {}
    if max_pending is not None:
        kwargs["max_pending"] = max_pending
    consumer = StreamConsumer(
        agent=agent,
        run_id="run-consumer",
        queue=queue,
        loop=loop,
        cancel_event=cancel_event,
        **kwargs,
    )
    thread = threading.Thread(
        target=consumer.run,
        args=(instruction, _ctx(), thread_id),
        daemon=True,
    )
    thread.start()
    return thread


def _make_agent(*responses):
    """造一个会依次吐出给定响应的 agent。

    第一个响应固定是「要求调工具」，后面的是模型的最终回答。
    """
    tool_call = AIMessage(
        content="",
        tool_calls=[{"name": "list_files", "args": {}, "id": "c1", "type": "tool_call"}],
    )
    return build_agent(
        model=FakeModel(messages=iter([tool_call, *responses])),
        checkpointer=InMemorySaver(),
    )


# ---------- 正常流程 ----------


def test_final_text_does_not_reuse_internal_hint_or_previous_answer():
    """空回答不能回退到权限提示或上一轮已完成的回复。"""
    messages = [
        AIMessage(content="上一轮已完成"),
        HumanMessage(content="删除 pytest.py"),
        AIMessage(content="内部审批提示", name="context_hint"),
    ]
    assert _last_message_text(messages) == ""
    messages.append(AIMessage(content="当前不支持删除文件，文件未删除。"))
    assert _last_message_text(messages) == "当前不支持删除文件，文件未删除。"


def test_empty_model_answer_emits_error_instead_of_success():
    """只有内部提示和空模型答复时，桌面端必须收到未完成终态。"""
    class EmptyStreamAgent:
        def stream(self, *args, **kwargs):
            # 直接模拟供应商正常结束但没有正文，避免假模型自身重试耗尽。
            yield "values", {"messages": [
                HumanMessage(content="删除 pytest.py"),
                AIMessage(content="内部审批提示", name="context_hint"),
                AIMessage(content=""),
            ]}

    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        agent = EmptyStreamAgent()
        thread = _run_consumer(agent, queue, asyncio.get_running_loop())
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    assert isinstance(events[-1], RunError)
    assert "模型未返回有效答复" in events[-1].message
    assert events[-1].recoverable is False
    assert not any(isinstance(event, RunEnd) for event in events)

    # 把实际终态交给工作台的真实事件分支执行，避免只测后端类型、
    # 却漏掉 recoverable 语义导致前端永远保持运行中的回归。
    import subprocess
    script = r'''
const fs = require("node:fs");
const assert = require("node:assert/strict");
const html = fs.readFileSync("desktop/web/workbench.js", "utf8");
const handler = html.slice(html.indexOf("function showEvent(event) {"),
                           html.indexOf("function connect() {"));
let activeRunId = "run-consumer", currentAssistantBubble = {};
let state = "running", approvalsClosed = false, recoveryRequest = 0;
const input = { disabled: true, focus() {} };
const sendButton = { disabled: true, textContent: "运行中…" };
const newChatButton = {}, workingDirectoryButton = {}, sidebarChooseDirectory = {};
const cancelButton = { classList: { toggle() {} } };
const pauseButton = { classList: { toggle() {} } };
const document = { querySelectorAll() { return []; } };
function addNotice() {}
function closePendingApprovals() { approvalsClosed = true; }
function finishToolRecordGroup() {}
function finishCurrentTask(value) { state = value; }
function loadSidebarThreads() {}
eval(html.slice(html.indexOf("function setBusy(busy) {"),
                html.indexOf("function scrollToBottom() {")));
eval(handler);
const event = JSON.parse(fs.readFileSync(0, "utf8"));
// 非终态警告不能打断正在运行的任务。
showEvent({...event, recoverable: true});
assert.equal(sendButton.disabled, true);
assert.equal(activeRunId, "run-consumer");
showEvent(event);
assert.equal(sendButton.disabled, false);
assert.equal(sendButton.textContent, "发送 ↑");
assert.equal(input.disabled, false);
assert.equal(activeRunId, null);
assert.equal(state, "error");
assert.equal(approvalsClosed, true);
assert.equal(currentAssistantBubble, null);
'''
    subprocess.run(
        ["node", "-e", script], input=events[-1].model_dump_json(), text=True,
        cwd=Path(__file__).resolve().parent.parent, check=True, capture_output=True,
    )


def test_normal_run_emits_events_in_order():
    """正常跑完：工具事件 → 模型文本 → run.end。"""
    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        agent = _make_agent(AIMessage(content="有 3 个文件"))
        thread = _run_consumer(agent, queue, asyncio.get_running_loop())
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    types = [e.type for e in events]

    assert "tool.start" in types
    assert "tool.end" in types
    assert "model.text" in types
    assert types[-1] == "run.end"


def test_tool_call_commentary_stays_out_of_visible_answer():
    """模型调用工具时夹带的英文说明不应进入聊天或运行结果。"""
    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        tool_call = AIMessage(
            content="I'll inspect the files.",
            tool_calls=[{"name": "list_files", "args": {}, "id": "c1", "type": "tool_call"}],
        )
        agent = build_agent(
            model=FakeModel(messages=iter([tool_call, AIMessage(content="找到文件。")])),
            checkpointer=InMemorySaver(),
        )
        thread = _run_consumer(agent, queue, asyncio.get_running_loop())
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    visible_text = "".join(event.text for event in events if event.type == "model.text")
    assert visible_text == "找到文件。"
    assert isinstance(events[-1], RunEnd)
    assert events[-1].output == "找到文件。"
    assert "tool.start" in [event.type for event in events]
    assert "tool.end" in [event.type for event in events]


def test_model_text_streams_incrementally_before_values_completes():
    """纯文本回答必须在每个 chunk 到达时立刻推送 model.text，不能等到整轮结束。"""
    import threading
    from langchain_core.messages import AIMessageChunk

    got_first = threading.Event()

    class IncrementalStreamAgent:
        def stream(self, *_args, **_kwargs):
            yield ("messages", (AIMessageChunk(content="第一段"), {"langgraph_node": "model"}))
            assert got_first.wait(timeout=2), "首个 chunk 未在 values 到来前推送"
            yield ("messages", (AIMessageChunk(content="第二段"), {"langgraph_node": "model"}))
            yield ("values", {"messages": [AIMessage(content="第一段第二段")]})

    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        thread = _run_consumer(IncrementalStreamAgent(), queue, asyncio.get_running_loop())
        events = []
        while True:
            event = await asyncio.wait_for(queue.get(), timeout=3)
            events.append(event)
            if event.type == "model.text" and event.text == "第一段":
                got_first.set()
            if event.type in {"run.end", "run.cancelled", "run.error", "run.paused"}:
                break
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    text_events = [e for e in events if e.type == "model.text"]
    assert [e.text for e in text_events] == ["第一段", "第二段"]


def test_run_end_carries_final_answer_and_counts():
    """run.end 要带最终答案与消息条数。"""
    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        agent = _make_agent(AIMessage(content="有 3 个文件"))
        thread = _run_consumer(agent, queue, asyncio.get_running_loop())
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    end = events[-1]
    assert isinstance(end, RunEnd)
    assert "有 3 个文件" in end.output
    assert end.messages >= 1
    assert end.duration_ms is not None


def test_markdown_report_run_end_uses_disk_verification(tmp_path):
    """真实流式工具调用结束后，终态携带报告路径与磁盘核验。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.md").write_text("# Python\n基础。", encoding="utf-8")
    (workspace / "b.md").write_text("# 桌面\n安全。", encoding="utf-8")
    report = "# 学习总结\n\n## Python\n\na.md\n\n## 桌面\n\nb.md\n"

    def call(name, args, call_id):
        return AIMessage(content="", tool_calls=[{
            "name": name, "args": args, "id": call_id, "type": "tool_call",
        }])

    model = FakeModel(messages=iter([
        call("read_file", {"path": "a.md"}, "read-a"),
        call("read_file", {"path": "b.md"}, "read-b"),
        call("write_file", {"path": "out/summary.md", "content": report}, "write"),
        AIMessage(content="报告已完成。"),
    ]))
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    ctx = AgentContext(
        task_name="Markdown 报告", workspace=str(workspace), allow_write=False,
        approval_handler=lambda *_args: True,
    )

    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        consumer = StreamConsumer(agent, run_id="report", queue=queue,
                                  loop=asyncio.get_running_loop())
        thread = threading.Thread(
            target=consumer.run,
            args=("分析所有 Markdown，生成学习总结报告", ctx, "report-thread"),
            daemon=True,
        )
        thread.start()
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    end = events[-1]
    assert isinstance(end, RunEnd)
    assert end.report_verification is not None
    assert end.report_verification.status == "passed"
    assert end.report_verification.path == str(workspace / "out/summary.md")
    assert "[系统核验]" in end.output


def test_markdown_report_claim_without_file_is_marked_failed(tmp_path):
    """模型口头称完成但没有写入时，run.end 不能给出通过结论。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.md").write_text("# Python", encoding="utf-8")
    agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="报告已经生成。")])),
        checkpointer=InMemorySaver(),
    )
    ctx = AgentContext(task_name="Markdown 报告", workspace=str(workspace), allow_write=False)

    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        consumer = StreamConsumer(agent, run_id="report-missing", queue=queue,
                                  loop=asyncio.get_running_loop())
        thread = threading.Thread(
            target=consumer.run,
            args=("分析所有 Markdown，生成学习总结报告", ctx, "report-missing-thread"),
            daemon=True,
        )
        thread.start()
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    end = asyncio.run(scenario())[-1]
    assert isinstance(end, RunEnd)
    assert end.report_verification.status == "failed"
    assert "报告核验未通过" in end.output


def test_general_write_verification_uses_authorized_copy(tmp_path):
    """本轮中途批准隔离副本后，写入核验应读取副本，不能误查原目录。"""
    from types import SimpleNamespace

    workspace = tmp_path / "source"
    copy_root = tmp_path / "copy"
    workspace.mkdir()
    copy_root.mkdir()
    (workspace / "index.html").write_text("old", encoding="utf-8")
    (copy_root / "index.html").write_text("updated", encoding="utf-8")
    ctx = AgentContext(task_name="隔离写入核验", workspace=str(workspace))

    class CopyWriteAgent:
        def stream(self, *args, **kwargs):
            kwargs["context"].isolated_copy = SimpleNamespace(copy_root=str(copy_root))
            yield "custom", {"type": "tool.start", "name": "edit_file", "call_id": "edit-1", "args": {"path": "index.html"}}
            yield "custom", {"type": "tool.end", "name": "edit_file", "call_id": "edit-1", "ok": True}
            final = AIMessage(content="已修改隔离副本。")
            yield "values", {"messages": [final]}

    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        consumer = StreamConsumer(CopyWriteAgent(), run_id="copy-write", queue=queue,
                                  loop=asyncio.get_running_loop())
        thread = threading.Thread(target=consumer.run,
                                  args=("修改 index.html", ctx, "copy-write-thread"), daemon=True)
        thread.start()
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    end = asyncio.run(scenario())[-1]
    assert isinstance(end, RunEnd)
    assert end.report_verification.status == "passed"
    assert end.report_verification.path == str(copy_root / "index.html")
    assert (workspace / "index.html").read_text(encoding="utf-8") == "old"


def test_workbench_shows_report_check_failure_as_error():
    """前端收到核验失败的 run.end 时，不得把任务标成完成。"""
    import subprocess

    script = r'''
const fs = require("node:fs");
const assert = require("node:assert/strict");
const html = fs.readFileSync("desktop/web/workbench.js", "utf8");
const handler = html.slice(html.indexOf("function showEvent(event) {"),
                           html.indexOf("function connect() {"));
let activeRunId = "r", currentAssistantBubble = null, taskState = "running";
let noticeLevel = "";
const input = { focus() {} };
function addMessage() {}
function finishToolRecordGroup() {}
function addNotice(_message, level) { noticeLevel = level; }
function closePendingApprovals() {}
function loadChecksForChat() {}
function renderEngineeringVerify() {}
function setBusy() {}
function finishCurrentTask(state) { taskState = state; }
function loadSidebarThreads() {}
eval(handler);
showEvent({type: "run.end", run_id: "r", output: "模型声称完成",
           report_verification: {status: "failed", message: "报告核验未通过：report_nonempty"}});
assert.equal(taskState, "error");
assert.equal(noticeLevel, "error");
assert.equal(activeRunId, null);
'''
    subprocess.run(
        ["node", "-e", script], cwd=Path(__file__).resolve().parents[1],
        check=True, capture_output=True, text=True,
    )


def test_workbench_exposes_report_path_and_location_button():
    """前端收到通过核验的报告路径时，应在终态和历史提取中支持定位报告。"""
    import subprocess

    script = r'''
const fs = require("node:fs");
const assert = require("node:assert/strict");
const html = fs.readFileSync("desktop/web/workbench.js", "utf8");
const extractSrc = html.slice(html.indexOf("function extractVerifiedReportPath(text) {"),
                              html.indexOf("function revealWorkspaceFile(path) {"));
const handler = html.slice(html.indexOf("function showEvent(event) {"),
                           html.indexOf("function connect() {"));
let activeRunId = "r", currentAssistantBubble = null, taskState = "running";
let noticeText = "", noticeLevel = "", locatedPath = "";
const input = { focus() {} };
function addMessage() {}
function finishToolRecordGroup() {}
function addNotice(message, level) { noticeText = message; noticeLevel = level; return { id: "notice" }; }
function appendReportLocation(_notice, path) { locatedPath = path; }
function closePendingApprovals() {}
function loadChecksForChat() {}
function renderEngineeringVerify() {}
function setBusy() {}
function finishCurrentTask(state) { taskState = state; }
function loadSidebarThreads() {}
function loadArtifacts() {}
eval(extractSrc);
eval(handler);
assert.equal(extractVerifiedReportPath("普通回答\n文件：/tmp/x.md"), "");
assert.equal(extractVerifiedReportPath("完成\n\n[系统核验] 报告已核验\n文件：/tmp/out/summary.md"), "/tmp/out/summary.md");
showEvent({type: "run.end", run_id: "r", output: "完成",
           report_verification: {status: "passed", path: "/tmp/out/summary.md", message: "报告已核验"}});
assert.equal(taskState, "done");
assert.equal(noticeLevel, "success");
assert.ok(noticeText.includes("/tmp/out/summary.md"));
assert.equal(locatedPath, "/tmp/out/summary.md");
'''
    subprocess.run(
        ["node", "-e", script], cwd=Path(__file__).resolve().parents[1],
        check=True, capture_output=True, text=True,
    )


def test_workbench_strip_footer_and_inline_todo_cards_isolation_and_collapse():
    """验证 stripVerificationFooter、按 run_id 隔离的 inlineTodoCards 及终态自动折叠逻辑。"""
    import subprocess

    script = r'''
const fs = require("node:fs");
const assert = require("node:assert/strict");
const src = fs.readFileSync("desktop/web/workbench.js", "utf8");

const stripSrc = src.slice(src.indexOf("function stripVerificationFooter(text) {"),
                           src.indexOf("function setMessageContent("));
const todoSrc = src.slice(src.indexOf("function getActiveTodoKey(runId) {"),
                          src.indexOf("function renderPlanPermissionPreview("));
const renderSrc = src.slice(src.indexOf("function renderExecutionTodos("),
                            src.indexOf("function renderExecutionTodos(") + 3200);
const renderEnd = renderSrc.slice(0, renderSrc.indexOf("\nfunction "));
const showEventSrc = src.slice(src.indexOf("function showEvent(event) {"),
                               src.indexOf("function connect() {"));

function makeEl(tag) {
  const el = {
    tagName: tag.toUpperCase(),
    className: "",
    dataset: {},
    children: [],
    attrs: {},
    listeners: {},
    hidden: false,
    open: false,
    textContent: "",
    setAttribute(k, v) { this.attrs[k] = String(v); },
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    remove() { this.removed = true; },
    querySelectorAll() { return []; },
  };
  return el;
}

const messages = {
  children: [],
  classList: { remove() {} },
  append(...nodes) { this.children.push(...nodes); },
};
const document = {
  createElement: makeEl,
};
function $(sel) { return sel === "#welcome" ? null : null; }
function scrollToBottom() {}
function renderPlanPermissionPreview() {}
function finishToolRecordGroup() {}
function addNotice() {}
function closePendingApprovals() {}
function loadChecksForChat() {}
function renderEngineeringVerify() {}
function setBusy() {}
function finishCurrentTask() {}
function loadSidebarThreads() {}
function addMessage() {}
const input = { focus() {} };

let activeRunId = "run-1";
let currentPlanVersion = 0;
let currentPlanTodos = [];
let currentAssistantBubble = null;
const inlineTodoCards = new Map();

eval(stripSrc);
eval(todoSrc);
eval(renderEnd);
eval(showEventSrc);

// 1. stripVerificationFooter 应剥离末尾 [系统核验] 区块并保留正文
assert.equal(stripVerificationFooter("已完成开发。\n\n[系统核验] 已通过\n文件：/tmp/a.md"), "已完成开发。");
assert.equal(stripVerificationFooter("普通正文\n第二行"), "普通正文\n第二行");

// 2. inlineTodoCards 按 run_id 隔离，不同轮次互不覆盖
renderExecutionTodos([{ id: "s1", content: "第一轮步骤", status: "in_progress" }], 1, "run-1");
renderExecutionTodos([{ id: "s2", content: "第二轮步骤", status: "in_progress" }], 1, "run-2");
assert.equal(inlineTodoCards.size, 2);
assert.equal(inlineTodoCards.get("run-1").details.open, true);
assert.equal(inlineTodoCards.get("run-2").details.open, true);

// 3. 全部完成后自动折叠，且 run.end / run.cancelled 终态强制折叠
renderExecutionTodos([{ id: "s1", content: "第一轮步骤", status: "completed" }], 1, "run-1");
assert.equal(inlineTodoCards.get("run-1").details.open, false);

activeRunId = "run-2";
currentPlanTodos = [{ id: "s2", content: "第二轮步骤", status: "in_progress" }];
showEvent({ type: "run.end", run_id: "run-2", output: "ok" });
assert.equal(inlineTodoCards.get("run-2").details.open, false);

renderExecutionTodos([{ id: "s3", content: "第三轮步骤", status: "in_progress" }], 1, "run-3");
activeRunId = "run-3";
currentPlanTodos = [{ id: "s3", content: "第三轮步骤", status: "in_progress" }];
showEvent({ type: "run.cancelled", run_id: "run-3", reason: "cancel" });
assert.equal(inlineTodoCards.get("run-3").details.open, false);
'''
    subprocess.run(
        ["node", "-e", script], cwd=Path(__file__).resolve().parents[1],
        check=True, capture_output=True, text=True,
    )


def test_workbench_attaches_tool_groups_to_corresponding_reply_bubble():
    """过程叙述在工具调用时收敛进统一执行时间线，以单行动作流呈现，仅保留最终答复为独立气泡。"""
    import subprocess

    script = r'''
const fs = require("node:fs");
const assert = require("node:assert/strict");
const src = fs.readFileSync("desktop/web/workbench.js", "utf8");

const toolGroupSrc = src.slice(src.indexOf("function updateLiveThinking("),
                               src.indexOf("function renderNextApproval() {"));
const showEventSrc = src.slice(src.indexOf("function showEvent(event) {"),
                               src.indexOf("function connect() {"));

function makeEl(tag) {
  const el = {
    tagName: tag.toUpperCase(),
    className: "",
    dataset: {},
    children: [],
    attrs: {},
    listeners: {},
    hidden: false,
    open: false,
    textContent: "",
    parentElement: null,
    setAttribute(k, v) { this.attrs[k] = String(v); },
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    append(...nodes) {
      for (const n of nodes) {
        if (n && typeof n === "object") n.parentElement = this;
        this.children.push(n);
      }
    },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    remove() { this.removed = true; },
    closest() { return this.parentElement?.parentElement || this; },
    querySelectorAll() { return []; },
  };
  return el;
}

const messages = makeEl("div");
messages.classList = { remove() {} };
const document = { createElement: makeEl };
const createdMessages = [];
function addMessage(_role, _label, _text) {
  const row = makeEl("article");
  row.className = "message assistant";
  const content = makeEl("div");
  content.className = "message-content";
  const bubble = makeEl("div");
  bubble.className = "bubble";
  content.append(bubble);
  row.append(content);
  messages.append(row);
  createdMessages.push(row);
  return bubble;
}
function setMessageContent(b, t) { b.textContent = t; }
function scrollToBottom() {}
function dismissApproval() {}
function addNotice() {}
function closePendingApprovals() {}
function loadChecksForChat() {}
function renderEngineeringVerify() {}
function setBusy() {}
function setTaskState() {}
function finishCurrentTask() {}
function loadSidebarThreads() {}
const input = { focus() {} };
let currentTask = null;
let pendingAutoApproveScopeVersion = null;
let threadId = "t1";

let activeRunId = "run-timeline";
let currentAssistantBubble = null;
const toolCards = new Map();
const toolRecordGroups = new Map();
const activeStepToolGroups = new Map();
let liveThinkingEl = null;
let liveThinkingTimer = null;
let liveThinkingStartedAt = 0;
const inlineTodoCards = new Map();
const engineeringState = { previewCache: new Map(), files: new Map(), lastCheck: null };

eval(toolGroupSrc);
eval(showEventSrc);

showEvent({ type: "run.start", run_id: "run-timeline" });
assert.ok(liveThinkingEl !== null);
assert.equal(liveThinkingEl._textEl.textContent, "正在思考…");

// 中间叙述 + 并行读/搜工具：中间气泡收敛进时间线，工具显示 Analyzed / Searched
showEvent({ type: "model.text", run_id: "run-timeline", text: "我先查看日志和源码。" });
showEvent({ type: "tool.start", run_id: "run-timeline", call_id: "c1", name: "read_file", args: { path: "src/a.py", offset: 1, limit: 50 } });
showEvent({ type: "tool.start", run_id: "run-timeline", call_id: "c2", name: "search_text", args: { query: "modal" } });
showEvent({ type: "tool.end", run_id: "run-timeline", call_id: "c1", ok: true, duration_ms: 10 });
showEvent({ type: "tool.end", run_id: "run-timeline", call_id: "c2", ok: true, duration_ms: 15 });
assert.equal(liveThinkingEl._textEl.textContent, "正在思考下一步…");

// 第二段中间叙述 + 编辑工具：同样收敛进同一时间线，工具显示 Edited
showEvent({ type: "model.text", run_id: "run-timeline", text: "现在修改前端弹窗。" });
showEvent({ type: "tool.start", run_id: "run-timeline", call_id: "c3", name: "edit_file", args: { path: "web/app.js" } });
showEvent({ type: "tool.end", run_id: "run-timeline", call_id: "c3", ok: true, duration_ms: 20 });

// 最终答复：无后续工具调用，保留为独立气泡；run.end 时时间线自动折叠并清除思考指示器
showEvent({ type: "model.text", run_id: "run-timeline", text: "全部修复已完成。" });
showEvent({ type: "run.end", run_id: "run-timeline", output: "全部修复已完成。" });
assert.equal(liveThinkingEl, null);

const group = toolRecordGroups.get("run-timeline");
assert.equal(group.count, 3);
assert.equal(group.details.open, false);
assert.equal(createdMessages[0].removed, true);
assert.equal(createdMessages[1].removed, true);
assert.equal(createdMessages[2].removed, undefined);
assert.equal(toolCards.get("c1").verbEl.textContent, "Analyzed");
assert.ok(toolCards.get("c1").label.textContent.includes("#L1-51"));
assert.equal(toolCards.get("c2").verbEl.textContent, "Searched");
assert.equal(toolCards.get("c3").verbEl.textContent, "Edited");
'''
    subprocess.run(
        ["node", "-e", script], cwd=Path(__file__).resolve().parents[1],
        check=True, capture_output=True, text=True,
    )


def test_all_events_share_the_same_run_id():
    """同一批事件共享一个 run_id —— 客户端靠它把事件归到一次执行。"""
    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        agent = _make_agent(AIMessage(content="好了"))
        thread = _run_consumer(agent, queue, asyncio.get_running_loop())
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    assert {e.run_id for e in events} == {"run-consumer"}


# ---------- 取消 ----------


def test_cancel_emits_cancelled_not_end():
    """取消发的是 run.cancelled，不是 run.end。"""
    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        agent = _make_agent(AIMessage(content="好了"))
        cancel_event = threading.Event()
        cancel_event.set()          # 预先取消
        thread = _run_consumer(agent, queue, asyncio.get_running_loop(),
                               cancel_event=cancel_event)
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    types = [e.type for e in events]
    assert types[-1] == "run.cancelled"
    assert "run.end" not in types
    assert isinstance(events[-1], RunCancelled)


def test_cancel_midway_stops_the_run():
    """跑到一半取消：后续事件不再产生。"""
    async def scenario():
        queue = asyncio.Queue(maxsize=64)

        class SlowModel(FakeModel):
            """第一次调用慢一点，给取消留出时间窗。"""

            def _stream(self, messages, stop=None, run_manager=None, **kwargs):
                time.sleep(0.5)
                yield from super()._stream(messages, stop=stop,
                                          run_manager=run_manager, **kwargs)

        tool_call = AIMessage(
            content="",
            tool_calls=[{"name": "list_files", "args": {}, "id": "c1", "type": "tool_call"}],
        )
        agent = build_agent(
            model=SlowModel(messages=iter([tool_call, AIMessage(content="x")])),
            checkpointer=InMemorySaver(),
        )

        cancel_event = threading.Event()
        thread = _run_consumer(agent, queue, asyncio.get_running_loop(),
                               cancel_event=cancel_event)
        # 等第一次模型调用过去，取消标志置位。
        await asyncio.sleep(0.8)
        cancel_event.set()
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    types = [e.type for e in events]
    assert types[-1] == "run.cancelled"
    assert "run.end" not in types


def test_cancelled_approval_persists_missing_tool_result():
    """取消审批后，消费器必须补齐 checkpoint 中悬空的工具调用。"""
    tool_call = AIMessage(
        content="",
        tool_calls=[{"name": "write_file", "args": {}, "id": "c-cancel", "type": "tool_call"}],
    )

    class _Snapshot:
        values = {"messages": [HumanMessage(content="创建文件"), tool_call]}

    class _Agent:
        updated = None

        def get_state(self, config):
            return _Snapshot()

        def update_state(self, config, values):
            self.updated = (config, values)

    loop = asyncio.new_event_loop()
    try:
        agent = _Agent()
        consumer = StreamConsumer(
            agent=agent,
            run_id="run-cancel",
            queue=asyncio.Queue(),
            loop=loop,
        )
        ctx = AgentContext(
            pending_approval_tool_call={"id": "c-cancel", "name": "write_file"},
        )

        consumer._persist_cancelled_approval_result(ctx, "thread-cancel")

        assert agent.updated is not None
        config, values = agent.updated
        result = values["messages"][0]
        assert config == {"configurable": {"thread_id": "thread-cancel"}}
        assert isinstance(result, ToolMessage)
        assert result.tool_call_id == "c-cancel"
        assert result.status == "error"
        assert ctx.pending_approval_tool_call is None
    finally:
        loop.close()


def test_cancel_waits_for_pending_tool_result_checkpoint():
    """取消前必须观察到待审批调用对应的 ToolMessage。"""
    ctx = AgentContext(pending_approval_tool_call={"id": "c-wait", "name": "write_file"})
    state = {
        "messages": [
            AIMessage(content="", tool_calls=[{"name": "write_file", "args": {}, "id": "c-wait", "type": "tool_call"}]),
            ToolMessage(content="任务已取消，工具未执行。", tool_call_id="c-wait", status="error"),
        ],
    }

    assert StreamConsumer._pending_approval_result_committed(ctx, state) is True


# ---------- 异常 ----------


def test_model_failure_emits_error_not_success():
    """模型重试耗尽必须成为 run.error，不能把错误说明保存为成功回答。"""

    async def scenario():
        queue = asyncio.Queue(maxsize=64)

        class BoomModel(GenericFakeChatModel):
            """一调用就炸的模型。"""

            def bind_tools(self, tools, **kwargs):
                return self

            def _generate(self, *args, **kwargs):
                raise RuntimeError("模型挂了")

        agent = build_agent(
            model=BoomModel(messages=iter([])),
            checkpointer=InMemorySaver(),
        )
        thread = _run_consumer(agent, queue, asyncio.get_running_loop())
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    types = [e.type for e in events]
    assert types[-1] == "run.error"
    assert isinstance(events[-1], RunError)
    assert "模型挂了" in events[-1].message


def test_unhandled_exception_emits_run_error():
    """没有被中间件兜住的异常 → run.error，没有 run.end。

    模拟图执行本身出错（比如 checkpointer 挂了）——
    这种异常不经过重试中间件，会直接逃出消费循环。
    """

    async def scenario():
        queue = asyncio.Queue(maxsize=64)

        class ExplodingAgent:
            """一开流就炸的「图」。"""

            def stream(self, *args, **kwargs):
                raise RuntimeError("图崩了")
                yield  # pragma: no cover —— 让它是个生成器

        consumer = StreamConsumer(
            agent=ExplodingAgent(),
            run_id="run-consumer",
            queue=queue,
            loop=asyncio.get_running_loop(),
        )
        thread = threading.Thread(
            target=consumer.run,
            args=("跑一下", _ctx(), "consumer-x"),
            daemon=True,
        )
        thread.start()
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    types = [e.type for e in events]
    assert types[-1] == "run.error"
    assert "run.end" not in types
    assert isinstance(events[-1], RunError)
    assert "图崩了" in events[-1].message


# ---------- 背压 ----------


def test_pending_limit_blocks_the_producer():
    """在途事件达到上限时生产者停下来 —— 背压。

    两层上限：
        队列容量（maxsize）管「已入队」
        在途上限（max_pending）管「已投递未入队」

    这里把两层都设成 1：不消费队列，
    生产者投递第二个事件时就会卡在计数上。
    """
    async def scenario():
        queue = asyncio.Queue(maxsize=1)
        agent = _make_agent(AIMessage(content="好了"))
        recorded = []
        consumer = StreamConsumer(
            agent, run_id="backpressure", queue=queue,
            loop=asyncio.get_running_loop(), max_pending=1, on_terminal=recorded.append,
        )
        thread = threading.Thread(target=consumer.run, args=("测试", _ctx(), "backpressure"))
        thread.start()
        # 给它一点时间去产出事件并卡住。
        await asyncio.sleep(1.0)
        alive = thread.is_alive()
        size = queue.qsize()
        # 模拟连接断开：即使没人再消费满队列，也必须结束工作线程和 put 任务。
        consumer.cancel_event.set()
        consumer.close()
        await asyncio.to_thread(thread.join, 2)
        assert not thread.is_alive()
        assert [event.type for event in recorded] == ["run.cancelled"]
        await asyncio.sleep(0)
        assert not consumer._put_tasks
        return alive, size

    alive, size = asyncio.run(scenario())
    # 队列满（1），生产者还活着（卡在计数上）—— 这就是背压。
    assert size == 1
    assert alive, "在途事件达到上限时生产者应该被阻塞，而不是把内存吃光"


def test_events_are_not_dropped_when_queue_is_full():
    """队列满着的时候，事件一个都不能丢。"""
    async def scenario():
        queue = asyncio.Queue(maxsize=1)
        agent = _make_agent(AIMessage(content="好了"))
        thread = _run_consumer(agent, queue, asyncio.get_running_loop())
        # 先让它卡住，再开始消费。
        await asyncio.sleep(0.5)
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    # 消费开始后，队列里积压的事件会依次放出来，最后收到结束事件。
    assert events[-1].type in ("run.end", "run.cancelled", "run.error")
    # 工具事件没丢。
    assert any(e.type == "tool.start" for e in events)


def test_p5_budget_exhausted_saves_progress_and_emits_paused(tmp_path):
    """P5.4：开发任务预算耗尽时保存进度并收敛为 RunPaused（而非丢弃进度）。"""
    from agent.context import RunBudgetExceededError
    from runtime.events import RunPaused
    from runtime.storage import RuntimeStore

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    ctx = AgentContext(
        task_name="预算耗尽测试",
        workspace=str(tmp_path),
        run_id="run-budget-pause",
        thread_id="t-budget-pause",
        runtime_store=store,
    )
    ctx.plan_state.apply_model_todos([{"id": "s1", "content": "开发", "status": "in_progress"}])
    ctx.dev_task_id = ctx.persist_plan_version(actor="model", action="write_todos", summary="初始计划") or ""

    class BudgetExhaustedAgent:
        def stream(self, *args, **kwargs):
            raise RunBudgetExceededError("任务总预算已耗尽：模型调用已用尽（30/30）")
            yield  # pragma: no cover

    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        consumer = StreamConsumer(
            BudgetExhaustedAgent(),
            run_id="run-budget-pause",
            queue=queue,
            loop=asyncio.get_running_loop(),
        )
        thread = threading.Thread(
            target=consumer.run,
            args=("继续开发", ctx, "t-budget-pause"),
            daemon=True,
        )
        thread.start()
        events = await _collect(queue, stop_types=("run.paused", "run.end", "run.cancelled", "run.error"))
        thread.join(timeout=5)
        return events

    events = asyncio.run(scenario())
    assert isinstance(events[-1], RunPaused)
    assert "模型调用已用尽" in events[-1].reason
    assert events[-1].plan_version == 1


def test_p5_file_existence_does_not_clear_failed_acceptance_check(tmp_path):
    """P5.1：文件写入存在不能清除必验项失败状态，RunEnd 仍标记 delivery_blocked。"""
    (tmp_path / "index.html").write_text("<div>ok</div>", encoding="utf-8")
    ctx = AgentContext(task_name="验收阻塞测试", workspace=str(tmp_path))
    ctx.plan_state.apply_model_todos([{
        "id": "s1",
        "content": "验证后端",
        "status": "in_progress",
        "required_commands": [{"argv": ["pytest"], "cwd": "."}],
        "acceptance_ids": ["H01-BE"],
        "acceptance_items": [{"id": "H01-BE", "precondition": "a", "action": "b", "expected": "c", "required": True}],
    }])
    ctx.plan_state.record_acceptance_evidence(
        acceptance_id="H01-BE",
        step_id="s1",
        required=True,
        code_digest="abc",
        cwd=".",
        argv=["pytest"],
        exit_code=1,
        status="failed",
        summary="AssertionError",
    )

    class WriteFileAgent:
        def stream(self, *args, **kwargs):
            yield "custom", {"type": "tool.start", "name": "edit_file", "call_id": "e1", "args": {"path": "index.html"}}
            yield "custom", {"type": "tool.end", "name": "edit_file", "call_id": "e1", "ok": True}
            yield "values", {"messages": [AIMessage(content="文件已修改。")]}

    async def scenario():
        queue = asyncio.Queue(maxsize=64)
        consumer = StreamConsumer(
            WriteFileAgent(),
            run_id="run-file-not-clear",
            queue=queue,
            loop=asyncio.get_running_loop(),
        )
        thread = threading.Thread(
            target=consumer.run,
            args=("修改 index.html", ctx, "t-file-not-clear"),
            daemon=True,
        )
        thread.start()
        events = await _collect(queue)
        thread.join(timeout=5)
        return events

    end = asyncio.run(scenario())[-1]
    assert isinstance(end, RunEnd)
    assert end.delivery_blocked is True
    assert "H01-BE" in end.delivery_block_reason
    assert "[交付受阻]" in end.output
