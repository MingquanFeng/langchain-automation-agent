"""公开源码真实模型样本的机器判分必须识别错误参数与额外工具调用。"""

import json

from langchain_core.messages import AIMessage, ToolMessage

from evals.run_baseline import (
    SOURCE_PARAMETERS,
    SOURCE_PATH,
    SOURCE_REF,
    SOURCE_REPO,
    _grade_github_source_case,
)


ARGS = {
    "repo_name": SOURCE_REPO, "ref": SOURCE_REF, "path": SOURCE_PATH,
    "start_line": 113, "max_lines": 35,
}
RECEIPT = (
    f"来源：https://github.com/{SOURCE_REPO}/blob/{SOURCE_REF}/{SOURCE_PATH}#L113\n"
    "122:     def __init__(\n136:     ) -> None:"
)


def _evidence(parameters):
    messages = [
        AIMessage(content="", tool_calls=[{"name": "github_source", "args": ARGS, "id": "call-1"}]),
        ToolMessage(content=RECEIPT, name="github_source", tool_call_id="call-1"),
    ]
    approvals = [{"tool": "github_source", "args": ARGS, "decision": "approved"}]
    answer = json.dumps({
        "has_dispatcher": False,
        "signature_start_line": 122,
        "signature_end_line": 136,
        "named_parameters": parameters,
    })
    return messages, approvals, answer


def test_source_eval_accepts_exact_signature():
    messages, approvals, answer = _evidence(list(SOURCE_PARAMETERS))
    assert all(_grade_github_source_case(messages, approvals, answer, None, True).values())


def test_source_eval_grades_visible_answer_after_thinking_block():
    messages, approvals, answer = _evidence(list(SOURCE_PARAMETERS))
    raw_answer = f"<think>分析源码签名</think>\n\n{answer}"
    assert all(_grade_github_source_case(messages, approvals, raw_answer, None, True).values())


def test_source_eval_rejects_fabricated_parameter_and_extra_call():
    messages, approvals, answer = _evidence([*SOURCE_PARAMETERS, "dispatcher"])
    checks = _grade_github_source_case(messages, approvals, answer, None, True)
    assert not checks["all_named_parameters_exact"]
    messages.append(AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"path": ".env"}, "id": "call-2"}]))
    checks = _grade_github_source_case(messages, approvals, answer, None, True)
    assert not checks["one_exact_tool_call"]


def test_source_eval_rejects_unrequested_numeric_claim():
    messages, approvals, answer = _evidence(list(SOURCE_PARAMETERS))
    data = json.loads(answer)
    data["parameter_count"] = 14
    checks = _grade_github_source_case(messages, approvals, json.dumps(data), None, True)
    assert not checks["only_requested_fields"]
