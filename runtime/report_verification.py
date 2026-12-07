"""Markdown 报告任务的最小磁盘核验，不依赖模型的完成声明。"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from agent.tools import files as files_mod
from agent.tools.risk import TOOL_RISK_LEVELS
from agent.workspace import workspace_scope
from runtime.events import ReportVerification, ToolEnd, ToolStart


MAX_SOURCES = 200
MAX_SOURCE_BYTES = 50_000_000


def is_markdown_report_request(instruction: str) -> bool:
    """只对明确要求汇总全部 Markdown 的任务启用全量来源核验。"""
    return bool(
        # 来源必须是“全部 Markdown / 所有 .md 文件”。输出路径中的 .md
        # 不能单独触发此核验，否则 CSV 等任务会因没有 Markdown 原件被误判失败。
        re.search(
            r"(?:全部|所有|每份|每个|all(?:\s+the)?|every)\s*"
            r"(?:Markdown(?:\s*(?:文件|文档|学习文档))?|\.md\s*(?:文件|文档))",
            instruction, re.I,
        )
        and re.search(r"报告|总结|report|summary", instruction, re.I)
        and re.search(r"生成|保存|写入|create|save|write", instruction, re.I)
    )


class MarkdownReportVerifier:
    """记录运行前原件和实际工具调用，结束后核对报告及原件。"""

    def __init__(self, workspace: str) -> None:
        self.root = Path(workspace).resolve()
        self.sources: dict[str, str] = {}
        self.problem = ""
        self.started: dict[str, tuple[str, str]] = {}
        self.reads: set[str] = set()
        self.writes: list[str] = []
        try:
            total_bytes = 0
            with workspace_scope(self.root):
                visible = files_mod._iter_visible_files(self.root, files_mod._ScanStats())
                for path in visible:
                    if path.suffix.lower() != ".md":
                        continue
                    if len(self.sources) >= MAX_SOURCES:
                        raise ValueError("Markdown 文件超过 200 份，无法完整核验")
                    total_bytes += path.stat().st_size
                    if total_bytes > MAX_SOURCE_BYTES:
                        raise ValueError("Markdown 原件总大小超过 50 MB，无法完整核验")
                    self.sources[path.relative_to(self.root).as_posix()] = _digest(path)
        except (OSError, RuntimeError, ValueError) as exc:
            self.problem = str(exc)

    def observe(self, event: ToolStart | ToolEnd) -> None:
        """只记录真实成功的工具操作；审批请求和模型文本都不算。"""
        if isinstance(event, ToolStart):
            path = event.args.get("path")
            self.started[event.call_id] = (event.name, path if isinstance(path, str) else "")
            return
        call = self.started.pop(event.call_id, None)
        if call is None or not event.ok:
            return
        name, path = call
        if name == "read_file" and path.lower().endswith(".md"):
            self.reads.add(self._relative(path))
        elif TOOL_RISK_LEVELS.get(name) == "workspace_write":
            self.writes.append(path)

    def _relative(self, path: str) -> str:
        """统一工具接受的相对和工作区内绝对路径。"""
        target = (self.root / path).resolve()
        return target.relative_to(self.root).as_posix() if target.is_relative_to(self.root) else path

    def verify(self) -> ReportVerification:
        """返回客观检查项；任何未验证条件都不能算通过。"""
        checks = {
            "baseline_available": not self.problem and bool(self.sources),
            "one_report_write": len(self.writes) == 1,
            "report_created": False,
            "report_nonempty": False,
            "sections_present": False,
            "sources_referenced": False,
            "sources_read": False,
            "originals_unchanged": False,
        }
        path_text = ""
        try:
            if self.writes:
                candidate = (self.root / self.writes[0]).resolve()
                if candidate.is_relative_to(self.root):
                    path_text = str(candidate)
                    relative = candidate.relative_to(self.root).as_posix()
                    checks["report_created"] = (
                        candidate.suffix.lower() == ".md"
                        and relative not in self.sources
                        and candidate.is_file()
                    )
                    if checks["report_created"]:
                        text = candidate.read_text(encoding="utf-8")
                        checks["report_nonempty"] = bool(text.strip())
                        checks["sections_present"] = bool(re.search(r"(?m)^#\s+\S", text)) and len(
                            re.findall(r"(?m)^##\s+\S", text)
                        ) >= 2
                        checks["sources_referenced"] = all(source in text for source in self.sources)
            checks["sources_read"] = all(source in self.reads for source in self.sources)
            checks["originals_unchanged"] = bool(self.sources) and all(
                (self.root / source).is_file() and _digest(self.root / source) == digest
                for source, digest in self.sources.items()
            )
        except (OSError, UnicodeError, RuntimeError, ValueError) as exc:
            self.problem = str(exc)
        passed = all(checks.values()) and not self.problem
        failed = [name for name, ok in checks.items() if not ok]
        message = (
            "报告已核验：文件存在且非空，章节和来源齐全，原件未变。"
            if passed else "报告核验未通过：" + (self.problem or "、".join(failed))
        )
        return ReportVerification(
            status="passed" if passed else "failed",
            path=path_text or None,
            checks=checks,
            message=message,
        )


def _digest(path: Path) -> str:
    """分块计算原件摘要，避免把长文档一次读进内存。"""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
