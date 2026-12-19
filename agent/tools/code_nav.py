"""只读代码导航与 Git 审阅工具（P0 工程开发能力）。

所有工具均为 read_only，受当前工作区沙箱、敏感路径过滤与输出截断保护。
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import tomllib
from collections import defaultdict
from pathlib import Path
from typing import Any, Literal

from langchain.tools import ToolRuntime, tool

from ..context import AgentContext, check_current_cancelled, resolve_runtime_store
from ..redaction import redact_sensitive_text
from ..workspace import current_workspace_rules, match_workspace_rule
from ..change_tracking import reconcile_copy
from . import commands as commands_mod
from . import files as files_mod

MAX_OUTLINE_ITEMS = 200
MAX_OUTLINE_CHARS = 12_000
MAX_BATCH_QUERIES = 10
MAX_GIT_OUTPUT_CHARS = 12_000
MAX_PROJECT_SUMMARY_CHARS = 12_000
MAX_PROJECT_SCAN_FILES = 2_000
MAX_SUBPROJECTS = 12
MAX_README_READ_BYTES = 4_096
MAX_ENTRY_PROBE_BYTES = 16_384
MAX_TRACE_FILE_BYTES = 2_000_000
MAX_TRACE_SUMMARY_CHARS = 12_000
MAX_TRACE_DEPTH = 3
MAX_IMPACT_QUERIES = 5
MAX_IMPACT_SUMMARY_CHARS = 12_000

_MANIFEST_FILENAMES = frozenset({
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "pytest.ini",
    "package.json",
    "Cargo.toml",
    "go.mod",
})
_SOURCE_EXTS = frozenset({
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".html", ".css", ".vue", ".svelte", ".rs", ".go", ".sql",
})
_TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__"})
_README_NAMES = ("README.md", "README.rst", "README.txt", "readme.md")
_ENTRY_HINT_RE = re.compile(
    r"(?:uvicorn\s+\S+|\b[A-Za-z_][\w.]*:[A-Za-z_]\w*\b|\b(?:GET|POST|PUT|PATCH|DELETE)\s+/\S*|"
    r"\b(?:pytest|npm\s+run\s+\S+|cargo\s+(?:test|run|check)|go\s+(?:test|run))\b)"
)
_PY_ENTRY_FILENAMES = frozenset({"main.py", "app.py", "server.py", "cli.py", "wsgi.py", "asgi.py", "__main__.py"})
_PY_ENTRY_MARKER_RE = re.compile(
    r"""FastAPI\s*\(|Flask\s*\(|if\s+__name__\s*==\s*['"]__main__['"]"""
)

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


_TS_LANG_BY_EXT: dict[str, str] = {
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "tsx",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".rs": "rust",
    ".go": "go",
}
_VUE_SCRIPT_RE = re.compile(r"<script(?P<attrs>[^>]*)>(?P<body>[\s\S]*?)</script>", re.IGNORECASE)


def _extract_vue_script(text: str) -> tuple[str, str, int] | None:
    match = _VUE_SCRIPT_RE.search(text)
    if not match:
        return None
    attrs = (match.group("attrs") or "").lower()
    lang = "typescript" if "ts" in attrs else "javascript"
    line_offset = text[: match.start("body")].count("\n")
    return match.group("body"), lang, line_offset


def _extract_symbols_tree_sitter(text: str, ext: str) -> list[dict[str, Any]] | None:
    """使用 tree-sitter-language-pack 提取结构化符号；不可用或失败时返回 None。"""
    source = text
    line_offset = 0
    if ext == ".vue":
        extracted = _extract_vue_script(text)
        if extracted is None:
            return []
        source, lang, line_offset = extracted
    else:
        lang = _TS_LANG_BY_EXT.get(ext, "")
    if not lang or not source.strip():
        return None
    try:
        from tree_sitter_language_pack import ProcessConfig, process as ts_process

        res = ts_process(source, ProcessConfig(language=lang))
    except Exception:
        return None

    items: list[dict[str, Any]] = []

    def _walk(nodes: list[Any], parent_name: str = "", indent: str = "") -> None:
        for item in nodes:
            if len(items) >= MAX_OUTLINE_ITEMS:
                return
            span = getattr(item, "span", None)
            start_line = (getattr(span, "start_line", 0) + 1) + line_offset
            end_line = (getattr(span, "end_line", 0) + 1) + line_offset
            name = str(getattr(item, "name", "") or "").strip()
            sig = " ".join(str(getattr(item, "signature", "") or name).split())
            if len(sig) > 160:
                sig = sig[:160] + "…"
            kind = str(getattr(item, "kind", "") or "symbol")
            qualname = f"{parent_name}.{name}" if parent_name and name else name
            if name:
                items.append({
                    "name": name,
                    "qualname": qualname,
                    "kind": kind,
                    "start_line": start_line,
                    "end_line": max(start_line, end_line),
                    "signature": sig or name,
                    "indent": indent,
                })
            children = getattr(item, "children", None) or []
            if children:
                _walk(children, qualname or parent_name, indent + "  ")

    _walk(list(getattr(res, "structure", None) or []))
    return items


def _tree_sitter_outline(text: str, ext: str) -> list[str] | None:
    symbols = _extract_symbols_tree_sitter(text, ext)
    if symbols is None:
        return None
    return [
        f"{sym['indent']}L{sym['start_line']}-L{sym['end_line']} {sym['signature']}"
        for sym in symbols[:MAX_OUTLINE_ITEMS]
    ]


def _collect_file_symbols(text: str, ext: str) -> list[dict[str, Any]]:
    """提取源码文件中的符号列表（Python AST / tree-sitter / 正则回退）。"""
    if ext == ".py":
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return []
        out: list[dict[str, Any]] = []

        def _visit_py(body: list[ast.stmt], parent: str = "") -> None:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    end = getattr(node, "end_lineno", node.lineno)
                    out.append({
                        "name": node.name,
                        "qualname": f"{parent}.{node.name}" if parent else node.name,
                        "kind": "class",
                        "start_line": node.lineno,
                        "end_line": end,
                        "signature": f"class {node.name}",
                    })
                    _visit_py(node.body, node.name)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    end = getattr(node, "end_lineno", node.lineno)
                    out.append({
                        "name": node.name,
                        "qualname": f"{parent}.{node.name}" if parent else node.name,
                        "kind": "method" if parent else "function",
                        "start_line": node.lineno,
                        "end_line": end,
                        "signature": _format_py_signature(node),
                    })

        _visit_py(tree.body)
        return out

    ts_symbols = _extract_symbols_tree_sitter(text, ext)
    if ts_symbols:
        return ts_symbols

    kind = "js"
    if ext == ".rs":
        kind = "rs"
    elif ext == ".go":
        kind = "go"
    pat = _CODE_PATTERNS.get(kind)
    if pat is None:
        return []
    fallback: list[dict[str, Any]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        m = pat.match(line)
        if not m:
            continue
        sym_name = next((g for g in m.groups() if g), "")
        if not sym_name:
            continue
        fallback.append({
            "name": sym_name,
            "qualname": sym_name,
            "kind": "symbol",
            "start_line": lineno,
            "end_line": lineno + 60,
            "signature": line.strip()[:120],
        })
    return fallback


def _locate_symbol_span_in_file(target: Path, symbol_name: str) -> tuple[int, int] | None:
    """在大文件中定位符号定义起止行号（绕开 MAX_READ_BYTES 200KB 头部限制）。"""
    wanted = symbol_name.strip()
    if not wanted:
        return None
    try:
        chunks: list[str] = []
        total_bytes = 0
        with target.open("rb") as handle:
            while total_bytes < files_mod.MAX_LINE_SCAN_BYTES:
                buf = handle.read(65536)
                if not buf:
                    break
                if total_bytes == 0 and b"\x00" in buf[:8192]:
                    return None
                total_bytes += len(buf)
                chunks.append(buf.decode("utf-8", errors="replace"))
        text = "".join(chunks)
    except OSError:
        return None

    symbols = _collect_file_symbols(text, target.suffix.lower())
    for sym in symbols:
        if sym["qualname"] == wanted or sym["name"] == wanted:
            return int(sym["start_line"]), int(sym["end_line"])
    return None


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
            raw = handle.read(MAX_TRACE_FILE_BYTES)
    except OSError as exc:
        return f"读取文件失败：{type(exc).__name__}: {exc}"
    if b"\x00" in raw[:8192]:
        return f"{path} 为二进制文件，无法提取代码大纲。"

    text = raw.decode("utf-8", errors="replace")
    ext = target.suffix.lower()
    items = _python_ast_outline(text) if ext == ".py" else _tree_sitter_outline(text, ext)
    if not items:
        items = _regex_outline(text, ext)

    rel = target.relative_to(files_mod.workspace_root())
    if not items:
        return f"{rel}（共 {len(text.splitlines())} 行）未识别出顶层符号或标题。"

    body = "\n".join(items)
    if len(body) > MAX_OUTLINE_CHARS:
        body = body[:MAX_OUTLINE_CHARS] + "\n…[大纲已截断]"
    note = ""
    if size > MAX_TRACE_FILE_BYTES:
        note = f"\n[提示：文件超过 {MAX_TRACE_FILE_BYTES} 字节，仅解析前部分]"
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
        stats.scanned_files += 1
        rel = candidate.relative_to(ws)
        if size > files_mod.MAX_READ_BYTES:
            stats.truncated_files += 1
            stats.truncated_paths.append(str(rel))

        text = raw.decode("utf-8", errors="replace")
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


def _is_manifest_filename(name: str) -> bool:
    if name in _MANIFEST_FILENAMES:
        return True
    return name.startswith("requirements") and name.endswith(".txt")


def _is_test_file(rel: Path) -> bool:
    if any(part.lower() in _TEST_DIR_NAMES for part in rel.parts[:-1]):
        return True
    name = rel.name
    lower = name.lower()
    if lower.endswith(".py") and (lower.startswith("test_") or lower.endswith("_test.py") or lower == "conftest.py"):
        return True
    if any(lower.endswith(suf) for suf in (".test.js", ".test.ts", ".test.jsx", ".test.tsx", ".spec.js", ".spec.ts", ".spec.jsx", ".spec.tsx")):
        return True
    if lower.endswith("_test.go"):
        return True
    return False


def _safe_read_prefix(path: Path, max_bytes: int) -> str | None:
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes)
    except OSError:
        return None
    if b"\x00" in raw[:8192]:
        return None
    return raw.decode("utf-8", errors="replace")


def _extract_readme_summary(proj_dir: Path, ws: Path) -> dict[str, Any] | None:
    for name in _README_NAMES:
        candidate = proj_dir / name
        if not candidate.is_file() or candidate.is_symlink():
            continue
        if files_mod._is_sensitive_file(candidate) or files_mod._check_workspace_rule(candidate):
            continue
        text = _safe_read_prefix(candidate, MAX_README_READ_BYTES)
        if text is None:
            continue
        redacted = redact_sensitive_text(text)
        hints: list[str] = []
        summary_lines: list[str] = []
        for raw_line in redacted.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if len(summary_lines) < 5:
                summary_lines.append(line[:180] + ("…" if len(line) > 180 else ""))
            for match in _ENTRY_HINT_RE.findall(line):
                cleaned = match.strip()
                if cleaned and cleaned not in hints and len(hints) < 10:
                    hints.append(cleaned)
        return {
            "path": str(candidate.relative_to(ws)),
            "hints": hints,
            "summary_lines": summary_lines,
        }
    return None


def _rel_cwd(path: Path, ws: Path) -> str:
    rel = str(path.relative_to(ws))
    return "." if not rel or rel == "." else rel


def analyze_project_entries(root: Path, *, workspace: Path | None = None) -> dict[str, Any]:
    """只读分析工作区或子目录的项目清单、源码布局、测试目录、启动说明、支持检查及未知条件。

    严格只读：仅解析静态配置文件与文本，不执行任何项目脚本（如 setup.py 或 npm scripts）。
    """
    ws = workspace or files_mod.workspace_root()
    stats = files_mod._ScanStats()
    visible_files: list[Path] = []
    manifest_dirs: dict[Path, list[str]] = defaultdict(list)
    scan_truncated = False

    for candidate in files_mod._iter_visible_files(root, stats):
        visible_files.append(candidate)
        if _is_manifest_filename(candidate.name):
            manifest_dirs[candidate.parent].append(candidate.name)
        if len(visible_files) >= MAX_PROJECT_SCAN_FILES:
            scan_truncated = True
            break

    # 按目录深度与路径排序；若未发现任何标准清单，则把 root 作为单一待分析目录。
    sorted_project_dirs = sorted(
        manifest_dirs.keys(),
        key=lambda p: (len(p.relative_to(root).parts), str(p.relative_to(root))),
    )
    subprojects_truncated = False
    if len(sorted_project_dirs) > MAX_SUBPROJECTS:
        sorted_project_dirs = sorted_project_dirs[:MAX_SUBPROJECTS]
        subprojects_truncated = True
    if not sorted_project_dirs:
        sorted_project_dirs = [root]

    # 每个文件归属到最深层（最具体）的父级项目目录，避免父子项目重复统计。
    proj_set = set(sorted_project_dirs)
    files_by_project: dict[Path, list[Path]] = {d: [] for d in sorted_project_dirs}
    unassigned_files: list[Path] = []
    for fpath in visible_files:
        owner: Path | None = None
        curr = fpath.parent
        while curr.is_relative_to(root):
            if curr in proj_set:
                owner = curr
                break
            if curr == root:
                break
            curr = curr.parent
        if owner is not None:
            files_by_project[owner].append(fpath)
        else:
            unassigned_files.append(fpath)

    # 检测跨目录同名源码模块，帮助后续定位避免把同名干扰文件当成真实实现。
    source_name_locations: dict[str, list[str]] = defaultdict(list)
    for fpath in visible_files:
        if fpath.suffix.lower() in _SOURCE_EXTS and fpath.name != "__init__.py":
            rel_ws = fpath.relative_to(ws)
            if not _is_test_file(rel_ws):
                source_name_locations[fpath.name].append(str(rel_ws))
    duplicate_modules = {
        name: sorted(paths)
        for name, paths in sorted(source_name_locations.items())
        if len(paths) > 1
    }

    subprojects: list[dict[str, Any]] = []
    for proj_dir in sorted_project_dirs:
        check_current_cancelled()
        cwd = _rel_cwd(proj_dir, ws)
        manifests = sorted(manifest_dirs.get(proj_dir, []))
        proj_files = files_by_project.get(proj_dir, [])

        ecosystems: list[str] = []
        project_name = ""
        dependencies: list[str] = []
        entry_points: list[str] = []
        supported_checks: list[dict[str, Any]] = []
        unknowns: list[str] = []

        if not manifests:
            unknowns.append("未发现标准项目清单（pyproject.toml / package.json / Cargo.toml / go.mod 等）")

        # 1. 解析 Python 清单（纯只读，绝不执行 setup.py）
        has_python_manifest = any(
            m in {"pyproject.toml", "setup.py", "setup.cfg", "pytest.ini"} or m.startswith("requirements")
            for m in manifests
        )
        pytest_configured = "pytest.ini" in manifests
        ruff_configured = False
        mypy_configured = False
        if "pyproject.toml" in manifests:
            raw_toml = _safe_read_prefix(proj_dir / "pyproject.toml", 65_536)
            if raw_toml is None:
                unknowns.append("无法读取 pyproject.toml")
            else:
                try:
                    data = tomllib.loads(raw_toml)
                except tomllib.TOMLDecodeError as exc:
                    unknowns.append(f"pyproject.toml 解析失败：{exc}")
                    data = {}
                project_meta = data.get("project") if isinstance(data, dict) else None
                if isinstance(project_meta, dict):
                    if isinstance(project_meta.get("name"), str):
                        project_name = project_meta["name"]
                    for dep in project_meta.get("dependencies") or []:
                        if isinstance(dep, str):
                            dependencies.append(dep)
                    opt_deps = project_meta.get("optional-dependencies")
                    if isinstance(opt_deps, dict):
                        for grp_deps in opt_deps.values():
                            if isinstance(grp_deps, list):
                                for dep in grp_deps:
                                    if isinstance(dep, str):
                                        dependencies.append(dep)
                    scripts = project_meta.get("scripts")
                    if isinstance(scripts, dict):
                        for s_name, target in scripts.items():
                            if isinstance(s_name, str) and isinstance(target, str):
                                entry_points.append(f"[project.scripts] {s_name} = {target}")
                tool_cfg = data.get("tool") if isinstance(data, dict) else None
                if isinstance(tool_cfg, dict):
                    if "pytest" in tool_cfg:
                        pytest_configured = True
                    if "ruff" in tool_cfg:
                        ruff_configured = True
                    if "mypy" in tool_cfg:
                        mypy_configured = True
        if "setup.py" in manifests and "pyproject.toml" not in manifests:
            unknowns.append("仅包含 setup.py（只读分析不执行项目脚本，依赖与入口需核对源码）")

        # 2. 解析 Node package.json（纯只读）
        if "package.json" in manifests:
            ecosystems.append("node")
            raw_pkg = _safe_read_prefix(proj_dir / "package.json", 65_536)
            if raw_pkg is None:
                unknowns.append("无法读取 package.json")
            else:
                try:
                    pkg = json.loads(raw_pkg)
                except json.JSONDecodeError as exc:
                    unknowns.append(f"package.json 解析失败：{exc}")
                    pkg = {}
                if isinstance(pkg, dict):
                    if not project_name and isinstance(pkg.get("name"), str):
                        project_name = pkg["name"]
                    for field_name in ("main", "module"):
                        val = pkg.get(field_name)
                        if isinstance(val, str) and val.strip():
                            entry_points.append(f"package.json:{field_name} -> {val.strip()}")
                    scripts = pkg.get("scripts")
                    if isinstance(scripts, dict):
                        non_whitelisted: list[str] = []
                        for s_name, s_cmd in scripts.items():
                            if not isinstance(s_name, str) or not isinstance(s_cmd, str):
                                continue
                            if s_name in commands_mod._ALLOWED_NPM_SCRIPTS:
                                supported_checks.append({
                                    "cwd": cwd,
                                    "argv": ["npm", "run", s_name],
                                    "reason": f"package.json scripts.{s_name}",
                                })
                            else:
                                non_whitelisted.append(s_name)
                        if non_whitelisted:
                            unknowns.append(
                                "package.json 中存在未纳入 run_command 白名单的脚本："
                                + ", ".join(non_whitelisted[:8])
                            )

        # 3. 解析 Rust Cargo.toml（纯只读）
        if "Cargo.toml" in manifests:
            ecosystems.append("rust")
            raw_cargo = _safe_read_prefix(proj_dir / "Cargo.toml", 65_536)
            if raw_cargo is not None:
                try:
                    cargo = tomllib.loads(raw_cargo)
                except tomllib.TOMLDecodeError as exc:
                    unknowns.append(f"Cargo.toml 解析失败：{exc}")
                    cargo = {}
                pkg_meta = cargo.get("package") if isinstance(cargo, dict) else None
                if isinstance(pkg_meta, dict) and not project_name and isinstance(pkg_meta.get("name"), str):
                    project_name = pkg_meta["name"]
            supported_checks.append({"cwd": cwd, "argv": ["cargo", "test"], "reason": "Cargo.toml"})
            supported_checks.append({"cwd": cwd, "argv": ["cargo", "check"], "reason": "Cargo.toml"})

        # 4. 解析 Go go.mod（纯只读）
        if "go.mod" in manifests:
            ecosystems.append("go")
            raw_go = _safe_read_prefix(proj_dir / "go.mod", 4_096) or ""
            m_go = re.search(r"^\s*module\s+(\S+)", raw_go, re.MULTILINE)
            if m_go and not project_name:
                project_name = m_go.group(1)

        # 5. 扫描该子项目源码布局、入口候选与测试目录/文件
        source_dirs: set[str] = set()
        top_source_files: list[str] = []
        test_dirs: set[str] = set()
        test_files: list[str] = []
        py_files: list[Path] = []

        for fpath in proj_files:
            rel_proj = fpath.relative_to(proj_dir)
            rel_ws = str(fpath.relative_to(ws))
            if _is_test_file(rel_proj):
                test_files.append(rel_ws)
                if len(rel_proj.parts) > 1 and rel_proj.parts[0].lower() in _TEST_DIR_NAMES:
                    test_dirs.add(str((proj_dir / rel_proj.parts[0]).relative_to(ws)))
                continue
            ext = fpath.suffix.lower()
            if ext in _SOURCE_EXTS:
                if len(rel_proj.parts) == 1:
                    top_source_files.append(rel_ws)
                else:
                    source_dirs.add(str((proj_dir / rel_proj.parts[0]).relative_to(ws)))
                if ext == ".py":
                    py_files.append(fpath)
                elif fpath.name == "index.html":
                    entry_points.append(f"{rel_ws} (Web 页面入口)")
                elif rel_proj.as_posix() in {"src/main.rs", "src/lib.rs", "main.go"}:
                    entry_points.append(rel_ws)

        if has_python_manifest or py_files:
            if "python" not in ecosystems:
                ecosystems.insert(0, "python")

        # 静态识别 Python 入口文件（只读前 16KB，不执行代码）
        probed = 0
        for py_path in sorted(py_files, key=lambda p: (len(p.relative_to(proj_dir).parts), str(p))):
            if probed >= 15:
                break
            rel_proj = py_path.relative_to(proj_dir)
            is_named_entry = py_path.name in _PY_ENTRY_FILENAMES
            if not is_named_entry and len(rel_proj.parts) > 2:
                continue
            probed += 1
            snippet = _safe_read_prefix(py_path, MAX_ENTRY_PROBE_BYTES) or ""
            markers = _PY_ENTRY_MARKER_RE.findall(snippet)
            if is_named_entry or markers:
                rel_ws = str(py_path.relative_to(ws))
                hint = ", ".join(dict.fromkeys(m.strip().rstrip("(") for m in markers))
                label = f"{rel_ws} ({hint})" if hint else rel_ws
                if label not in entry_points:
                    entry_points.append(label)

        # 推导 Python 支持的受控检查
        has_venv = (proj_dir / ".venv" / "pyvenv.cfg").is_file()
        if "python" in ecosystems:
            has_py_tests = any(tf.endswith(".py") for tf in test_files)
            dep_blob = " ".join(dependencies).lower()
            if pytest_configured or "pytest" in dep_blob or has_py_tests:
                reason = "检测到 pytest 配置或 Python 测试文件"
                if has_venv:
                    reason += "（已检测到本地 .venv）"
                supported_checks.append({
                    "cwd": cwd,
                    "argv": ["python", "-m", "pytest"],
                    "reason": reason,
                })
            if ruff_configured:
                supported_checks.append({"cwd": cwd, "argv": ["ruff", "check", "."], "reason": "pyproject.toml [tool.ruff]"})
            if mypy_configured:
                supported_checks.append({"cwd": cwd, "argv": ["mypy", "."], "reason": "pyproject.toml [tool.mypy]"})
            if not has_venv and not (ws / ".venv" / "pyvenv.cfg").is_file():
                unknowns.append("未检测到本地 .venv，运行 Python 检查将依赖系统 PATH 中的解释器")

        # 读取项目声明的 .axu/checks.json
        declared = commands_mod._load_project_declared_checks(proj_dir)
        for argv in declared:
            supported_checks.append({
                "cwd": cwd,
                "argv": argv,
                "reason": ".axu/checks.json 声明检查",
            })

        if not test_files and not test_dirs:
            unknowns.append("未识别到测试目录或测试文件")

        readme = _extract_readme_summary(proj_dir, ws)
        if readme is None:
            unknowns.append("未找到 README 启动说明")

        # 与当前子项目相关的同名干扰模块
        proj_rel_prefix = "" if cwd == "." else f"{cwd}/"
        related_duplicates = {
            name: paths
            for name, paths in duplicate_modules.items()
            if any(p.startswith(proj_rel_prefix) if proj_rel_prefix else True for p in paths)
        }

        subprojects.append({
            "cwd": cwd,
            "name": project_name or Path(cwd).name if cwd != "." else (project_name or ws.name),
            "ecosystems": ecosystems,
            "manifests": manifests,
            "has_venv": has_venv,
            "source_dirs": sorted(source_dirs)[:20],
            "top_source_files": sorted(top_source_files)[:20],
            "entry_points": entry_points[:15],
            "test_dirs": sorted(test_dirs)[:10],
            "test_files": sorted(test_files)[:20],
            "readme": readme,
            "supported_checks": supported_checks,
            "duplicate_modules": related_duplicates,
            "unknowns": unknowns,
        })

    global_unknowns: list[str] = []
    if scan_truncated:
        global_unknowns.append(f"文件扫描达到上限（{MAX_PROJECT_SCAN_FILES} 个文件），部分深层目录可能未完全覆盖")
    if subprojects_truncated:
        global_unknowns.append(f"子项目数量超过上限（{MAX_SUBPROJECTS}），仅展示前 {MAX_SUBPROJECTS} 个")

    return {
        "scan_root": _rel_cwd(root, ws),
        "subproject_count": len(subprojects),
        "subprojects": subprojects,
        "duplicate_modules": duplicate_modules,
        "unassigned_top_files": [str(p.relative_to(ws)) for p in sorted(unassigned_files)[:15]],
        "unknowns": global_unknowns,
        "filter_note": files_mod._scan_filter_note(stats).strip(),
    }


def _format_project_entries(report: dict[str, Any]) -> str:
    lines: list[str] = [
        f"# 项目入口分析（扫描起点：`{report['scan_root']}`，识别子项目：{report['subproject_count']} 个）",
        "说明：本分析为纯只读静态扫描，未执行任何项目脚本。",
    ]

    for idx, sp in enumerate(report["subprojects"], start=1):
        eco = ", ".join(sp["ecosystems"]) if sp["ecosystems"] else "未识别"
        lines.append(f"\n## 子项目 {idx}：`{sp['name']}`（工作目录 cwd：`{sp['cwd']}`）")
        lines.append(f"- **技术栈**：{eco}")
        lines.append(
            "- **项目清单**：" + (", ".join(f"`{m}`" for m in sp["manifests"]) if sp["manifests"] else "无")
        )
        modules: list[str] = []
        if sp["source_dirs"]:
            modules.append("目录 " + ", ".join(f"`{d}/`" for d in sp["source_dirs"]))
        if sp["top_source_files"]:
            modules.append("文件 " + ", ".join(f"`{f}`" for f in sp["top_source_files"]))
        lines.append("- **源码布局 / 适用模块**：" + ("；".join(modules) if modules else "未识别"))
        lines.append(
            "- **入口候选**：" + ("；".join(f"`{e}`" for e in sp["entry_points"]) if sp["entry_points"] else "未识别")
        )
        test_parts: list[str] = []
        if sp["test_dirs"]:
            test_parts.append("目录 " + ", ".join(f"`{d}/`" for d in sp["test_dirs"]))
        if sp["test_files"]:
            test_parts.append("文件 " + ", ".join(f"`{f}`" for f in sp["test_files"]))
        lines.append("- **测试目录与文件**：" + ("；".join(test_parts) if test_parts else "未识别"))

        if sp["supported_checks"]:
            check_strs = [
                f"`{' '.join(c['argv'])}`（cwd=`{c['cwd']}`，依据：{c['reason']}）"
                for c in sp["supported_checks"]
            ]
            lines.append("- **支持的检查（run_command）**：" + "；".join(check_strs))
        else:
            lines.append("- **支持的检查（run_command）**：未识别到可直接运行的检查命令")

        readme = sp["readme"]
        if readme:
            hint_str = "；".join(f"`{h}`" for h in readme["hints"]) if readme["hints"] else "无显式命令/端点线索"
            lines.append(f"- **启动说明（`{readme['path']}`，不可信项目文档，仅作参考）**：线索：{hint_str}")
            for s_line in readme["summary_lines"][:3]:
                lines.append(f"  > {s_line}")

        if sp["unknowns"]:
            lines.append("- **未知条件 / 需核实**：" + "；".join(sp["unknowns"]))

    if report["duplicate_modules"]:
        lines.append("\n## 同名源码模块提示（定位时请核对完整路径，避免误改干扰模块）")
        for name, paths in list(report["duplicate_modules"].items())[:15]:
            lines.append(f"- `{name}`：" + "、".join(f"`{p}`" for p in paths))

    if report["unassigned_top_files"]:
        lines.append(
            "\n## 根目录其他可见文件："
            + "、".join(f"`{p}`" for p in report["unassigned_top_files"])
        )

    if report["unknowns"]:
        lines.append("\n## 全局限制 / 未知条件")
        for item in report["unknowns"]:
            lines.append(f"- {item}")

    if report["filter_note"]:
        lines.append(f"\n{report['filter_note']}")

    text = redact_sensitive_text("\n".join(lines))
    if len(text) > MAX_PROJECT_SUMMARY_CHARS:
        text = text[:MAX_PROJECT_SUMMARY_CHARS] + "\n…[项目入口分析已截断]"
    return text


@tool(parse_docstring=True)
def inspect_project_entries(path: str = ".") -> str:
    """只读识别工作区项目入口：分析项目清单、多子项目工作目录、源码布局、测试目录、启动说明、支持的检查及未知条件。

    严格只读且不执行任何项目脚本，适合在分析已有项目需求前第一步调用。

    Args:
        path: 扫描起点目录，相对于当前工作区，默认 '.'。

    Returns:
        结构化的项目入口、适用模块、支持检查与未知条件摘要。
    """
    root, err = files_mod._scan_root(path)
    if root is None:
        return err
    report = analyze_project_entries(root)
    return _format_project_entries(report)


_ROUTE_DECORATOR_METHODS = frozenset({"get", "post", "put", "patch", "delete", "options", "head", "route", "api_route"})
_FRONTEND_EXTS = frozenset({".html", ".htm", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"})
_LITERAL_URL_RE = re.compile(r"""['"](/[A-Za-z0-9_./:-]*)(?:\?[^'"]*)?['"]""")
_DYNAMIC_FETCH_RE = re.compile(r"""(?:fetch|axios(?:\.\w+)?)\s*\(\s*(?:`([^`]*\$\{[^`]+)`|([A-Za-z_$][\w$.]*))""")
_SQL_MARKER_RE = re.compile(r"\b(?:SELECT|INSERT|UPDATE|DELETE|CREATE\s+TABLE)\b", re.IGNORECASE)
_DB_CALL_ATTRS = frozenset({"execute", "executemany", "fetchall", "fetchone", "commit", "query", "scalar"})


def _read_trace_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_TRACE_FILE_BYTES:
            return _safe_read_prefix(path, MAX_TRACE_FILE_BYTES)
        with path.open("rb") as handle:
            raw = handle.read(MAX_TRACE_FILE_BYTES)
    except OSError:
        return None
    if b"\x00" in raw[:8192]:
        return None
    return raw.decode("utf-8", errors="replace")


def _extract_route_path(decorator: ast.expr) -> tuple[str, str] | None:
    """识别 @app.get('/runs')、@router.route('/x') 等静态路由装饰器。"""
    if not isinstance(decorator, ast.Call):
        return None
    func = decorator.func
    if not isinstance(func, ast.Attribute) or func.attr.lower() not in _ROUTE_DECORATOR_METHODS:
        return None
    method = func.attr.upper()
    if decorator.args and isinstance(decorator.args[0], ast.Constant) and isinstance(decorator.args[0].value, str):
        return method, decorator.args[0].value
    for kw in decorator.keywords:
        if kw.arg in {"path", "rule"} and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            return method, kw.value.value
    return None


def _parse_python_module(path: Path) -> dict[str, Any] | None:
    text = _read_trace_text(path)
    if text is None:
        return None
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None

    defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    classes: dict[str, ast.ClassDef] = {}
    globals_assign: dict[str, int] = {}
    routes: list[dict[str, Any]] = []
    imports_from: list[dict[str, Any]] = []
    imports_mod: list[dict[str, Any]] = []

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs[node.name] = node
            for dec in node.decorator_list:
                route_info = _extract_route_path(dec)
                if route_info is not None:
                    method, route_path = route_info
                    routes.append({
                        "method": method,
                        "path": route_path,
                        "symbol": node.name,
                        "line": node.lineno,
                    })
        elif isinstance(node, ast.ClassDef):
            classes[node.name] = node
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    globals_assign[target.id] = node.lineno
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            globals_assign[node.target.id] = node.lineno
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imports_from.append({
                    "module": node.module or "",
                    "level": node.level or 0,
                    "name": alias.name,
                    "asname": alias.asname or alias.name,
                    "line": node.lineno,
                })
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports_mod.append({
                    "module": alias.name,
                    "asname": alias.asname or alias.name.split(".", 1)[0],
                    "line": node.lineno,
                })

    return {
        "path": path,
        "text": text,
        "lines": text.splitlines(),
        "tree": tree,
        "defs": defs,
        "classes": classes,
        "globals": globals_assign,
        "routes": routes,
        "imports_from": imports_from,
        "imports_mod": imports_mod,
    }


def _resolve_py_import_file(
    caller_path: Path,
    module_name: str,
    level: int,
    *,
    search_roots: list[Path],
    ws: Path,
) -> Path | None:
    """按调用方目录与所属子项目根目录解析本地 Python 模块，绝不跨无关子项目误配。"""
    if level > 0:
        base = caller_path.parent
        for _ in range(level - 1):
            base = base.parent
        candidate_roots = [base]
    else:
        candidate_roots = [caller_path.parent, *search_roots]

    parts = [p for p in module_name.split(".") if p] if module_name else []
    seen: set[Path] = set()
    for base in candidate_roots:
        if base in seen or not base.is_relative_to(ws):
            continue
        seen.add(base)
        target_base = base.joinpath(*parts) if parts else base
        for candidate in (target_base.with_suffix(".py"), target_base / "__init__.py"):
            if candidate.is_file() and candidate.is_relative_to(ws):
                return candidate.resolve()
    return None


def _build_module_import_map(
    mod: dict[str, Any],
    *,
    search_roots: list[Path],
    ws: Path,
) -> tuple[dict[str, tuple[Path, str, int]], dict[str, tuple[Path, int]]]:
    """返回 (符号导入映射 local_name -> (target_file, orig_name, import_line), 模块导入映射 alias -> (target_file, import_line))。"""
    symbol_map: dict[str, tuple[Path, str, int]] = {}
    module_map: dict[str, tuple[Path, int]] = {}
    caller = mod["path"]

    for imp in mod["imports_from"]:
        target = _resolve_py_import_file(
            caller, imp["module"], imp["level"], search_roots=search_roots, ws=ws
        )
        if target is not None:
            if imp["name"] != "*":
                symbol_map[imp["asname"]] = (target, imp["name"], imp["line"])
        elif imp["module"]:
            # 可能是 `from pkg import submod`
            sub_target = _resolve_py_import_file(
                caller,
                f"{imp['module']}.{imp['name']}" if imp["name"] != "*" else imp["module"],
                imp["level"],
                search_roots=search_roots,
                ws=ws,
            )
            if sub_target is not None:
                module_map[imp["asname"]] = (sub_target, imp["line"])

    for imp in mod["imports_mod"]:
        target = _resolve_py_import_file(
            caller, imp["module"], 0, search_roots=search_roots, ws=ws
        )
        if target is not None:
            module_map[imp["asname"]] = (target, imp["line"])

    return symbol_map, module_map


def _normalize_endpoint(raw: str) -> str:
    cleaned = raw.strip().split("?", 1)[0].split("#", 1)[0]
    if len(cleaned) > 1 and cleaned.endswith("/"):
        cleaned = cleaned[:-1]
    return cleaned


def trace_feature_call_path(
    query: str,
    root: Path,
    *,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """从页面文案、端点路径或符号名反查调用方、接口、业务逻辑、数据层与测试，区分已证实调用与待验证动态引用。"""
    ws = workspace or files_mod.workspace_root()
    cleaned_query = query.strip()
    stats = files_mod._ScanStats()
    visible_files: list[Path] = []
    manifest_dirs: list[Path] = []

    for candidate in files_mod._iter_visible_files(root, stats):
        visible_files.append(candidate)
        if _is_manifest_filename(candidate.name) and candidate.parent not in manifest_dirs:
            manifest_dirs.append(candidate.parent)
        if len(visible_files) >= MAX_PROJECT_SCAN_FILES:
            break

    manifest_dirs.sort(key=lambda p: len(p.parts), reverse=True)

    def _subproject_root_for(fpath: Path) -> Path:
        for mdir in manifest_dirs:
            if fpath.is_relative_to(mdir):
                return mdir
        return root

    py_modules: dict[Path, dict[str, Any]] = {}
    frontend_files: list[Path] = []
    test_py_files: list[Path] = []

    for fpath in visible_files:
        check_current_cancelled()
        rel_ws = fpath.relative_to(ws)
        ext = fpath.suffix.lower()
        if ext == ".py":
            parsed = _parse_python_module(fpath)
            if parsed is not None:
                py_modules[fpath.resolve()] = parsed
                if _is_test_file(rel_ws):
                    test_py_files.append(fpath.resolve())
        elif ext in _FRONTEND_EXTS and not _is_test_file(rel_ws):
            frontend_files.append(fpath.resolve())

    # 收集全量非测试 Python 符号位置，用于事后区分“同名未证实候选”
    all_py_defs: dict[str, list[tuple[Path, int]]] = defaultdict(list)
    for mod_path, mod in py_modules.items():
        if _is_test_file(mod_path.relative_to(ws)):
            continue
        for sym_name, fn_node in mod["defs"].items():
            all_py_defs[sym_name].append((mod_path, fn_node.lineno))

    frontend_nodes: list[dict[str, Any]] = []
    endpoint_nodes: list[dict[str, Any]] = []
    logic_nodes: list[dict[str, Any]] = []
    data_nodes: list[dict[str, Any]] = []
    test_nodes: list[dict[str, Any]] = []
    unverified_refs: list[dict[str, Any]] = []

    discovered_endpoints: set[str] = set()
    discovered_html_files: set[str] = set()
    confirmed_functions: list[tuple[Path, str]] = []
    confirmed_fn_set: set[tuple[Path, str]] = set()
    confirmed_modules: set[Path] = set()
    referenced_symbol_names: set[str] = set()

    def _add_unique(bucket: list[dict[str, Any]], item: dict[str, Any]) -> None:
        key = (item.get("file"), item.get("line"), item.get("symbol"), item.get("layer"), item.get("evidence"))
        for existing in bucket:
            if (existing.get("file"), existing.get("line"), existing.get("symbol"), existing.get("layer"), existing.get("evidence")) == key:
                return
        bucket.append(item)

    is_endpoint_query = cleaned_query.startswith("/")
    if is_endpoint_query:
        discovered_endpoints.add(_normalize_endpoint(cleaned_query))

    query_cf = cleaned_query.casefold()

    # 1. 前端/页面文件检索：匹配页面文案或直接调用端点
    _FE_IMPORT_RE = re.compile(r"""import\s+[^;]+?\s+from\s+['"](\.[^'"]+)['"]""")

    def _scan_fe_endpoints(target_path: Path, *, via_wrapper: str = "") -> None:
        target_text = _read_trace_text(target_path)
        if target_text is None:
            return
        rel_target = str(target_path.relative_to(ws))
        for idx, line in enumerate(target_text.splitlines(), start=1):
            if "fetch(" in line or "axios" in line or "XMLHttpRequest" in line or "url" in line.casefold():
                for url_match in _LITERAL_URL_RE.findall(line):
                    ep = _normalize_endpoint(url_match)
                    if ep and ep != "/":
                        discovered_endpoints.add(ep)
                        prefix = f"经 `{via_wrapper}` 封装请求端点" if via_wrapper else "前端请求端点"
                        _add_unique(frontend_nodes, {
                            "file": rel_target,
                            "line": idx,
                            "symbol": ep,
                            "layer": "frontend",
                            "status": "confirmed",
                            "evidence": f"{prefix} `{ep}`：{line.strip()[:120]}",
                        })
                for tpl, var_name in _DYNAMIC_FETCH_RE.findall(line):
                    expr = f"`{tpl}`" if tpl else var_name
                    _add_unique(unverified_refs, {
                        "file": rel_target,
                        "line": idx,
                        "symbol": expr,
                        "layer": "frontend",
                        "status": "unverified",
                        "evidence": f"前端存在动态 URL 请求（{expr}），静态分析无法确认完整目标端点，待验证",
                    })

    for fe_path in frontend_files:
        text = _read_trace_text(fe_path)
        if text is None:
            continue
        rel_fe = str(fe_path.relative_to(ws))
        lines = text.splitlines()
        matched_lines: list[tuple[int, str]] = []
        for idx, line in enumerate(lines, start=1):
            if query_cf in line.casefold():
                matched_lines.append((idx, line.strip()))

        if not matched_lines:
            continue

        discovered_html_files.add(fe_path.name)
        for lineno, preview in matched_lines[:5]:
            _add_unique(frontend_nodes, {
                "file": rel_fe,
                "line": lineno,
                "symbol": fe_path.name,
                "layer": "frontend",
                "status": "confirmed",
                "evidence": f"匹配检索词 `{cleaned_query}`：{preview[:120]}",
            })

        _scan_fe_endpoints(fe_path)
        for imp_rel in _FE_IMPORT_RE.findall(text):
            base_candidate = (fe_path.parent / imp_rel).resolve()
            for suffix in ("", ".ts", ".tsx", ".js", ".jsx", ".mjs"):
                cand = Path(str(base_candidate) + suffix)
                if cand.is_file() and cand in frontend_files:
                    _scan_fe_endpoints(cand, via_wrapper=fe_path.name)
                    break

    # 2. 路由与后端入口匹配（从已发现端点、页面文件名或直接符号/文本查询）
    for mod_path, mod in py_modules.items():
        if _is_test_file(mod_path.relative_to(ws)):
            continue
        rel_mod = str(mod_path.relative_to(ws))

        # 2a. 按已发现端点匹配路由
        for route in mod["routes"]:
            norm_route = _normalize_endpoint(route["path"])
            matched_reason = ""
            if norm_route in discovered_endpoints:
                matched_reason = f"路由 `{route['method']} {route['path']}` 匹配端点 `{norm_route}`"
            elif not is_endpoint_query and (
                query_cf in route["path"].casefold() or query_cf == route["symbol"].casefold()
            ):
                discovered_endpoints.add(norm_route)
                matched_reason = f"路由 `{route['method']} {route['path']}` 或处理函数 `{route['symbol']}` 匹配检索词 `{cleaned_query}`"
            if matched_reason:
                _add_unique(endpoint_nodes, {
                    "file": rel_mod,
                    "line": route["line"],
                    "symbol": route["symbol"],
                    "layer": "endpoint",
                    "status": "confirmed",
                    "evidence": matched_reason,
                })
                if (mod_path, route["symbol"]) not in confirmed_fn_set:
                    confirmed_fn_set.add((mod_path, route["symbol"]))
                    confirmed_functions.append((mod_path, route["symbol"]))
                    confirmed_modules.add(mod_path)
                    referenced_symbol_names.add(route["symbol"])

        # 2b. 若前端匹配了页面文件（如 index.html），检查同模块是否通过 FileResponse 提供该页面
        if discovered_html_files:
            for route in mod["routes"]:
                fn_node = mod["defs"].get(route["symbol"])
                if fn_node is None:
                    continue
                fn_src = ast.get_source_segment(mod["text"], fn_node) or ""
                for html_name in discovered_html_files:
                    if html_name in fn_src:
                        _add_unique(endpoint_nodes, {
                            "file": rel_mod,
                            "line": route["line"],
                            "symbol": route["symbol"],
                            "layer": "endpoint",
                            "status": "confirmed",
                            "evidence": f"路由 `{route['method']} {route['path']}` 提供页面 `{html_name}`",
                        })
                        confirmed_modules.add(mod_path)

        # 2c. 如果检索词本身是函数名（且非端点），只在明确没有端点线索时或精确匹配定义时登记为起点
        if not is_endpoint_query and cleaned_query in mod["defs"]:
            fn_node = mod["defs"][cleaned_query]
            # 若已有同名函数在多处定义且没有上层调用链证据，全部记为候选待验证而不是直接证实
            if len(all_py_defs.get(cleaned_query, [])) > 1 and not confirmed_functions:
                _add_unique(unverified_refs, {
                    "file": rel_mod,
                    "line": fn_node.lineno,
                    "symbol": cleaned_query,
                    "layer": "business_logic",
                    "status": "unverified",
                    "evidence": f"存在多个同名函数 `{cleaned_query}`，缺少调用方导入链，无法单独判定归属，待验证",
                })
            elif (mod_path, cleaned_query) not in confirmed_fn_set:
                _add_unique(logic_nodes, {
                    "file": rel_mod,
                    "line": fn_node.lineno,
                    "symbol": cleaned_query,
                    "layer": "business_logic",
                    "status": "confirmed",
                    "evidence": f"精确匹配唯一函数定义 `{cleaned_query}`",
                })
                confirmed_fn_set.add((mod_path, cleaned_query))
                confirmed_functions.append((mod_path, cleaned_query))
                confirmed_modules.add(mod_path)
                referenced_symbol_names.add(cleaned_query)

    # 2d. 如果通过端点发现了路由，反向再扫一遍前端文件寻找调用该端点的前端位置
    if discovered_endpoints and not frontend_nodes:
        for fe_path in frontend_files:
            text = _read_trace_text(fe_path)
            if text is None:
                continue
            rel_fe = str(fe_path.relative_to(ws))
            for idx, line in enumerate(text.splitlines(), start=1):
                for url_match in _LITERAL_URL_RE.findall(line):
                    ep = _normalize_endpoint(url_match)
                    if ep in discovered_endpoints:
                        _add_unique(frontend_nodes, {
                            "file": rel_fe,
                            "line": idx,
                            "symbol": ep,
                            "layer": "frontend",
                            "status": "confirmed",
                            "evidence": f"前端调用端点 `{ep}`：{line.strip()[:120]}",
                        })

    # 3. 沿已证实 Python 函数做有界 AST 调用追踪（严格基于导入解析，绝不把同名函数误判为已证实调用）
    queue: list[tuple[Path, str, int]] = [(p, fn, 0) for p, fn in confirmed_functions]
    visited_walk: set[tuple[Path, str]] = set()

    while queue:
        mod_path, fn_name, depth = queue.pop(0)
        if (mod_path, fn_name) in visited_walk or depth > MAX_TRACE_DEPTH:
            continue
        visited_walk.add((mod_path, fn_name))
        mod = py_modules.get(mod_path)
        if mod is None:
            continue
        fn_node = mod["defs"].get(fn_name)
        if fn_node is None:
            continue

        rel_mod = str(mod_path.relative_to(ws))
        sub_root = _subproject_root_for(mod_path)
        sym_imports, mod_imports = _build_module_import_map(mod, search_roots=[sub_root, root], ws=ws)

        # 检查函数内引用的本模块数据常量（如 ROWS）及 SQL/DB 调用
        local_param_names = {a.arg for a in fn_node.args.args} | {a.arg for a in fn_node.args.kwonlyargs}
        for subnode in ast.walk(fn_node):
            if isinstance(subnode, ast.Name) and subnode.id in mod["globals"] and subnode.id not in local_param_names:
                if subnode.id.isupper() or subnode.id.endswith(("_db", "_store", "_rows", "_table")):
                    def_line = mod["globals"][subnode.id]
                    _add_unique(data_nodes, {
                        "file": rel_mod,
                        "line": def_line,
                        "symbol": subnode.id,
                        "layer": "data_layer",
                        "status": "confirmed",
                        "evidence": f"`{fn_name}`（L{subnode.lineno}）读取本模块数据定义 `{subnode.id}`（L{def_line}）",
                    })
            elif isinstance(subnode, ast.Constant) and isinstance(subnode.value, str) and _SQL_MARKER_RE.search(subnode.value):
                snippet = " ".join(subnode.value.split())[:100]
                _add_unique(data_nodes, {
                    "file": rel_mod,
                    "line": getattr(subnode, "lineno", fn_node.lineno),
                    "symbol": fn_name,
                    "layer": "data_layer",
                    "status": "confirmed",
                    "evidence": f"`{fn_name}` 包含 SQL 语句：{snippet}",
                })
            elif isinstance(subnode, ast.Call):
                call_line = getattr(subnode, "lineno", fn_node.lineno)
                callee = subnode.func

                # 动态调用模式：getattr(...)() / globals()[...]() / importlib.import_module(...)
                if isinstance(callee, ast.Call) and isinstance(callee.func, ast.Name) and callee.func.id == "getattr":
                    _add_unique(unverified_refs, {
                        "file": rel_mod,
                        "line": call_line,
                        "symbol": ast.unparse(subnode)[:100],
                        "layer": "business_logic",
                        "status": "unverified",
                        "evidence": f"`{fn_name}` 中通过 `getattr` 动态分派调用，静态分析无法证实目标函数，待验证",
                    })
                    continue
                if isinstance(callee, ast.Subscript):
                    _add_unique(unverified_refs, {
                        "file": rel_mod,
                        "line": call_line,
                        "symbol": ast.unparse(subnode)[:100],
                        "layer": "business_logic",
                        "status": "unverified",
                        "evidence": f"`{fn_name}` 中通过下标表动态分派调用，目标取决于运行时键值，待验证",
                    })
                    continue

                if isinstance(callee, ast.Name):
                    called_name = callee.id
                    if called_name in {"getattr", "eval", "exec", "__import__"}:
                        _add_unique(unverified_refs, {
                            "file": rel_mod,
                            "line": call_line,
                            "symbol": ast.unparse(subnode)[:100],
                            "layer": "business_logic",
                            "status": "unverified",
                            "evidence": f"`{fn_name}` 使用 `{called_name}` 动态解析引用，无法静态证实，待验证",
                        })
                        continue
                    # 情况 A：本模块内定义的函数
                    if called_name in mod["defs"] and called_name != fn_name:
                        target_node = mod["defs"][called_name]
                        referenced_symbol_names.add(called_name)
                        _add_unique(logic_nodes, {
                            "file": rel_mod,
                            "line": target_node.lineno,
                            "symbol": called_name,
                            "layer": "business_logic",
                            "status": "confirmed",
                            "evidence": f"`{rel_mod}:{call_line}` 在 `{fn_name}` 内直接调用同模块函数 `{called_name}`",
                        })
                        if (mod_path, called_name) not in confirmed_fn_set:
                            confirmed_fn_set.add((mod_path, called_name))
                            confirmed_functions.append((mod_path, called_name))
                            queue.append((mod_path, called_name, depth + 1))
                    # 情况 B：显式 `from X import Y` 解析到的本地模块函数
                    elif called_name in sym_imports:
                        target_file, orig_name, imp_line = sym_imports[called_name]
                        target_mod = py_modules.get(target_file)
                        if target_mod is not None and orig_name in target_mod["defs"]:
                            target_node = target_mod["defs"][orig_name]
                            rel_target = str(target_file.relative_to(ws))
                            referenced_symbol_names.add(orig_name)
                            confirmed_modules.add(target_file)
                            _add_unique(logic_nodes, {
                                "file": rel_target,
                                "line": target_node.lineno,
                                "symbol": orig_name,
                                "layer": "business_logic",
                                "status": "confirmed",
                                "evidence": f"`{rel_mod}:{imp_line}` 显式导入 `{orig_name}`，并在 `{rel_mod}:{call_line}`（`{fn_name}`）调用",
                            })
                            if (target_file, orig_name) not in confirmed_fn_set:
                                confirmed_fn_set.add((target_file, orig_name))
                                confirmed_functions.append((target_file, orig_name))
                                queue.append((target_file, orig_name, depth + 1))

                elif isinstance(callee, ast.Attribute):
                    attr = callee.attr
                    if attr in _DB_CALL_ATTRS:
                        _add_unique(data_nodes, {
                            "file": rel_mod,
                            "line": call_line,
                            "symbol": ast.unparse(callee)[:80],
                            "layer": "data_layer",
                            "status": "confirmed",
                            "evidence": f"`{fn_name}` 调用数据库/存储操作 `{ast.unparse(callee)[:80]}`",
                        })
                    if isinstance(callee.value, ast.Name) and callee.value.id in mod_imports:
                        target_file, imp_line = mod_imports[callee.value.id]
                        target_mod = py_modules.get(target_file)
                        if target_mod is not None and attr in target_mod["defs"]:
                            target_node = target_mod["defs"][attr]
                            rel_target = str(target_file.relative_to(ws))
                            referenced_symbol_names.add(attr)
                            confirmed_modules.add(target_file)
                            _add_unique(logic_nodes, {
                                "file": rel_target,
                                "line": target_node.lineno,
                                "symbol": attr,
                                "layer": "business_logic",
                                "status": "confirmed",
                                "evidence": f"`{rel_mod}:{imp_line}` 显式导入模块 `{callee.value.id}`，在 `{rel_mod}:{call_line}` 调用 `{attr}`",
                            })
                            if (target_file, attr) not in confirmed_fn_set:
                                confirmed_fn_set.add((target_file, attr))
                                confirmed_functions.append((target_file, attr))
                                queue.append((target_file, attr, depth + 1))
                    elif isinstance(callee.value, ast.Name) and callee.value.id == "importlib" and attr == "import_module":
                        _add_unique(unverified_refs, {
                            "file": rel_mod,
                            "line": call_line,
                            "symbol": ast.unparse(subnode)[:100],
                            "layer": "business_logic",
                            "status": "unverified",
                            "evidence": f"`{fn_name}` 使用 `importlib.import_module` 动态加载模块，待验证",
                        })

    # 4. 追踪关联测试（同子项目或导入已证实模块/调用已证实端点/断言检索词）
    for test_path in test_py_files:
        tmod = py_modules.get(test_path)
        if tmod is None:
            continue
        rel_test = str(test_path.relative_to(ws))
        t_sub_root = _subproject_root_for(test_path)
        t_sym_imports, t_mod_imports = _build_module_import_map(tmod, search_roots=[t_sub_root, root], ws=ws)
        imported_targets = {t[0] for t in t_sym_imports.values()} | {t[0] for t in t_mod_imports.values()}
        imports_confirmed = bool(imported_targets & confirmed_modules)

        for fn_name, fn_node in tmod["defs"].items():
            if not fn_name.startswith("test_"):
                continue
            fn_src = ast.get_source_segment(tmod["text"], fn_node) or ""
            reasons: list[str] = []
            for ep in sorted(discovered_endpoints):
                if f'"{ep}' in fn_src or f"'{ep}" in fn_src:
                    reasons.append(f"请求端点 `{ep}`")
            if not is_endpoint_query and query_cf in fn_src.casefold():
                reasons.append(f"包含检索词 `{cleaned_query}`")
            if imports_confirmed and not reasons:
                for sym in sorted(referenced_symbol_names):
                    if re.search(rf"\b{re.escape(sym)}\b", fn_src):
                        reasons.append(f"调用已证实符号 `{sym}`")
            if reasons or (imports_confirmed and any(ep in fn_src for ep in discovered_endpoints)):
                _add_unique(test_nodes, {
                    "file": rel_test,
                    "line": fn_node.lineno,
                    "symbol": fn_name,
                    "layer": "test",
                    "status": "confirmed",
                    "evidence": "；".join(reasons) if reasons else "导入并覆盖已证实模块",
                })

    # 5. 列出同名但未在调用链中证实的干扰函数（明确排除，避免误改）
    excluded_same_name: list[dict[str, Any]] = []
    for sym_name in sorted(referenced_symbol_names):
        for def_path, def_line in all_py_defs.get(sym_name, []):
            if (def_path, sym_name) not in confirmed_fn_set:
                excluded_same_name.append({
                    "file": str(def_path.relative_to(ws)),
                    "line": def_line,
                    "symbol": sym_name,
                    "reason": f"虽与已证实符号 `{sym_name}` 同名，但未出现在调用方导入链中，不得当成已证实调用",
                })

    return {
        "query": cleaned_query,
        "scan_root": _rel_cwd(root, ws),
        "endpoints_discovered": sorted(discovered_endpoints),
        "frontend": frontend_nodes,
        "endpoints": endpoint_nodes,
        "business_logic": logic_nodes,
        "data_layer": data_nodes,
        "tests": test_nodes,
        "unverified": unverified_refs,
        "excluded_same_name": excluded_same_name,
        "filter_note": files_mod._scan_filter_note(stats).strip(),
    }


def _format_trace_call_path(trace: dict[str, Any]) -> str:
    lines: list[str] = [
        f"# 功能调用路径追踪（检索词：`{trace['query']}`，扫描起点：`{trace['scan_root']}`）",
        "说明：仅将经导入链或静态字面量证实的节点标记为已证实；动态引用标明待验证，同名未导入函数已明确排除。",
    ]

    sections = [
        ("frontend", "调用方 / 前端入口（已证实）"),
        ("endpoints", "接口 / 路由定义（已证实）"),
        ("business_logic", "业务逻辑调用链（已证实）"),
        ("data_layer", "数据 / 存储层（已证实）"),
        ("tests", "关联测试（已证实）"),
    ]
    any_found = False
    for key, title in sections:
        items = trace.get(key) or []
        if not items:
            continue
        any_found = True
        lines.append(f"\n## {title}")
        for item in items[:25]:
            lines.append(
                f"- `{item['file']}:{item['line']}` 符号 `{item['symbol']}` — 依据：{item['evidence']}"
            )

    if trace.get("unverified"):
        any_found = True
        lines.append("\n## 动态引用 / 待验证（未证实调用）")
        for item in trace["unverified"][:20]:
            lines.append(
                f"- [待验证] `{item['file']}:{item['line']}` `{item['symbol']}` — {item['evidence']}"
            )

    if trace.get("excluded_same_name"):
        lines.append("\n## 同名未证实候选（已排除，勿误当调用目标）")
        for item in trace["excluded_same_name"][:15]:
            lines.append(
                f"- [排除] `{item['file']}:{item['line']}` 符号 `{item['symbol']}` — {item['reason']}"
            )

    if not any_found:
        lines.append("\n未在当前扫描范围内定位到匹配的功能调用路径，请尝试更换更具体的页面文案、端点路径或符号名。")

    if trace.get("filter_note"):
        lines.append(f"\n{trace['filter_note']}")

    text = redact_sensitive_text("\n".join(lines))
    if len(text) > MAX_TRACE_SUMMARY_CHARS:
        text = text[:MAX_TRACE_SUMMARY_CHARS] + "\n…[调用路径追踪已截断]"
    return text


@tool(parse_docstring=True)
def trace_call_path(query: str, path: str = ".") -> str:
    """从页面文案、端点路径（如 `/runs`）或函数符号反查调用方、接口、业务逻辑、数据层及测试。

    记录文件、行号、符号与判断依据；动态引用标明待验证，不会把未导入的同名函数当成已证实调用。

    Args:
        query: 页面文案（如“继续加载”）、端点路径（如 `/runs`）或核心函数名。
        path: 扫描起点目录（相对于工作区），默认 '.'。

    Returns:
        分层的结构化调用路径追踪结果。
    """
    cleaned = (query or "").strip()
    if not cleaned:
        return "query 不能为空。"
    if len(cleaned) > 200:
        return "query 不能超过 200 个字符。"
    root, err = files_mod._scan_root(path)
    if root is None:
        return err
    trace = trace_feature_call_path(cleaned, root)
    return _format_trace_call_path(trace)


def _git_dirty_paths(ws: Path) -> list[str]:
    """只读读取当前工作区未提交/未跟踪文件列表，失败或非 Git 仓库时静默返回空列表。"""
    code, out = _run_git(["status", "--porcelain"], timeout=10)
    if code != 0 or not out:
        return []
    dirty: list[str] = []
    for raw_line in out.splitlines():
        parts = raw_line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        rel = parts[1].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        rel = rel.strip('"')
        if not rel or rel.endswith("/"):
            continue
        target = (ws / rel).resolve()
        if target.is_relative_to(ws) and not files_mod._is_sensitive_file(target):
            if rel not in dirty:
                dirty.append(rel)
    return dirty


def _detect_behavioral_invariants(
    confirmed_files: dict[str, dict[str, Any]],
    ws: Path,
) -> list[dict[str, Any]]:
    """从已证实的受影响源码中静态识别关键行为约束：先筛选后分页、工作区隔离、前端翻页状态与默认参数兼容。"""
    invariants: list[dict[str, Any]] = []
    seen_kinds: set[str] = set()

    for rel_path, meta in sorted(confirmed_files.items()):
        fpath = (ws / rel_path).resolve()
        if not fpath.is_file():
            continue
        layers = set(meta.get("layers") or [])
        ext = fpath.suffix.lower()
        text = _read_trace_text(fpath)
        if text is None:
            continue

        if ext == ".py":
            parsed = _parse_python_module(fpath)
            if parsed is None:
                continue
            target_syms = set(meta.get("symbols") or [])
            for sym_name, fn_node in parsed["defs"].items():
                if target_syms and sym_name not in target_syms:
                    continue
                fn_src = ast.get_source_segment(parsed["text"], fn_node) or ""
                arg_names = {a.arg for a in fn_node.args.args} | {a.arg for a in fn_node.args.kwonlyargs}
                has_pagination = bool(
                    {"offset", "limit", "page", "cursor"} & arg_names
                    or re.search(r"\[[^\]]*offset[^\]]*:[^\]]*limit[^\]]*\]", fn_src)
                    or re.search(r"\b(?:OFFSET|LIMIT)\b", fn_src, re.IGNORECASE)
                )
                has_filter = bool(
                    re.search(r"\bif\b.+\bin\b|\bfor\b.+\bif\b|\bWHERE\b", fn_src)
                )
                if has_pagination and (has_filter or "business_logic" in layers) and "filter_before_pagination" not in seen_kinds:
                    seen_kinds.add("filter_before_pagination")
                    end_line = getattr(fn_node, "end_lineno", fn_node.lineno)
                    invariants.append({
                        "kind": "filter_before_pagination",
                        "title": "先筛选后分页",
                        "file": rel_path,
                        "line": fn_node.lineno,
                        "symbol": sym_name,
                        "evidence": (
                            f"`{rel_path}:{fn_node.lineno}-{end_line}` 的 `{sym_name}` 包含分页参数/切片（offset/limit），"
                            "新增筛选条件必须在分页切片之前执行，避免仅过滤首屏或漏项。"
                        ),
                    })
                has_workspace_scope = bool(
                    "workspace" in arg_names
                    or "workspace_id" in arg_names
                    or re.search(r"""['"]workspace['"]|\bworkspace\b""", fn_src)
                )
                if has_workspace_scope and "workspace_isolation" not in seen_kinds:
                    seen_kinds.add("workspace_isolation")
                    invariants.append({
                        "kind": "workspace_isolation",
                        "title": "工作区隔离",
                        "file": rel_path,
                        "line": fn_node.lineno,
                        "symbol": sym_name,
                        "evidence": (
                            f"`{rel_path}:{fn_node.lineno}` 的 `{sym_name}` 按工作区过滤数据，"
                            "新增筛选、分页或查询条件时必须保持工作区隔离，不得混入其他工作区记录。"
                        ),
                    })
                if "endpoint" in layers and has_pagination and "default_param_compatibility" not in seen_kinds:
                    seen_kinds.add("default_param_compatibility")
                    invariants.append({
                        "kind": "default_param_compatibility",
                        "title": "默认参数向后兼容",
                        "file": rel_path,
                        "line": fn_node.lineno,
                        "symbol": sym_name,
                        "evidence": (
                            f"`{rel_path}:{fn_node.lineno}` 的接口 `{sym_name}` 带有分页/查询参数，"
                            "新增筛选参数须设为可选并保留不传参数时的原有顺序、结构与分页行为。"
                        ),
                    })

        elif ext in _FRONTEND_EXTS and "frontend" in layers:
            lines = text.splitlines()
            state_lines: list[int] = []
            for idx, line in enumerate(lines, start=1):
                if any(tok in line for tok in ("childElementCount", "offset=", "limit=", ".hidden", "addEventListener")):
                    state_lines.append(idx)
            if state_lines and "frontend_pagination_state" not in seen_kinds:
                seen_kinds.add("frontend_pagination_state")
                line_hint = ", ".join(f"L{ln}" for ln in state_lines[:5])
                invariants.append({
                    "kind": "frontend_pagination_state",
                    "title": "前端翻页状态",
                    "file": rel_path,
                    "line": state_lines[0],
                    "symbol": Path(rel_path).name,
                    "evidence": (
                        f"`{rel_path}`（{line_hint}）通过列表计数/偏移量与「继续加载」按钮控制翻页；"
                        "切换筛选条件时须清空列表并重置分页偏移，继续加载时须携带当前筛选参数并正确更新按钮显隐。"
                    ),
                })

    return invariants


def analyze_impact_scope(
    queries: list[str],
    root: Path,
    *,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """综合项目入口与调用链追踪，形成只读影响范围：拟改文件、需核对调用方、测试、受保护路径与关键行为约束。"""
    ws = workspace or files_mod.workspace_root()
    project_report = analyze_project_entries(root, workspace=ws)

    merged_frontend: list[dict[str, Any]] = []
    merged_endpoints: list[dict[str, Any]] = []
    merged_logic: list[dict[str, Any]] = []
    merged_data: list[dict[str, Any]] = []
    merged_tests: list[dict[str, Any]] = []
    merged_unverified: list[dict[str, Any]] = []
    merged_excluded: dict[tuple[str, str], dict[str, Any]] = {}
    discovered_endpoints: set[str] = set()
    filter_notes: list[str] = []

    def _extend_unique(dst: list[dict[str, Any]], items: list[dict[str, Any]]) -> None:
        seen = {(i.get("file"), i.get("line"), i.get("symbol"), i.get("layer")) for i in dst}
        for item in items:
            key = (item.get("file"), item.get("line"), item.get("symbol"), item.get("layer"))
            if key not in seen:
                seen.add(key)
                dst.append(item)

    for q in queries:
        trace = trace_feature_call_path(q, root, workspace=ws)
        discovered_endpoints.update(trace.get("endpoints_discovered") or [])
        _extend_unique(merged_frontend, trace.get("frontend") or [])
        _extend_unique(merged_endpoints, trace.get("endpoints") or [])
        _extend_unique(merged_logic, trace.get("business_logic") or [])
        _extend_unique(merged_data, trace.get("data_layer") or [])
        _extend_unique(merged_tests, trace.get("tests") or [])
        _extend_unique(merged_unverified, trace.get("unverified") or [])
        for exc in trace.get("excluded_same_name") or []:
            merged_excluded[(exc["file"], exc["symbol"])] = exc
        if trace.get("filter_note"):
            filter_notes.append(trace["filter_note"])

    # 1. 聚合已证实的受影响业务/接口/前端文件，并核对工作区保护规则
    rules = current_workspace_rules()
    raw_targets: dict[str, dict[str, Any]] = {}
    for layer_name, bucket in (
        ("frontend", merged_frontend),
        ("endpoint", merged_endpoints),
        ("business_logic", merged_logic),
        ("data_layer", merged_data),
    ):
        for node in bucket:
            rel = node["file"]
            entry = raw_targets.setdefault(
                rel,
                {"file": rel, "layers": [], "symbols": [], "lines": [], "reasons": []},
            )
            if layer_name not in entry["layers"]:
                entry["layers"].append(layer_name)
            sym = node.get("symbol")
            if sym and sym not in entry["symbols"]:
                entry["symbols"].append(sym)
            ln = node.get("line")
            if isinstance(ln, int) and ln not in entry["lines"]:
                entry["lines"].append(ln)
            ev = node.get("evidence")
            if ev and ev not in entry["reasons"] and len(entry["reasons"]) < 3:
                entry["reasons"].append(ev)

    files_to_modify: list[dict[str, Any]] = []
    protected_paths: list[dict[str, Any]] = []
    protected_seen: set[tuple[str, str]] = set()

    def _add_protected(path_str: str, category: str, reason: str) -> None:
        key = (path_str, category)
        if key not in protected_seen:
            protected_seen.add(key)
            protected_paths.append({"path": path_str, "category": category, "reason": reason})

    for rel, entry in sorted(raw_targets.items()):
        target_abs = (ws / rel).resolve()
        rule_hit = match_workspace_rule(target_abs, ws, rules)
        if rule_hit is not None or files_mod._is_sensitive_file(target_abs):
            kind = "blocked" if rule_hit == "blocked" else ("read_only" if rule_hit == "read_only" else "sensitive")
            _add_protected(
                rel,
                kind,
                f"命中受保护规则（{kind}），虽然在调用链中但禁止直接修改",
            )
        else:
            files_to_modify.append(entry)

    # 2. 收集工作区显式保护规则、无关同名干扰模块、以及与本功能无关的未提交/未跟踪用户文件
    for bp in rules.blocked_paths:
        _add_protected(bp, "blocked", "工作区规则声明禁止访问")
    for rop in rules.read_only_paths:
        _add_protected(rop, "read_only", "工作区规则声明只读，禁止修改")

    modify_set = {item["file"] for item in files_to_modify}
    test_file_set = {item["file"] for item in merged_tests}

    for (exc_file, exc_sym), exc in sorted(merged_excluded.items()):
        if exc_file not in modify_set:
            _add_protected(
                exc_file,
                "unrelated_same_name",
                f"同名无关干扰模块（含 `{exc_sym}`，未在调用链中），保留不改动",
            )

    for dirty_rel in _git_dirty_paths(ws):
        if dirty_rel not in modify_set and dirty_rel not in test_file_set:
            _add_protected(
                dirty_rel,
                "uncommitted_user_file",
                "用户已有未提交/未跟踪文件且不在本功能调用链中，保留不改动",
            )

    # 3. 反向检索需核对的调用方（非测试源码中显式导入拟改业务模块或请求已发现端点的其他文件 + 动态未证实引用）
    callers_to_verify: list[dict[str, Any]] = []
    caller_seen: set[tuple[str, int, str]] = set()

    def _add_caller(file_str: str, line_no: int, symbol: str, status: str, reason: str) -> None:
        key = (file_str, line_no, symbol)
        if key not in caller_seen:
            caller_seen.add(key)
            callers_to_verify.append({
                "file": file_str,
                "line": line_no,
                "symbol": symbol,
                "status": status,
                "reason": reason,
            })

    confirmed_logic_paths = {(ws / item["file"]).resolve() for item in merged_logic}
    if confirmed_logic_paths or discovered_endpoints:
        scan_stats = files_mod._ScanStats()
        manifest_dirs = sorted(
            [(ws / sp["cwd"]).resolve() for sp in project_report["subprojects"]],
            key=lambda p: len(p.parts),
            reverse=True,
        )

        def _sub_root(fpath: Path) -> Path:
            for mdir in manifest_dirs:
                if fpath.is_relative_to(mdir):
                    return mdir
            return root

        for candidate in files_mod._iter_visible_files(root, scan_stats):
            rel_ws = str(candidate.relative_to(ws))
            if _is_test_file(candidate.relative_to(ws)):
                continue
            ext = candidate.suffix.lower()
            if ext == ".py" and rel_ws not in modify_set:
                parsed = _parse_python_module(candidate)
                if parsed is None:
                    continue
                sym_imp, mod_imp = _build_module_import_map(
                    parsed, search_roots=[_sub_root(candidate), root], ws=ws
                )
                for local_name, (t_file, orig_name, imp_line) in sym_imp.items():
                    if t_file in confirmed_logic_paths:
                        _add_caller(
                            rel_ws,
                            imp_line,
                            local_name,
                            "confirmed",
                            f"导入拟改业务模块 `{t_file.relative_to(ws)}` 的 `{orig_name}`，改动签名或行为时须核对",
                        )
                for alias, (t_file, imp_line) in mod_imp.items():
                    if t_file in confirmed_logic_paths:
                        _add_caller(
                            rel_ws,
                            imp_line,
                            alias,
                            "confirmed",
                            f"导入拟改业务模块 `{t_file.relative_to(ws)}`，须核对调用兼容性",
                        )
            elif ext in _FRONTEND_EXTS and rel_ws not in modify_set and discovered_endpoints:
                text = _read_trace_text(candidate) or ""
                for idx, line in enumerate(text.splitlines(), start=1):
                    for url_match in _LITERAL_URL_RE.findall(line):
                        ep = _normalize_endpoint(url_match)
                        if ep in discovered_endpoints:
                            _add_caller(
                                rel_ws,
                                idx,
                                ep,
                                "confirmed",
                                f"前端文件请求受影响端点 `{ep}`，须核对参数与响应兼容",
                            )

    # 拟改前端/路由文件本身若作为上层调用方调用下层业务函数，也补充到调用方摘要，方便核对跨层契约
    for ep_node in merged_endpoints:
        _add_caller(
            ep_node["file"],
            ep_node["line"],
            ep_node["symbol"],
            "confirmed",
            f"接口层调用方：{ep_node['evidence']}",
        )
    for fe_node in merged_frontend:
        if fe_node.get("symbol", "").startswith("/"):
            _add_caller(
                fe_node["file"],
                fe_node["line"],
                fe_node["symbol"],
                "confirmed",
                f"前端页面调用方：{fe_node['evidence']}",
            )
    for unv in merged_unverified:
        _add_caller(
            unv["file"],
            unv["line"],
            unv["symbol"],
            "unverified",
            unv["evidence"],
        )

    # 4. 聚合受影响子项目的测试文件与可执行检查命令
    affected_cwds: set[str] = set()
    all_touched_files = modify_set | test_file_set
    for sp in project_report["subprojects"]:
        sp_cwd = sp["cwd"]
        prefix = "" if sp_cwd == "." else f"{sp_cwd}/"
        if any(f.startswith(prefix) if prefix else True for f in all_touched_files):
            affected_cwds.add(sp_cwd)
    if not affected_cwds and project_report["subprojects"]:
        affected_cwds.add(project_report["subprojects"][0]["cwd"])

    recommended_checks: list[dict[str, Any]] = []
    for sp in project_report["subprojects"]:
        if sp["cwd"] in affected_cwds:
            recommended_checks.extend(sp.get("supported_checks") or [])

    # 5. 识别关键行为约束（先筛选后分页、工作区隔离、前端翻页状态、默认参数兼容）
    invariants = _detect_behavioral_invariants(raw_targets, ws)

    return {
        "queries": list(queries),
        "scan_root": _rel_cwd(root, ws),
        "affected_subprojects": sorted(affected_cwds),
        "files_to_modify": files_to_modify,
        "callers_to_verify": callers_to_verify,
        "tests": merged_tests,
        "recommended_checks": recommended_checks,
        "protected_paths": protected_paths,
        "invariants": invariants,
        "filter_note": filter_notes[0] if filter_notes else project_report.get("filter_note", ""),
    }


def _format_impact_scope(impact: dict[str, Any]) -> str:
    q_label = "、".join(f"`{q}`" for q in impact["queries"])
    lines: list[str] = [
        f"# 影响范围分析（检索词：{q_label}，扫描起点：`{impact['scan_root']}`）",
        "说明：纯只读分析结果；已区分拟改文件、需核对调用方、关联测试、受保护路径与关键行为约束。",
    ]
    if impact["affected_subprojects"]:
        lines.append("- **受影响子项目工作目录（cwd）**：" + "、".join(f"`{c}`" for c in impact["affected_subprojects"]))

    lines.append("\n## 1. 拟改文件")
    if impact["files_to_modify"]:
        for item in impact["files_to_modify"]:
            layers = "/".join(item["layers"])
            syms = ", ".join(f"`{s}`" for s in item["symbols"][:6])
            lines.append(
                f"- `{item['file']}`（层级：{layers}；符号：{syms or '—'}）— " + "；".join(item["reasons"][:2])
            )
    else:
        lines.append("- （未定位到可写的拟改文件，请核对检索词或查看受保护路径冲突）")

    lines.append("\n## 2. 需核对的调用方")
    if impact["callers_to_verify"]:
        for item in impact["callers_to_verify"][:20]:
            tag = "[待验证]" if item["status"] == "unverified" else "[已证实]"
            lines.append(f"- {tag} `{item['file']}:{item['line']}` `{item['symbol']}` — {item['reason']}")
    else:
        lines.append("- （未发现其他调用方）")

    lines.append("\n## 3. 关联测试与建议检查")
    if impact["tests"]:
        for item in impact["tests"][:15]:
            lines.append(f"- 测试 `{item['file']}:{item['line']}` `{item['symbol']}` — {item['evidence']}")
    else:
        lines.append("- （未定位到直接覆盖该路径的测试文件，改动时需补充测试）")
    if impact["recommended_checks"]:
        check_strs = [
            f"`{' '.join(c['argv'])}`（cwd=`{c['cwd']}`）"
            for c in impact["recommended_checks"][:8]
        ]
        lines.append("- 建议检查命令：" + "；".join(check_strs))

    lines.append("\n## 4. 受保护路径与保留不改动项")
    if impact["protected_paths"]:
        for item in impact["protected_paths"][:20]:
            lines.append(f"- [`{item['category']}`] `{item['path']}` — {item['reason']}")
    else:
        lines.append("- （当前无额外受保护路径或同名干扰模块）")

    if impact["invariants"]:
        lines.append("\n## 5. 关键行为约束（实现与验证必核）")
        for inv in impact["invariants"]:
            lines.append(f"- **{inv['title']}**（`{inv['file']}:{inv['line']}`）：{inv['evidence']}")

    if impact.get("filter_note"):
        lines.append(f"\n{impact['filter_note']}")

    text = redact_sensitive_text("\n".join(lines))
    if len(text) > MAX_IMPACT_SUMMARY_CHARS:
        text = text[:MAX_IMPACT_SUMMARY_CHARS] + "\n…[影响范围分析已截断]"
    return text


@tool(parse_docstring=True)
def analyze_feature_impact(queries: list[str], path: str = ".") -> str:
    """基于页面文案、端点或符号生成只读影响范围：区分拟改文件、需核对调用方、关联测试、受保护路径与关键行为约束。

    自动排除未在调用链中的同名干扰模块与用户已有未提交无关文件，全程零写入。

    Args:
        queries: 1-5 个定位线索（如页面文案“继续加载”、端点 `/runs` 或核心符号）。
        path: 扫描起点目录（相对于工作区），默认 '.'。

    Returns:
        结构化的影响范围清单与关键行为约束说明。
    """
    if not isinstance(queries, list) or not (1 <= len(queries) <= MAX_IMPACT_QUERIES):
        return f"queries 必须是 1-{MAX_IMPACT_QUERIES} 个非空字符串组成的列表。"
    cleaned_queries: list[str] = []
    for raw_q in queries:
        if not isinstance(raw_q, str) or not raw_q.strip():
            return "queries 中不能包含空字符串。"
        if len(raw_q.strip()) > 200:
            return "单条 query 不能超过 200 个字符。"
        cleaned_queries.append(raw_q.strip())
    root, err = files_mod._scan_root(path)
    if root is None:
        return err
    impact = analyze_impact_scope(cleaned_queries, root)
    return _format_impact_scope(impact)


@tool(parse_docstring=True)
def review_copy_changes(runtime: ToolRuntime[AgentContext] = None) -> str:
    """核对当前开发任务隔离副本的完整文件差异和未知变更。

    Returns:
        预期差异、未知变更及是否可进入交付清单的 JSON 摘要。
    """
    ctx = runtime.context if runtime is not None else None
    copy = getattr(ctx, "isolated_copy", None)
    auth = getattr(ctx, "plan_authorization", None)
    if copy is None or auth is None:
        return "当前没有已批准的开发任务隔离副本。"
    store = resolve_runtime_store(ctx)
    result = reconcile_copy(
        root=copy.copy_root, baseline=copy.copied_files,
        allowed_paths=set(auth.write_paths), store=store, task_id=auth.task_id,
    )
    from ..verification import recommend_affected_tests

    changed = list(result.get("expected") or []) + list(result.get("unknown") or [])
    result["recommended_tests"] = recommend_affected_tests(changed, Path(copy.copy_root))
    return json.dumps(result, ensure_ascii=False)


@tool(parse_docstring=True)
def find_symbol(
    name: str = "",
    kind: Literal["def", "refs", "all"] = "all",
    path: str = ".",
) -> str:
    """在工作区源码中跨语言查找符号的定义与引用位置（Python AST + JS/TS/Rust/Go tree-sitter）。

    Args:
        name: 符号名称（支持函数、类、结构体、方法名，如 `handleSubmit` 或 `User.save`）。
        kind: 查询类型：`def`（仅定义）、`refs`（仅引用）或 `all`（全部）。
        path: 相对于工作目录的搜索根目录，默认 `"."`。
    """
    symbol = str(name or "").strip()
    if not symbol:
        return "符号名称不能为空。"
    if kind not in {"def", "refs", "all"}:
        return "kind 仅支持 def、refs 或 all。"
    root, err = files_mod._scan_root(path)
    if root is None:
        return err

    ws = files_mod.workspace_root()
    stats = files_mod._ScanStats()
    short_name = symbol.rsplit(".", 1)[-1]
    word_re = re.compile(rf"\b{re.escape(short_name)}\b")
    defs: list[str] = []
    refs: list[str] = []
    scanned = 0

    for current, _dirs, filenames in files_mod._walk_visible(root, stats):
        for fname in filenames:
            check_current_cancelled()
            fpath = current / fname
            ext = fpath.suffix.lower()
            if ext not in _SOURCE_EXTS:
                continue
            scanned += 1
            if scanned > 400:
                break
            text = _read_trace_text(fpath)
            if text is None:
                continue
            rel = str(fpath.relative_to(ws))
            lines = text.splitlines()
            def_lines: set[int] = set()
            for sym in _collect_file_symbols(text, ext):
                if sym["qualname"] == symbol or sym["name"] == short_name:
                    def_lines.add(int(sym["start_line"]))
                    if kind in {"def", "all"} and len(defs) < 40:
                        defs.append(f"- {rel}:L{sym['start_line']}-L{sym['end_line']} [{sym['kind']}] {sym['signature']}")
            if kind in {"refs", "all"} and short_name in text and len(refs) < 60:
                for lineno, line in enumerate(lines, start=1):
                    if lineno in def_lines:
                        continue
                    stripped = line.strip()
                    if stripped.startswith(("#", "//", "/*", "*")):
                        continue
                    if word_re.search(line):
                        refs.append(f"- {rel}:L{lineno} {stripped[:120]}")
                        if len(refs) >= 60:
                            break
        if scanned > 400:
            break

    parts: list[str] = [f"符号 `{symbol}` 检索结果（扫描 {scanned} 个源码文件）："]
    if kind in {"def", "all"}:
        parts.append("## 定义\n" + ("\n".join(defs) if defs else "（未找到匹配定义）"))
    if kind in {"refs", "all"}:
        parts.append("## 引用\n" + ("\n".join(refs) if refs else "（未找到匹配引用）"))
    return "\n\n".join(parts)


@tool(parse_docstring=True)
def repo_map(path: str = ".", budget_chars: int = 4000) -> str:
    """生成工作区仓库结构地图，按跨文件引用重要度排序展示核心文件与顶层符号，减少盲目搜索。

    Args:
        path: 相对于工作目录的根目录，默认 `"."`。
        budget_chars: 输出字符预算（500-16000，默认 4000）。
    """
    budget = max(500, min(int(budget_chars or 4000), 16000))
    root, err = files_mod._scan_root(path)
    if root is None:
        return err

    ws = files_mod.workspace_root()
    stats = files_mod._ScanStats()
    file_entries: list[dict[str, Any]] = []
    all_texts: list[tuple[str, str]] = []

    for current, _dirs, filenames in files_mod._walk_visible(root, stats):
        for fname in filenames:
            check_current_cancelled()
            fpath = current / fname
            ext = fpath.suffix.lower()
            if ext not in _SOURCE_EXTS:
                continue
            text = _read_trace_text(fpath)
            if text is None:
                continue
            rel = str(fpath.relative_to(ws))
            all_texts.append((rel, text))
            symbols = [s for s in _collect_file_symbols(text, ext) if "." not in s["qualname"]]
            file_entries.append({"rel": rel, "symbols": symbols})
            if len(file_entries) >= 250:
                break
        if len(file_entries) >= 250:
            break

    if not file_entries:
        return "指定目录内未发现可索引的源码文件。"

    for entry in file_entries:
        score = len(entry["symbols"])
        rel = entry["rel"]
        for sym in entry["symbols"][:12]:
            sname = sym["name"]
            if len(sname) < 3:
                continue
            for other_rel, other_text in all_texts:
                if other_rel != rel and sname in other_text:
                    score += 1
        entry["score"] = score

    file_entries.sort(key=lambda e: (-e["score"], e["rel"]))
    lines: list[str] = [f"仓库结构地图（共 {len(file_entries)} 个源码文件，按重要度排序）："]
    used = len(lines[0])
    for entry in file_entries:
        sym_preview = ", ".join(f"L{s['start_line']} {s['name']}" for s in entry["symbols"][:8])
        if len(entry["symbols"]) > 8:
            sym_preview += f", …(+{len(entry['symbols']) - 8})"
        row = f"- {entry['rel']}: {sym_preview or '（无顶层符号）'}"
        if used + len(row) + 1 > budget:
            lines.append("…[已按字符预算截断]")
            break
        lines.append(row)
        used += len(row) + 1
    return "\n".join(lines)


CODE_NAV_TOOLS = [
    inspect_project_entries,
    trace_call_path,
    analyze_feature_impact,
    code_outline,
    find_symbol,
    repo_map,
    batch_search_text,
    git_status,
    git_diff,
    review_copy_changes,
    git_log,
]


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
