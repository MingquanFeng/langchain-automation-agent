"""只读代码导航与 Git 审阅工具（P0 工程开发能力）。

所有工具均为 read_only，受当前工作区沙箱、敏感路径过滤与输出截断保护。
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Literal

from langchain_core.tools import tool

from ..redaction import redact_sensitive_text
from . import commands as commands_mod
from . import files as files_mod

MAX_OUTLINE_ITEMS = 200
MAX_OUTLINE_CHARS = 12_000
MAX_BATCH_QUERIES = 10
MAX_GIT_OUTPUT_CHARS = 12_000

_CODE_PATTERNS: dict[str, re.Pattern[str]] = {
    "js": re.compile(
        r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function\*?\s+([A-Za-z_$][\w$]*)|class\s+([A-Za-z_$][\w$]*)|(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>|(?:interface|type|enum)\s+([A-Za-z_$][\w$]*))"
    ),
    "rs": re.compile(
        r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl|mod)\s+([A-Za-z_][\w:<>]*)"
    ),
    "go": re.compile(
        r"^\s*(?:func\s+(?:\([^)]*\)\s*)?([A-Za-z_][\w]*)|type\s+([A-Za-z_][\w]*)\s+(?:struct|interface))"
    ),
    "md": re.compile(r"^(#{1,6})\s+(.+?)\s*$"),
}


def _format_py_arg(arg: ast.arg) -> str:
    if arg.annotation is not None:
        return f"{arg.arg}: {ast.unparse(arg.annotation)}"
    return arg.arg


def _format_py_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    params = [_format_py_arg(a) for a in node.args.posonlyargs]
    if node.args.posonlyargs:
        params.append("/")
    params.extend(_format_py_arg(a) for a in node.args.args)
    if node.args.vararg is not None:
        params.append(f"*{_format_py_arg(node.args.vararg)}")
    elif node.args.kwonlyargs:
        params.append("*")
    params.extend(_format_py_arg(a) for a in node.args.kwonlyargs)
    if node.args.kwarg is not None:
        params.append(f"**{_format_py_arg(node.args.kwarg)}")
    ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix} {node.name}({', '.join(params)}){ret}"


def _python_ast_outline(text: str) -> list[str] | None:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    items: list[str] = []

    def _visit(body: list[ast.stmt], indent: str = "") -> None:
        for node in body:
            if len(items) >= MAX_OUTLINE_ITEMS:
                return
            if isinstance(node, ast.ClassDef):
                bases = f"({', '.join(ast.unparse(b) for b in node.bases)})" if node.bases else ""
                end = getattr(node, "end_lineno", node.lineno)
                items.append(f"{indent}L{node.lineno}-L{end} class {node.name}{bases}")
                _visit(node.body, indent + "  ")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                end = getattr(node, "end_lineno", node.lineno)
                items.append(f"{indent}L{node.lineno}-L{end} {_format_py_signature(node)}")

    _visit(tree.body)
    return items


def _regex_outline(text: str, ext: str) -> list[str]:
    if ext in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}:
        kind = "js"
    elif ext == ".rs":
        kind = "rs"
    elif ext == ".go":
        kind = "go"
    elif ext in {".md", ".markdown"}:
        kind = "md"
    else:
        kind = "js"
    pat = _CODE_PATTERNS[kind]
    items: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if len(items) >= MAX_OUTLINE_ITEMS:
            break
        match = pat.match(line)
        if not match:
            continue
        preview = line.strip()
        if len(preview) > 160:
            preview = preview[:160] + "…"
        items.append(f"L{lineno} {preview}")
    return items


@tool(parse_docstring=True)
def code_outline(path: str) -> str:
    """提取工作区代码或 Markdown 文件的符号/标题结构大纲及行号范围，便于再按行号精准 read_file。

    Args:
        path: 相对于工作目录的文件路径。

    Returns:
        结构化大纲文本（含行号），或错误提示。
    """
    target, err = files_mod._resolve_safe(path)
    if target is None:
        return err
    if files_mod._is_sensitive_path(path, target):
        return "出于安全原因，不能读取敏感配置文件或密钥。"
    if rule_err := files_mod._check_workspace_rule(target):
        return rule_err
    if not target.exists():
        return f"文件不存在：{path}"
    if not target.is_file():
        return f"{path} 不是文件。"

    try:
        size = target.stat().st_size
        with target.open("rb") as handle:
            raw = handle.read(files_mod.MAX_READ_BYTES)
    except OSError as exc:
        return f"读取文件失败：{type(exc).__name__}: {exc}"
    if b"\x00" in raw[:8192]:
        return f"{path} 为二进制文件，无法提取代码大纲。"

    text = raw.decode("utf-8", errors="replace")
    ext = target.suffix.lower()
    items = _python_ast_outline(text) if ext == ".py" else None
    if items is None:
        items = _regex_outline(text, ext)

    rel = target.relative_to(files_mod.workspace_root())
    if not items:
        return f"{rel}（共 {len(text.splitlines())} 行）未识别出顶层符号或标题。"

    body = "\n".join(items)
    if len(body) > MAX_OUTLINE_CHARS:
        body = body[:MAX_OUTLINE_CHARS] + "\n…[大纲已截断]"
    note = ""
    if size > files_mod.MAX_READ_BYTES:
        note = f"\n[提示：文件超过 {files_mod.MAX_READ_BYTES} 字节，仅解析前部分]"
    elif len(items) >= MAX_OUTLINE_ITEMS:
        note = f"\n[提示：仅展示前 {MAX_OUTLINE_ITEMS} 个条目]"
    return f"{rel}（共 {len(text.splitlines())} 行）：\n{body}{note}"


@tool(parse_docstring=True)
def batch_search_text(
    queries: list[str],
    path: str = ".",
    pattern: str = "*",
    use_regex: bool = False,
    case_sensitive: bool = False,
    max_results_per_query: int = 30,
) -> str:
    """一次在工作区文本文件中批量检索多个关键字或正则表达式，减少多轮搜索往返。

    Args:
        queries: 要检索的关键字或正则列表（1-10 项）。
        path: 搜索起点，相对于工作目录，默认 '.'。
        pattern: 文件 glob 过滤，例如 '*.py'，默认 '*'。
        use_regex: 是否按正则表达式解析 queries，默认 False。
        case_sensitive: 是否区分大小写，默认 False。
        max_results_per_query: 每个查询最多返回条数（1-50），默认 30。

    Returns:
        按查询分组的「相对路径:行号: 内容预览」结果。
    """
    if not isinstance(queries, list) or not (1 <= len(queries) <= MAX_BATCH_QUERIES):
        return f"queries 必须是 1-{MAX_BATCH_QUERIES} 个非空字符串组成的列表。"
    if not 1 <= max_results_per_query <= 50:
        return "max_results_per_query 必须在 1-50 之间。"

    cleaned_queries: list[str] = []
    compiled: list[re.Pattern[str] | str] = []
    flags = 0 if case_sensitive else re.IGNORECASE
    for raw_q in queries:
        if not isinstance(raw_q, str) or not raw_q:
            return "queries 中不能包含空字符串。"
        if len(raw_q) > 300:
            return "单条 query 不能超过 300 个字符。"
        cleaned_queries.append(raw_q)
        if use_regex:
            try:
                compiled.append(re.compile(raw_q, flags))
            except re.error as exc:
                return f"正则表达式无效（{raw_q}）：{exc}"
        else:
            compiled.append(raw_q if case_sensitive else raw_q.casefold())

    root, err = files_mod._scan_root(path)
    if root is None:
        return err

    stats = files_mod._ScanStats()
    hits: list[list[str]] = [[] for _ in cleaned_queries]
    capped: list[bool] = [False] * len(cleaned_queries)
    ws = files_mod.workspace_root()

    for candidate in files_mod._iter_visible_files(root, stats):
        if not candidate.relative_to(root).match(pattern):
            continue
        try:
            size = candidate.stat().st_size
            with candidate.open("rb") as handle:
                raw = handle.read(files_mod.MAX_READ_BYTES)
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            stats.binary_files += 1
            continue
        if size > files_mod.MAX_READ_BYTES:
            stats.truncated_files += 1

        text = raw.decode("utf-8", errors="replace")
        rel = candidate.relative_to(ws)
        for line_number, line in enumerate(text.splitlines(), start=1):
            lowered = None if (use_regex or case_sensitive) else line.casefold()
            preview: str | None = None
            for idx, matcher in enumerate(compiled):
                if capped[idx]:
                    continue
                matched = (
                    bool(matcher.search(line))
                    if isinstance(matcher, re.Pattern)
                    else (matcher in (line if case_sensitive else lowered))  # type: ignore[operator]
                )
                if not matched:
                    continue
                if len(hits[idx]) >= max_results_per_query:
                    capped[idx] = True
                    continue
                if preview is None:
                    preview = line.strip().replace("\t", "    ")
                    if len(preview) > files_mod.MAX_SEARCH_LINE_CHARS:
                        preview = preview[: files_mod.MAX_SEARCH_LINE_CHARS] + "…"
                hits[idx].append(f"{rel}:{line_number}: {preview}")
        if all(capped):
            break

    sections: list[str] = []
    for idx, q in enumerate(cleaned_queries):
        if not hits[idx]:
            sections.append(f"## [{q}]（0 处匹配）")
        else:
            suffix = f"\n（已截断，仅展示前 {max_results_per_query} 处）" if capped[idx] else ""
            sections.append(f"## [{q}]（{len(hits[idx])} 处匹配）\n" + "\n".join(hits[idx]) + suffix)
    return "\n\n".join(sections) + files_mod._scan_filter_note(stats)


def _run_git(args: list[str], *, timeout: int = 15) -> tuple[int | None, str]:
    ws = files_mod.workspace_root()
    if not ws.is_dir():
        return None, "当前工作目录不存在。"
    env = commands_mod._safe_environment()
    git_bin = shutil.which("git", path=env.get("PATH", "")) or shutil.which("git")
    if git_bin is None:
        return None, "当前环境未找到 git 可执行文件。"
    try:
        proc = subprocess.run(
            [git_bin, "--no-pager", *args],
            cwd=str(ws),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, f"git 命令执行超时（{timeout} 秒）。"
    except OSError as exc:
        return None, f"执行 git 失败：{type(exc).__name__}: {exc}"

    output = (proc.stdout or "") + (f"\n[stderr]\n{proc.stderr}" if proc.stderr else "")
    output = redact_sensitive_text(output.strip())
    if len(output) > MAX_GIT_OUTPUT_CHARS:
        output = output[:MAX_GIT_OUTPUT_CHARS] + "\n…[输出已截断]"
    return proc.returncode, output


def _run_git_readonly(args: list[str]) -> str:
    code, output = _run_git(args, timeout=15)
    if code is None:
        return output
    if code != 0:
        return output or f"git 命令返回非零退出码 {code}。"
    return output or "（无输出）"


def _validate_optional_git_path(path: str) -> tuple[str | None, str]:
    cleaned = (path or "").strip()
    if not cleaned:
        return None, ""
    target, err = files_mod._resolve_safe(cleaned)
    if target is None:
        return None, err
    if files_mod._is_sensitive_path(cleaned, target):
        return None, "出于安全原因，不能查看敏感配置文件或密钥的 Git 变更。"
    if rule_err := files_mod._check_workspace_rule(target):
        return None, rule_err
    return str(target.relative_to(files_mod.workspace_root())), ""


@tool(parse_docstring=True)
def git_status() -> str:
    """查看当前工作区的只读 Git 状态（分支与变更文件列表）。

    Returns:
        `git status --short --branch` 的输出。
    """
    return _run_git_readonly(["status", "--short", "--branch"])


@tool(parse_docstring=True)
def git_diff(path: str = "", staged: bool = False, stat_only: bool = False) -> str:
    """查看当前工作区的只读 Git 差异。

    Args:
        path: 可选，限制查看工作区内指定文件或目录的差异。
        staged: 是否查看已暂存（--staged）差异，默认 False。
        stat_only: 是否仅返回变更统计（--stat），默认 False。

    Returns:
        Git diff 文本或变更统计。
    """
    rel, err = _validate_optional_git_path(path)
    if err:
        return err
    args = ["diff"]
    if staged:
        args.append("--staged")
    if stat_only:
        args.append("--stat")
    if rel:
        args.extend(["--", rel])
    return _run_git_readonly(args)


@tool(parse_docstring=True)
def git_log(limit: int = 10, path: str = "") -> str:
    """查看当前工作区的只读 Git 提交历史。

    Args:
        limit: 返回最近提交条数（1-50），默认 10。
        path: 可选，限制查看指定文件或目录的提交记录。

    Returns:
        单行提交历史列表。
    """
    if not 1 <= limit <= 50:
        return "limit 必须在 1-50 之间。"
    rel, err = _validate_optional_git_path(path)
    if err:
        return err
    args = ["log", "--oneline", "--no-decorate", f"-n{limit}"]
    if rel:
        args.extend(["--", rel])
    return _run_git_readonly(args)


CODE_NAV_TOOLS = [code_outline, batch_search_text, git_status, git_diff, git_log]


_GIT_BRANCH_FORBIDDEN_RE = re.compile(r"[\s~^:?*\[\]\\]|@{|\.\.|\x00")


def _validate_git_write_path(path: object) -> tuple[str | None, str]:
    if not isinstance(path, str) or not path.strip():
        return None, "路径必须是非空字符串。"
    cleaned = path.strip()
    if cleaned.startswith("-"):
        return None, f"非法路径参数：{cleaned}"
    rel, err = _validate_optional_git_path(cleaned)
    if err:
        return None, err
    if not rel or rel == ".":
        return None, "请明确指定要暂存的文件或子目录路径，禁止使用 `.` 批量暂存整个工作区。"
    return rel, ""


def _validate_git_stage_paths(raw_paths: object) -> tuple[list[str] | None, str]:
    if not isinstance(raw_paths, list) or not raw_paths:
        return None, "paths 必须是非空文件路径列表。"
    if len(raw_paths) > 100:
        return None, "单次最多暂存 100 个路径。"
    validated: list[str] = []
    for item in raw_paths:
        rel, err = _validate_git_write_path(item)
        if err or rel is None:
            return None, err
        if rel not in validated:
            validated.append(rel)
    return validated, ""


def _validate_git_branch_name(name: object) -> tuple[str | None, str]:
    if not isinstance(name, str) or not name.strip():
        return None, "分支名不能为空。"
    cleaned = name.strip()
    if len(cleaned) > 120:
        return None, "分支名长度不能超过 120 个字符。"
    if cleaned.startswith("-") or cleaned.startswith("/") or cleaned.endswith("/") or cleaned.endswith(".") or cleaned.endswith(".lock"):
        return None, f"非法分支名：{cleaned}"
    if _GIT_BRANCH_FORBIDDEN_RE.search(cleaned):
        return None, f"分支名包含非法字符：{cleaned}"
    return cleaned, ""


def _current_git_branch() -> str:
    code, out = _run_git(["rev-parse", "--abbrev-ref", "HEAD"])
    if code == 0 and out:
        return out.splitlines()[0].strip()
    return "(未知分支)"


def prepare_git_preview(tool_name: str, args: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """为高风险 Git 变更工具生成审批预览数据（仅只读查询，不修改仓库）。"""
    branch = _current_git_branch()
    if tool_name == "git_stage":
        unstage = args.get("unstage", False)
        if not isinstance(unstage, bool):
            return {"branch": branch, "paths": []}, "unstage 必须是布尔值。"
        rel_paths, err = _validate_git_stage_paths(args.get("paths"))
        if err or rel_paths is None:
            return {"branch": branch, "paths": []}, err
        diff_args = ["diff", "--stat"]
        if unstage:
            diff_args.append("--staged")
        diff_args.extend(["--", *rel_paths])
        _, diff_stat = _run_git(diff_args)
        action_label = "取消暂存" if unstage else "暂存"
        return {
            "action": "unstage" if unstage else "stage",
            "branch": branch,
            "paths": rel_paths,
            "diff_summary": diff_stat or "（无文本 diff，可能为新增未跟踪文件）",
            "summary": f"{action_label} {len(rel_paths)} 个路径",
        }, ""

    if tool_name == "git_commit":
        raw_msg = args.get("message")
        if not isinstance(raw_msg, str) or not raw_msg.strip():
            return {"branch": branch, "message": "", "staged_files": []}, "commit message 不能为空。"
        message = raw_msg.strip()
        if "\x00" in message or len(message) > 2000:
            return {"branch": branch, "message": message[:100], "staged_files": []}, "commit message 长度或内容无效。"
        code, names_out = _run_git(["diff", "--cached", "--name-status"])
        if code != 0:
            return {"branch": branch, "message": message, "staged_files": []}, names_out or "无法读取已暂存变更。"
        staged_files = [line.strip() for line in names_out.splitlines() if line.strip()]
        if not staged_files:
            return {
                "branch": branch,
                "message": message,
                "staged_files": [],
            }, "当前没有已暂存（staged）的变更，无法提交。请先使用 git_stage 暂存文件。"
        _, diff_stat = _run_git(["diff", "--cached", "--stat"])
        _, diff_text = _run_git(["diff", "--cached"])
        return {
            "branch": branch,
            "message": message,
            "staged_files": staged_files,
            "diff_summary": diff_stat or "",
            "diff": diff_text or "",
            "summary": f"提交 {len(staged_files)} 个已暂存文件到 {branch}",
        }, ""

    if tool_name == "git_branch":
        action = args.get("action", "list")
        if action not in {"list", "create", "switch"}:
            return {"current_branch": branch, "action": str(action), "name": ""}, "git_branch 仅支持 list、create、switch 操作。"
        name = ""
        if action in {"create", "switch"}:
            validated_name, err = _validate_git_branch_name(args.get("name"))
            if err or validated_name is None:
                return {"current_branch": branch, "action": action, "name": ""}, err
            name = validated_name
        return {
            "action": action,
            "name": name,
            "current_branch": branch,
            "summary": "列出本地分支" if action == "list" else f"{'创建并切换' if action == 'create' else '切换'}到分支 {name}",
        }, ""

    return dict(args), f"不支持的 Git 预览工具：{tool_name}"


@tool(parse_docstring=True)
def git_stage(paths: list[str], unstage: bool = False) -> str:
    """在当前工作区暂存或取消暂存指定文件（高风险，需逐次审批）。

    Args:
        paths: 要暂存或取消暂存的工作区内文件或子目录路径列表（禁止使用 `.`）。
        unstage: 是否取消暂存（执行 `git reset HEAD --`），默认 False。

    Returns:
        暂存结果与当前状态摘要。
    """
    if not isinstance(unstage, bool):
        return "unstage 必须是布尔值。"
    rel_paths, err = _validate_git_stage_paths(paths)
    if err or rel_paths is None:
        return err
    args = ["reset", "HEAD", "--", *rel_paths] if unstage else ["add", "--", *rel_paths]
    code, output = _run_git(args)
    if code is None or code != 0:
        return output or f"git {'reset' if unstage else 'add'} 失败（退出码 {code}）。"
    _, status_out = _run_git(["status", "--short", "--", *rel_paths])
    action = "已取消暂存" if unstage else "已暂存"
    return f"{action} {len(rel_paths)} 个路径。\n{status_out}" if status_out else f"{action} {len(rel_paths)} 个路径。"


@tool(parse_docstring=True)
def git_commit(message: str) -> str:
    """将当前工作区已暂存（staged）的变更提交到本地分支（高风险，需逐次审批）。

    Args:
        message: 提交说明（commit message，非空，最多 2000 字符）。

    Returns:
        Git commit 结果输出。
    """
    if not isinstance(message, str) or not message.strip():
        return "commit message 不能为空。"
    cleaned = message.strip()
    if "\x00" in cleaned or len(cleaned) > 2000:
        return "commit message 长度或内容无效。"
    code, names_out = _run_git(["diff", "--cached", "--name-only"])
    if code is None or code != 0:
        return names_out or "无法检查已暂存变更。"
    if not names_out.strip():
        return "当前没有已暂存（staged）的变更，请先使用 git_stage 暂存要提交的文件。"
    commit_code, output = _run_git(["commit", "-m", cleaned], timeout=20)
    if commit_code is None or commit_code != 0:
        return output or f"git commit 失败（退出码 {commit_code}）。"
    return output or "已提交。"


@tool(parse_docstring=True)
def git_branch(action: Literal["list", "create", "switch"] = "list", name: str = "") -> str:
    """受控管理当前工作区的本地 Git 分支（仅支持 list/create/switch，禁止强制删除或强推）。

    Args:
        action: 操作类型，支持 `list`（列出本地分支）、`create`（新建并切换分支）、`switch`（切换分支）。
        name: 当 action 为 `create` 或 `switch` 时必填的目标分支名。

    Returns:
        分支列表或切换结果。
    """
    if action not in {"list", "create", "switch"}:
        return "git_branch 仅支持 list、create、switch 操作，禁止破坏性分支删除或历史改写。"
    if action == "list":
        code, output = _run_git(["branch", "--list", "--no-color"])
        if code is None or code != 0:
            return output or f"git branch 失败（退出码 {code}）。"
        return output or "（无本地分支）"
    branch_name, err = _validate_git_branch_name(name)
    if err or branch_name is None:
        return err
    cmd = ["checkout", "-b", branch_name] if action == "create" else ["checkout", branch_name]
    code, output = _run_git(cmd)
    if code is None or code != 0:
        return output or f"git checkout 失败（退出码 {code}）。"
    return output or f"已切换到分支 {branch_name}。"


GIT_WRITE_TOOLS = [git_stage, git_commit, git_branch]
