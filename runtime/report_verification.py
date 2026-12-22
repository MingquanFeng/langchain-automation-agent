"""工作区成果的最小磁盘核验，不依赖模型的完成声明。"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import Any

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


def is_csv_report_request(instruction: str) -> bool:
    """对明确要求分析 CSV 并生成报告的任务启用 CSV 磁盘核验。"""
    if is_markdown_report_request(instruction):
        return False
    return bool(
        re.search(r"(?:\.csv\b|\bcsv\b)", instruction, re.I)
        and re.search(r"报告|总结|分析|report|summary|analysis", instruction, re.I)
        and re.search(r"生成|保存|写入|输出|create|save|write", instruction, re.I)
    )


_NEGATED_WRITE_RE = re.compile(
    r"(?:不要|不用|无需|不必|切勿|禁止|不能|不可|别|勿|暂不|先不|不|do\s+not|don't|without)\s*"
    r"(?:再)?\s*(?:写入|保存|生成|创建|新建|修改|编辑|改动|变更|追加|删除|移动|复制|导出|write|save|create|edit|modify|append|delete|move|copy)"
    r"[^，。；,.!?\n]*",
    re.I,
)

# 仅描述“计划/规划中拟修改什么”的子句属于只读规划，不代表要求本轮立即写入磁盘。
_PLAN_ONLY_CLAUSE_RE = re.compile(
    r"(?:(?:计划|规划|方案|设计|说明|列出|梳理|评估|分析)\s*(?:如何|怎样|拟|待|需要|要)?\s*"
    r"(?:修改|编辑|改动|写入|新建|创建|删除)[^，。；,.!?\n]*)"
    r"|(?:拟(?:修改|编辑|改动|写入|新建|创建|删除)[^，。；,.!?\n]*)"
    r"|\b(?:plan|outline|propose)\s+(?:how\s+to\s+)?(?:modify|edit|write|create|update|delete)\b[^,.;!?\n]*",
    re.I,
)

# 明确要求全程只读或仅输出计划（不要求在后续步骤生成磁盘文件）的指令。
_READONLY_PLAN_GUARD_RE = re.compile(
    r"(?:全程|仅|只|保持)\s*只读"
    r"|(?:不要|不用|无需|不必|切勿|禁止|不能|不可|别|勿|暂不|先不)\s*(?:写入|保存|创建|新建|修改|编辑|改动|变更|触碰)\s*(?:任何|任意|磁盘|工作区|项目|代码|本地)\s*(?:文件|代码|内容|磁盘)?"
    r"|(?:暂不|先不)\s*(?:修改|改动|编辑|写入|执行)\s*(?:代码|文件|磁盘)?"
    r"|(?:只|仅|先)\s*(?:做|输出|生成|制定|给出)\s*(?:只读)?(?:分析|定位|规划|开发计划|执行计划|计划|权限预览)"
    r"|\b(?:read[- ]?only|plan[- ]?only)\b"
    r"|\b(?:do\s+not|don't|without)\s+(?:write|edit|modify|change|touch)\s+any\s+files?\b",
    re.I,
)

_SEQUENTIAL_FILE_OUTPUT_RE = re.compile(
    r"(?:然后|接着|随后|最后)\s*(?:再)?\s*(?:写入|保存|生成|创建|输出|导出)[^，。；,.!?\n]*[\w./-]+\.(?:md|txt|json|csv|docx|xlsx|py|js|ts|html|css|ya?ml|toml|xml|log)\b",
    re.I,
)


_WRITE_QUESTION_RE = re.compile(
    r"(?:是否|需不需要|需要(?:审批|授权|确认|批准)吗|要不要|能不能|会不会|可以.*吗)"
    r"|(?:吗|呢|么)[？?/\s]*$"
    r"|[？?]\s*$",
    re.I,
)
_EXPLICIT_FILE_TARGET_RE = re.compile(
    r"[\w./-]+\.(?:md|txt|json|csv|docx|xlsx|py|js|ts|jsx|tsx|html|css|ya?ml|toml|xml|log)\b",
    re.I,
)


def is_file_write_request(instruction: str) -> bool:
    """判断指令是否明确要求在工作区创建、修改、移动或删除文件/目录。"""
    if _READONLY_PLAN_GUARD_RE.search(instruction) and not _SEQUENTIAL_FILE_OUTPUT_RE.search(instruction):
        return False
    cleaned = _NEGATED_WRITE_RE.sub("", instruction)
    cleaned = _PLAN_ONLY_CLAUSE_RE.sub("", cleaned).strip()
    if _WRITE_QUESTION_RE.search(cleaned) and not _EXPLICIT_FILE_TARGET_RE.search(cleaned):
        return False
    if re.search(
        r"(?:写入|保存|生成|创建|新建|修改|编辑|追加|删除|移动|复制|导出)\s*(?:到|为)?\s*(?:文件|目录|文件夹|报告|JSON|CSV|Markdown)"
        r"|(?:write|save|create|edit|append|delete|move|copy)\s+(?:to\s+)?(?:a\s+|the\s+)?(?:file|directory|folder|report)\b",
        cleaned, re.I,
    ):
        return True
    return bool(
        _EXPLICIT_FILE_TARGET_RE.search(cleaned)
        and re.search(r"写入|保存|生成|创建|新建|修改|编辑|追加|删除|移动|复制|导出|\b(?:write|save|create|edit|append|delete|move|copy)\b", cleaned, re.I)
    )


def has_report_verification_request(instruction: str) -> bool:
    """判断任务是否带全量报告核验状态（用于限制自动续跑）。"""
    return is_markdown_report_request(instruction) or is_csv_report_request(instruction)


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


class CsvReportVerifier:
    """记录运行前 CSV 原件与实际工具调用，结束后核对分析报告及原件。"""

    def __init__(self, workspace: str, instruction: str = "") -> None:
        self.root = Path(workspace).resolve()
        self.sources: dict[str, str] = {}
        self.target_sources: dict[str, str] = {}
        self.problem = ""
        self.started: dict[str, tuple[str, str]] = {}
        self.reads: set[str] = set()
        self.writes: list[str] = []
        self.chart_writes: list[str] = []
        try:
            total_bytes = 0
            with workspace_scope(self.root):
                visible = files_mod._iter_visible_files(self.root, files_mod._ScanStats())
                for path in visible:
                    if path.suffix.lower() != ".csv":
                        continue
                    if len(self.sources) >= MAX_SOURCES:
                        raise ValueError("CSV 文件超过 200 份，无法完整核验")
                    total_bytes += path.stat().st_size
                    if total_bytes > MAX_SOURCE_BYTES:
                        raise ValueError("CSV 原件总大小超过 50 MB，无法完整核验")
                    self.sources[path.relative_to(self.root).as_posix()] = _digest(path)
            mentioned = {m.lower() for m in re.findall(r"[\w./-]+\.csv", instruction, re.I)}
            if mentioned:
                self.target_sources = {
                    rel: digest for rel, digest in self.sources.items()
                    if rel.lower() in mentioned or Path(rel).name.lower() in mentioned
                }
            if not self.target_sources:
                self.target_sources = dict(self.sources)
        except (OSError, RuntimeError, ValueError) as exc:
            self.problem = str(exc)

    def observe(self, event: ToolStart | ToolEnd) -> None:
        if isinstance(event, ToolStart):
            path = event.args.get("path")
            self.started[event.call_id] = (event.name, path if isinstance(path, str) else "")
            return
        call = self.started.pop(event.call_id, None)
        if call is None or not event.ok:
            return
        name, path = call
        if name in {"read_csv", "read_file"} and path.lower().endswith(".csv"):
            self.reads.add(self._relative(path))
        elif TOOL_RISK_LEVELS.get(name) == "workspace_write":
            if name == "generate_chart" or path.lower().endswith(".svg"):
                self.chart_writes.append(path)
            else:
                self.writes.append(path)

    def _relative(self, path: str) -> str:
        target = (self.root / path).resolve()
        return target.relative_to(self.root).as_posix() if target.is_relative_to(self.root) else path

    def verify(self) -> ReportVerification:
        checks = {
            "baseline_available": not self.problem and bool(self.target_sources),
            "one_report_write": len(self.writes) == 1,
            "report_created": False,
            "report_nonempty": False,
            "sections_present": False,
            "sources_referenced": False,
            "sources_read": False,
            "originals_unchanged": False,
        }
        if self.chart_writes:
            checks["charts_verified"] = False
        path_text = ""
        try:
            if self.chart_writes:
                charts_ok = True
                for chart_raw in self.chart_writes:
                    chart_path = (self.root / chart_raw).resolve()
                    if not chart_path.is_relative_to(self.root):
                        charts_ok = False
                        break
                    chart_rel = chart_path.relative_to(self.root).as_posix()
                    if chart_rel in self.sources or not chart_path.is_file():
                        charts_ok = False
                        break
                    if chart_path.suffix.lower() == ".svg":
                        svg_text = chart_path.read_text(encoding="utf-8").lower()
                        if "<svg" not in svg_text or "</svg>" not in svg_text:
                            charts_ok = False
                            break
                    elif chart_path.stat().st_size <= 0:
                        charts_ok = False
                        break
                checks["charts_verified"] = charts_ok
            if self.writes:
                candidate = (self.root / self.writes[0]).resolve()
                if candidate.is_relative_to(self.root):
                    path_text = str(candidate)
                    relative = candidate.relative_to(self.root).as_posix()
                    checks["report_created"] = (
                        relative not in self.sources and candidate.is_file()
                    )
                    if checks["report_created"]:
                        text = candidate.read_text(encoding="utf-8")
                        checks["report_nonempty"] = bool(text.strip())
                        if candidate.suffix.lower() == ".md":
                            checks["sections_present"] = bool(re.search(r"(?m)^#{1,2}\s+\S", text))
                        elif candidate.suffix.lower() == ".json":
                            json.loads(text)
                            checks["sections_present"] = True
                        else:
                            checks["sections_present"] = bool(text.strip())
                        checks["sources_referenced"] = all(
                            source in text or Path(source).name in text
                            for source in self.target_sources
                        )
            checks["sources_read"] = bool(self.target_sources) and all(
                source in self.reads for source in self.target_sources
            )
            checks["originals_unchanged"] = bool(self.sources) and all(
                (self.root / source).is_file() and _digest(self.root / source) == digest
                for source, digest in self.sources.items()
            )
        except (OSError, UnicodeError, RuntimeError, ValueError) as exc:
            self.problem = str(exc)
        passed = all(checks.values()) and not self.problem
        failed = [name for name, ok in checks.items() if not ok]
        message = (
            "CSV 分析报告已核验：文件存在且非空，已读取并引用原件，原件未变。"
            if passed else "报告核验未通过：" + (self.problem or "、".join(failed))
        )
        return ReportVerification(
            status="passed" if passed else "failed",
            path=path_text or None,
            checks=checks,
            message=message,
        )


class GeneralWriteVerifier:
    """一般文件写入成果核验：只在明确要求写入或实际发生写工具调用时启用。"""

    def __init__(
        self,
        workspace: str,
        instruction: str = "",
        *,
        explicit_request: bool | None = None,
    ) -> None:
        self.root = Path(workspace).resolve()
        self.explicit_request = (
            is_file_write_request(instruction) if explicit_request is None else bool(explicit_request)
        )
        self.started: dict[str, tuple[str, dict[str, Any]]] = {}
        self.attempted_writes = 0
        self.succeeded_ops: list[tuple[str, dict[str, Any]]] = []

    def observe(self, event: ToolStart | ToolEnd) -> None:
        if isinstance(event, ToolStart):
            if TOOL_RISK_LEVELS.get(event.name) == "workspace_write":
                self.attempted_writes += 1
                self.started[event.call_id] = (event.name, dict(event.args))
            return
        call = self.started.pop(event.call_id, None)
        if call is None or not event.ok:
            return
        self.succeeded_ops.append(call)

    def _resolve_in_workspace(self, raw: Any) -> Path | None:
        if not isinstance(raw, str) or not raw.strip():
            return None
        candidate = (self.root / raw).resolve()
        return candidate if candidate.is_relative_to(self.root) else None

    def _verify_op(self, name: str, args: dict[str, Any]) -> tuple[bool, Path | None]:
        if name == "create_directory":
            target = self._resolve_in_workspace(args.get("path"))
            return bool(target and target.is_dir()), None
        if name in {"delete_file", "delete_directory"}:
            target = self._resolve_in_workspace(args.get("path"))
            return bool(target and not target.exists()), None
        if name == "move_file":
            src = self._resolve_in_workspace(args.get("source"))
            dst = self._resolve_in_workspace(args.get("destination"))
            ok = bool(src and dst and dst.is_file() and (src == dst or not src.exists()))
            return ok, dst if ok else None
        if name == "move_directory":
            src = self._resolve_in_workspace(args.get("source"))
            dst = self._resolve_in_workspace(args.get("destination"))
            ok = bool(src and dst and dst.is_dir() and (src == dst or not src.exists()))
            return ok, None
        if name == "copy_file":
            dst = self._resolve_in_workspace(args.get("destination"))
            ok = bool(dst and dst.is_file())
            return ok, dst if ok else None
        if name == "copy_directory":
            dst = self._resolve_in_workspace(args.get("destination"))
            return bool(dst and dst.is_dir()), None
        if name == "edit_files":
            edits = args.get("edits") if isinstance(args.get("edits"), list) else args.get("files")
            if not isinstance(edits, list) or not edits:
                return False, None
            last_target = None
            for item in edits:
                target = self._resolve_in_workspace(item.get("path") if isinstance(item, dict) else None)
                if not target or not target.is_file():
                    return False, None
                last_target = target
            return True, last_target
        target = self._resolve_in_workspace(args.get("path"))
        if not target or not target.is_file():
            return False, None
        suffix = target.suffix.lower()
        if name == "save_json" or suffix == ".json":
            try:
                text = target.read_text(encoding="utf-8")
                json.loads(text)
                return bool(text.strip()), target
            except (OSError, UnicodeError, ValueError):
                return False, None
        if suffix == ".csv":
            import csv

            try:
                with target.open("r", encoding="utf-8", newline="") as handle:
                    rows = list(csv.reader(handle))
                return any(any(cell.strip() for cell in row) for row in rows), target
            except (OSError, UnicodeError, csv.Error):
                return False, None
        if name == "generate_chart" or suffix == ".svg":
            try:
                text = target.read_text(encoding="utf-8")
                return "<svg" in text.lower() and "</svg>" in text.lower(), target
            except (OSError, UnicodeError):
                return False, None
        if name == "write_docx" or suffix == ".docx":
            try:
                if target.stat().st_size <= 0 or not zipfile.is_zipfile(target):
                    return False, None
                with zipfile.ZipFile(target) as archive:
                    if archive.testzip() is not None:
                        return False, None
                rel = target.relative_to(self.root).as_posix()
                with workspace_scope(self.root):
                    raw = files_mod.read_docx.func(rel)
                payload = json.loads(raw)
                return isinstance(payload, dict) and isinstance(payload.get("paragraphs"), list), target
            except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
                return False, None
        if name == "write_xlsx" or suffix == ".xlsx":
            try:
                if target.stat().st_size <= 0 or not zipfile.is_zipfile(target):
                    return False, None
                with zipfile.ZipFile(target) as archive:
                    if archive.testzip() is not None:
                        return False, None
                rel = target.relative_to(self.root).as_posix()
                with workspace_scope(self.root):
                    raw = files_mod.read_xlsx.func(rel)
                payload = json.loads(raw)
                return (
                    isinstance(payload, dict)
                    and isinstance(payload.get("sheets"), list)
                    and bool(payload["sheets"])
                    and isinstance(payload.get("rows"), list)
                ), target
            except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
                return False, None
        if name == "write_file" and args.get("content") == "":
            return True, target
        return target.stat().st_size > 0, target

    def verify(self) -> ReportVerification | None:
        if not self.explicit_request and self.attempted_writes == 0:
            return None
        checks = {
            "write_executed": bool(self.succeeded_ops),
            "targets_verified": False,
        }
        primary_path: Path | None = None
        verified_paths: list[str] = []
        if self.succeeded_ops:
            all_ok = True
            for name, args in self.succeeded_ops:
                ok, file_path = self._verify_op(name, args)
                if not ok:
                    all_ok = False
                elif file_path is not None and file_path.is_file():
                    primary_path = file_path
                    resolved_str = str(file_path.resolve())
                    if resolved_str not in verified_paths:
                        verified_paths.append(resolved_str)
            checks["targets_verified"] = all_ok
        passed = checks["write_executed"] and checks["targets_verified"]
        if passed:
            message = "文件写入成果已核验：磁盘目标与预期一致。"
        elif not checks["write_executed"]:
            message = "文件写入核验未通过：未检测到成功执行的写入操作。"
        else:
            message = "文件写入核验未通过：磁盘目标不存在或内容校验失败。"
        return ReportVerification(
            status="passed" if passed else "failed",
            path=str(primary_path) if primary_path is not None else None,
            paths=verified_paths if passed else [],
            checks=checks,
            message=message,
        )


def create_output_verifier(
    workspace: str,
    instruction: str,
    *,
    has_repair_session: bool = False,
    execution_mode: str = "standard",
) -> MarkdownReportVerifier | CsvReportVerifier | GeneralWriteVerifier | None:
    """按任务类型选择最小客观结果核验器；只读模式不把未写入判为失败。"""
    if execution_mode == "readonly":
        return None if has_repair_session else GeneralWriteVerifier(workspace, instruction, explicit_request=False)
    if is_markdown_report_request(instruction):
        return MarkdownReportVerifier(workspace)
    if is_csv_report_request(instruction):
        return CsvReportVerifier(workspace, instruction)
    if not has_repair_session:
        return GeneralWriteVerifier(workspace, instruction)
    return None


def _digest(path: Path) -> str:
    """分块计算原件摘要，避免把长文档一次读进内存。"""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
