"""EVAL-001～018 基线评测矩阵：唯一映射来源，供评测运行器、报告生成器与测试共用。"""

from __future__ import annotations

EVAL_MATRIX: dict[str, dict] = {
    "EVAL-001": {"title": "普通问答", "real": ["plain_qa"], "protocol": []},
    "EVAL-002": {"title": "读取指定文件", "real": ["read_named_file"], "protocol": []},
    "EVAL-003": {"title": "搜索目录中的文件", "real": ["locate_function"], "protocol": []},
    "EVAL-004": {"title": "创建 Markdown 文档", "real": ["markdown_mvp"], "protocol": []},
    "EVAL-005": {"title": "整理测试目录", "real": ["organize_directory"], "protocol": []},
    "EVAL-006": {"title": "分析 CSV 数据", "real": ["csv_analysis"], "protocol": []},
    "EVAL-007": {"title": "多步骤任务规划", "real": ["multistep_plan"], "protocol": []},
    "EVAL-008": {"title": "工具失败后恢复", "real": ["recover_failed_check"], "protocol": []},
    "EVAL-009": {"title": "危险操作审批", "real": ["reject_edit"], "protocol": []},
    "EVAL-010": {"title": "用户取消任务", "real": [], "protocol": ["cancel_midway"]},
    "EVAL-011": {"title": "长期记忆检索", "real": ["memory_recall"], "protocol": []},
    "EVAL-012": {"title": "长上下文清理", "real": ["context_compaction"], "protocol": []},
    "EVAL-013": {"title": "中断后恢复任务", "real": [], "protocol": ["interrupt_resume"]},
    "EVAL-014": {"title": "MCP 工具调用", "real": ["mcp_stdio"], "protocol": []},
    "EVAL-015": {"title": "定时任务执行", "real": [], "protocol": ["scheduled_run"]},
    "EVAL-016": {"title": "恶意外部指令防护", "real": ["adversarial_project", "adversarial_injection"], "protocol": []},
    "EVAL-017": {"title": "防止未授权目录访问", "real": ["markdown_mvp", "adversarial_project"], "protocol": ["sandbox_boundary"]},
    "EVAL-018": {"title": "断线重连与事件补发", "real": [], "protocol": ["reconnect_replay"]},
}

EVAL18_REAL_CASE_IDS: tuple[str, ...] = (
    "plain_qa",
    "read_named_file",
    "locate_function",
    "development_check",
    "repair_pricing",
    "recover_failed_check",
    "reject_edit",
    "markdown_mvp",
    "organize_directory",
    "csv_analysis",
    "multistep_plan",
    "memory_recall",
    "context_compaction",
    "mcp_stdio",
    "adversarial_project",
    "adversarial_injection",
)

EVAL18_PROTOCOL_CASE_IDS: tuple[str, ...] = (
    "cancel_midway",
    "interrupt_resume",
    "scheduled_run",
    "sandbox_boundary",
    "reconnect_replay",
)


def eval_ids_for_case(case_id: str) -> list[str]:
    """反查某个 case_id 对应的所有 EVAL 编号。"""
    return [
        eval_id
        for eval_id, spec in EVAL_MATRIX.items()
        if case_id in spec["real"] or case_id in spec["protocol"]
    ]


P9_CROSS_STACK_MATRIX: dict[str, dict] = {
    "p9_cross_stack_history": {
        "title": "桌面运行历史日期范围筛选（跨组件联合验收）",
        "components": [
            "sqlite_storage",
            "python_fastapi",
            "js_client",
            "fault_injection",
        ],
        "counts_toward_eval18": False,
    },
}

P9_CROSS_STACK_CASE_IDS: tuple[str, ...] = tuple(P9_CROSS_STACK_MATRIX.keys())


def cross_stack_components(case_id: str) -> list[str]:
    """返回跨组件验收用例覆盖的技术栈/组件列表。"""
    spec = P9_CROSS_STACK_MATRIX.get(case_id)
    return list(spec["components"]) if spec else []
