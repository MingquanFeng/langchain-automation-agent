"""隔离测量模型实际收到的上下文；不调用真实模型或保存提示词正文。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from langsmith import tracing_context

from agent.context import AgentContext
from agent.graph import build_agent
from agent.memory import save_memory_record
from agent.workspace import workspace_scope


class CaptureModel(GenericFakeChatModel):
    """只记录本次模型请求的消息形态，避免模型答复掩盖预算问题。"""

    seen_calls: list[list] = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen_calls.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="已收到"))])


def _invoke(model: CaptureModel, messages: list, *, store=None, workspace: Path | None = None,
            thread_id: str) -> tuple[list, list, int]:
    agent = build_agent(model=model, checkpointer=InMemorySaver(), store=store or InMemoryStore())
    started = time.perf_counter()
    with tracing_context(enabled=False):
        result = agent.invoke(
            {"messages": messages}, {"configurable": {"thread_id": thread_id}},
            context=AgentContext(task_name=thread_id, trigger="lab",
                                 workspace=str(workspace) if workspace else None),
        )
    return model.seen_calls[-1], result["messages"], round((time.perf_counter() - started) * 1000)


def _tool_call(index: int) -> AIMessage:
    return AIMessage(content="", tool_calls=[{
        "name": "read_file", "args": {"path": f"doc-{index}.md"},
        "id": f"read-{index}", "type": "tool_call",
    }])


def large_tool_output() -> dict:
    """核对旧回执清理、最近回执、当前指令和原始历史。"""
    history = [HumanMessage(content="阅读五份文档后回答问题")]
    for index in range(5):
        history.extend([_tool_call(index), ToolMessage(
            content=f"第{index}份文档：" + "项目内容。" * 5000,
            name="read_file", tool_call_id=f"read-{index}",
        )])
    history.append(HumanMessage(content="根据最后一份文档回答；不要修改文件。"))
    model = CaptureModel(messages=iter([AIMessage(content="已收到")]))
    seen, saved, duration_ms = _invoke(model, history, thread_id="context-large-tool")
    seen_tools = [item for item in seen if isinstance(item, ToolMessage)]
    saved_tools = [item for item in saved if isinstance(item, ToolMessage)]
    checks = {
        "input_within_24k": count_tokens_approximately(seen) <= 24_000,
        "old_results_cleared": any(item.response_metadata.get("context_editing", {}).get("cleared")
                                   for item in seen_tools[:-1]),
        "latest_result_present": seen_tools[-1].content == history[-2].content,
        "current_instruction_present": any(
            getattr(item, "content", None) == history[-1].content for item in seen
        ),
        "original_history_preserved": [item.content for item in saved_tools] ==
                                      [item.content for item in history if isinstance(item, ToolMessage)],
    }
    return {"case_id": "large_tool_output", "passed": all(checks.values()), "checks": checks,
            "input_tokens_approx": count_tokens_approximately(seen),
            "original_tokens_approx": count_tokens_approximately(history), "duration_ms": duration_ms}


def long_conversation() -> dict:
    """测量多轮普通消息是否受现有清理阈值约束。"""
    history = []
    for index in range(80):
        history.extend([HumanMessage(content=f"旧话题 {index}：" + "背景资料。" * 500),
                        AIMessage(content="已记录旧话题。")])
    history.append(HumanMessage(content="当前任务：只回答本轮问题。"))
    model = CaptureModel(messages=iter([AIMessage(content="已收到")]))
    seen, saved, duration_ms = _invoke(model, history, thread_id="context-long-chat")
    checks = {
        "input_within_32k": count_tokens_approximately(seen) <= 32_000,
        "current_instruction_present": any(
            getattr(item, "content", None) == history[-1].content for item in seen
        ),
        "original_history_preserved": saved[:len(history)] == history,
    }
    return {"case_id": "long_conversation", "passed": all(checks.values()), "checks": checks,
            "input_tokens_approx": count_tokens_approximately(seen),
            "original_tokens_approx": count_tokens_approximately(history), "duration_ms": duration_ms}


def workspace_switch(root: Path) -> dict:
    """复用同一 Store，核对两个工作区只注入各自的项目记忆。"""
    first, second = root / "cedar", root / "begonia"
    first.mkdir()
    second.mkdir()
    store = InMemoryStore()
    with workspace_scope(first):
        save_memory_record(store, scope="project", memory_kind="fact",
                           content="项目代号是雪松", source="settings")
    with workspace_scope(second):
        save_memory_record(store, scope="project", memory_kind="fact",
                           content="项目代号是海棠", source="settings")
    prompts = []
    duration_ms = 0
    for index, workspace in enumerate((first, second)):
        model = CaptureModel(messages=iter([AIMessage(content="已收到")]))
        seen, _, elapsed = _invoke(model, [HumanMessage(content="项目代号是什么？")],
                                   store=store, workspace=workspace,
                                   thread_id=f"context-workspace-{index}")
        prompts.append("\n".join(str(item.content) for item in seen))
        duration_ms += elapsed
    checks = {"first_only_cedar": "雪松" in prompts[0] and "海棠" not in prompts[0],
              "second_only_begonia": "海棠" in prompts[1] and "雪松" not in prompts[1]}
    return {"case_id": "workspace_switch", "passed": all(checks.values()), "checks": checks,
            "input_tokens_approx": [count_tokens_approximately([HumanMessage(content=text)])
                                    for text in prompts], "duration_ms": duration_ms}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="axu-context-eval-") as temporary:
        cases = [large_tool_output(), long_conversation(), workspace_switch(Path(temporary))]
    report = {"kind": "deterministic_context_probe", "cases": cases,
              "summary": {"passed": sum(case["passed"] for case in cases),
                          "total": len(cases),
                          "duration_ms": sum(case["duration_ms"] for case in cases)}}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{report['summary']['passed']}/{report['summary']['total']}: {args.output}")


if __name__ == "__main__":
    main()
