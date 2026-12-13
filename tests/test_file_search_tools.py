"""文件发现工具的沙箱、过滤、截断和结果格式测试。

全部用 pytest 临时目录替换 SANDBOX，不读取开发机真实项目或凭据。重点覆盖
目录树、文件名搜索和正文搜索共用的安全边界，防止三个入口逐渐出现不同规则。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from pathlib import Path
from threading import Barrier

import pytest

from agent.tools import files as files_mod
from agent.workspace import workspace_scope


# ============================================================
# 1. 临时工作区
# ============================================================

@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """建立含源码、生成目录、敏感文件、大文件、二进制和越界链接的工作区。"""
    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path.resolve())

    source = tmp_path / "src"
    source.mkdir()
    (source / "Main.PY").write_text(
        "第一行\nNeedle 在这里\n" + "很长" * 200,
        encoding="utf-8",
    )
    nested = source / "nested"
    nested.mkdir()
    (nested / "helper.py").write_text("needle helper\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("needle readme\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("KEY=replace-me\n", encoding="utf-8")
    (tmp_path / ".env").write_text("needle=real-secret\n", encoding="utf-8")

    for dirname in (".hidden", ".git", "node_modules", "build"):
        target = tmp_path / dirname / "ignored.py"
        target.parent.mkdir()
        target.write_text("needle hidden\n", encoding="utf-8")

    (tmp_path / "binary.bin").write_bytes(b"\x00needle")
    (tmp_path / "large.txt").write_bytes(
        b"x" * files_mod.MAX_READ_BYTES + b"needle-after-limit"
    )

    outside = tmp_path.parent / f"{tmp_path.name}-outside-secret.txt"
    outside.write_text("needle outside\n", encoding="utf-8")
    (source / "outside-link.txt").symlink_to(outside)

    try:
        yield tmp_path
    finally:
        outside.unlink(missing_ok=True)


# ============================================================
# 2. 目录树与文件名搜索
# ============================================================

def test_directory_tree_respects_depth_filters_and_symlink_boundary(workspace):
    """目录树展示层级，同时隐藏凭据、隐藏/依赖目录和越界链接。"""
    shallow = files_mod.directory_tree.invoke({"max_depth": 1})
    assert "[D] ./" in shallow
    assert "[D] src/" in shallow
    assert "Main.PY" not in shallow
    assert ".env.example" in shallow

    tree = files_mod.directory_tree.invoke({"max_depth": 3})
    assert "[F] Main.PY" in tree
    assert "[D] nested/" in tree
    assert "[F] helper.py" in tree
    assert ".env  " not in tree and "real-secret" not in tree
    assert "outside-link.txt" not in tree and "outside-secret" not in tree
    for dirname in (".hidden", ".git", "node_modules", "build"):
        assert f"[D] {dirname}/" not in tree
        assert dirname in tree  # 过滤说明明确告知结果不是全量扫描。
    assert "已隐藏敏感配置或密钥文件" in tree


def test_directory_tree_validates_root_limits_and_truncates(workspace):
    """无效目录或无限制参数返回说明，达到条目上限时明确标记。"""
    assert "不是目录" in files_mod.directory_tree.invoke({"path": "README.md"})
    assert "1-8" in files_mod.directory_tree.invoke({"max_depth": 0})
    assert "1-500" in files_mod.directory_tree.invoke({"max_entries": 999})
    result = files_mod.directory_tree.invoke({"max_entries": 2})
    assert "已达到 2 项上限" in result


def test_search_files_matches_relative_names_without_exposing_filtered_paths(workspace):
    """文件名搜索不区分大小写，可限定目录，并沿用所有过滤规则。"""
    result = files_mod.search_files.invoke({"query": "main.py"})
    assert "src/Main.PY" in result
    assert "bytes" in result

    scoped = files_mod.search_files.invoke({"query": ".py", "path": "src"})
    assert "src/Main.PY" in scoped and "src/nested/helper.py" in scoped
    assert "ignored.py" not in scoped and "outside-link.txt" not in scoped
    assert "query 不能为空" in files_mod.search_files.invoke({"query": "  "})
    assert "1-200" in files_mod.search_files.invoke({"query": "py", "max_results": 0})


# ============================================================
# 3. 正文搜索
# ============================================================

def test_search_text_returns_line_numbers_and_applies_all_filters(workspace):
    """正文搜索返回可定位结果，不读取凭据、生成目录、二进制或大文件尾部。"""
    result = files_mod.search_text.invoke({"query": "needle"})
    assert "src/Main.PY:2: Needle 在这里" in result
    assert "src/nested/helper.py:1: needle helper" in result
    assert "README.md:1: needle readme" in result
    assert ".env:" not in result and "real-secret" not in result
    assert "ignored.py" not in result and "outside" not in result
    assert "needle-after-limit" not in result
    assert "大文件只搜索了前" in result
    assert "已跳过 1 个二进制文件" in result


def test_search_text_supports_pattern_case_scope_preview_and_result_limit(workspace):
    """范围、glob、大小写、单行预览和结果条数都按调用参数生效。"""
    py_only = files_mod.search_text.invoke({
        "query": "Needle", "path": "src", "pattern": "*.py", "case_sensitive": True,
    })
    assert "src/Main.PY" not in py_only  # glob 本身区分扩展名大小写。
    assert "没有" in py_only

    insensitive = files_mod.search_text.invoke({
        "query": "NEEDLE", "path": "src", "pattern": "*", "max_results": 1,
    })
    assert "src/Main.PY:2" in insensitive
    assert "只返回前 1 处" in insensitive

    long_line = files_mod.search_text.invoke({"query": "很长"})
    preview = next(line for line in long_line.splitlines() if "src/Main.PY:3:" in line)
    assert preview.endswith("…")
    assert len(preview) < files_mod.MAX_SEARCH_LINE_CHARS + 40


def test_search_tools_reject_sensitive_and_out_of_sandbox_roots(workspace):
    """直接把敏感路径或工作区外路径设为扫描起点也不能绕过保护。"""
    assert "安全原因" in files_mod.search_text.invoke({"query": "x", "path": ".env"})
    assert "允许范围" in files_mod.search_files.invoke({"query": "x", "path": "../"})
    assert "query 不能为空" in files_mod.search_text.invoke({"query": ""})
    assert "1-200" in files_mod.search_text.invoke({"query": "x", "max_results": 201})


def test_list_files_enforces_its_documented_result_ceiling(workspace):
    """旧列表工具也不能通过调用参数绕过 200 条输出硬上限。"""
    assert "1-200" in files_mod.list_files.invoke({"max_results": 201})


def test_list_files_hides_runtime_sqlite_sidecars(workspace):
    """运行库 WAL/SHM 随连接消失，不能先列出再触发 stat 竞态。"""
    database = workspace / "runtime.sqlite3"
    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE sample (value INTEGER)")
        connection.commit()
        assert (workspace / "runtime.sqlite3-shm").is_file()
        (workspace / "store.sqlite").write_bytes(b"SQLite format 3\x00")
        listed = files_mod.list_files.invoke({"pattern": "*"})
        assert "runtime.sqlite3" not in listed
        assert "store.sqlite" not in listed
        assert "数据库" in files_mod.read_file.invoke({"path": "runtime.sqlite3"})
    finally:
        connection.close()


def test_list_files_skips_file_removed_after_scan(workspace, monkeypatch):
    """用户或 SQLite 删除文件后，目录清单仍能返回其他文件。"""
    stable = workspace / "stable.txt"
    vanished = workspace / "vanished.txt"
    stable.write_text("stable", encoding="utf-8")
    vanished.write_text("temporary", encoding="utf-8")
    original = files_mod._list_matching_files

    def remove_after_scan(root, pattern):
        result = original(root, pattern)
        vanished.unlink()
        return result

    monkeypatch.setattr(files_mod, "_list_matching_files", remove_after_scan)
    listed = files_mod.list_files.invoke({"pattern": "*.txt"})
    assert "stable.txt" in listed
    assert "vanished.txt" not in listed


def test_concurrent_workspace_contexts_keep_file_reads_and_writes_isolated(tmp_path):
    """并行任务各自读写绑定目录，不受其他任务的工作区选择影响。"""
    projects = [tmp_path / "project-a", tmp_path / "project-b"]
    for index, project in enumerate(projects):
        project.mkdir()
        (project / "same.txt").write_text(f"项目{index}", encoding="utf-8")
    barrier = Barrier(2)

    def read_and_write(project: Path, index: int) -> tuple[str, str]:
        with workspace_scope(project):
            barrier.wait(timeout=5)
            read = files_mod.read_file.func(path="same.txt")
            write = files_mod.write_file.func(path="out/result.txt", content=f"结果{index}")
            return read, write

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda item: read_and_write(item[1], item[0]), enumerate(projects)))

    assert "项目0" in results[0][0] and "项目1" in results[1][0]
    assert (projects[0] / "out/result.txt").read_text(encoding="utf-8") == "结果0"
    assert (projects[1] / "out/result.txt").read_text(encoding="utf-8") == "结果1"
    assert "已写入 out/result.txt" in results[0][1]
    assert "已写入 out/result.txt" in results[1][1]
    assert f"绝对路径：{projects[0] / 'out/result.txt'}" in results[0][1]
    assert f"绝对路径：{projects[1] / 'out/result.txt'}" in results[1][1]


def test_read_csv_parses_quoted_cells_and_paginates_without_executing_formulas(workspace):
    """CSV 解析保留单元格边界、BOM 和分页；公式只作为文本返回。"""
    (workspace / "sales.csv").write_text(
        '\ufeffname,amount,note\n甲,12,"含,逗号"\n乙,8,"跨\n行"\n丙,3,=1+1\n',
        encoding="utf-8",
    )
    first = json.loads(files_mod.read_csv.invoke({"path": "sales.csv", "limit": 2}))
    assert first["columns"] == ["name", "amount", "note"]
    assert first["total_rows"] == 3
    assert first["rows"] == [["甲", "12", "含,逗号"], ["乙", "8", "跨\n行"]]
    assert first["has_more"] is True
    last = json.loads(files_mod.read_csv.invoke({"path": "sales.csv", "offset": 2}))
    assert last["rows"] == [["丙", "3", "=1+1"]]
    assert last["has_more"] is False


def test_read_csv_keeps_workspace_and_secret_boundaries(workspace):
    """CSV 工具复用文件沙箱，不读取密钥路径或越界软链接。"""
    (workspace / ".env.csv").write_text("token,value\nsecret,1\n", encoding="utf-8")
    outside = workspace.parent / f"{workspace.name}-outside.csv"
    outside.write_text("name,value\noutside,1\n", encoding="utf-8")
    (workspace / "escape.csv").symlink_to(outside)
    try:
        assert "安全原因" in files_mod.read_csv.invoke({"path": ".env.csv"})
        assert "允许范围" in files_mod.read_csv.invoke({"path": "escape.csv"})
        assert "允许范围" in files_mod.read_csv.invoke({"path": str(outside)})
    finally:
        outside.unlink(missing_ok=True)


def test_read_csv_rejects_bad_shape_encoding_and_oversize(workspace):
    """错误 CSV 不返回貌似完整的数据，输入上限不读完整大文件。"""
    (workspace / "wide.csv").write_text(
        ",".join(f"c{i}" for i in range(files_mod.MAX_CSV_COLUMNS + 1)) + "\n",
        encoding="utf-8",
    )
    (workspace / "uneven.csv").write_text("a,b\n1\n", encoding="utf-8")
    (workspace / "bad.csv").write_bytes(b"a,b\n\xff,1\n")
    (workspace / "large.csv").write_bytes(b"a\n" + b"x" * files_mod.MAX_READ_BYTES)
    (workspace / "empty.csv").write_bytes(b"")

    assert "超过 30 列" in files_mod.read_csv.invoke({"path": "wide.csv"})
    assert "表头有 2 列" in files_mod.read_csv.invoke({"path": "uneven.csv"})
    assert "不是 UTF-8" in files_mod.read_csv.invoke({"path": "bad.csv"})
    assert "超过 200000 字节" in files_mod.read_csv.invoke({"path": "large.csv"})
    assert "没有表头" in files_mod.read_csv.invoke({"path": "empty.csv"})
    assert "1-20" in files_mod.read_csv.invoke({"path": "empty.csv", "limit": 21})
    assert "不小于 0" in files_mod.read_csv.invoke({"path": "empty.csv", "offset": -1})


def test_read_csv_caps_output_and_reports_truncated_cells(workspace):
    """大量宽单元格也不能绕过模型输出上限。"""
    header = ",".join(f"c{i}" for i in range(files_mod.MAX_CSV_COLUMNS))
    row = ",".join("x" * (files_mod.MAX_CSV_CELL_CHARS + 1) for _ in range(files_mod.MAX_CSV_COLUMNS))
    (workspace / "dense.csv").write_text(header + "\n" + "\n".join([row] * 20), encoding="utf-8")
    output = files_mod.read_csv.invoke({"path": "dense.csv"})
    data = json.loads(output)
    assert len(output) <= files_mod.MAX_CSV_OUTPUT_CHARS
    assert 0 < len(data["rows"]) < 20
    assert data["truncated_cells"] == len(data["rows"]) * files_mod.MAX_CSV_COLUMNS
    assert data["has_more"] is True
    assert data["output_truncated"] is True


def test_read_file_streams_past_200kb_chinese_utf8_tail_and_reports_search_coverage(tmp_path, monkeypatch):
    """P1.4：按需有界窗口可越过 200KB 读取含中文的大文件尾部符号，且搜索交代覆盖范围。"""
    from evals.complex_fixtures import prepare_project

    dates_large = tmp_path / "dates_large"
    prepare_project(dates_large, "dates", "large")
    monkeypatch.setattr(files_mod, "SANDBOX", dates_large.resolve())

    records_path = dates_large / "records.py"
    assert records_path.stat().st_size > files_mod.MAX_READ_BYTES

    # 1. read_file 按需流式读取第 5000 行之后的尾部符号，无中文乱码
    tail = files_mod.read_file.invoke({"path": "records.py", "offset": 5000, "limit": 30})
    assert "def list_records" in tail
    assert "ROWS = [" in tail
    assert "\ufffd" not in tail
    assert "第 5001-" in tail

    # 2. 超长单行受 MAX_READ_WINDOW_CHARS 有界窗口限制
    huge_line = dates_large / "oneline.txt"
    huge_line.write_text("中" * (files_mod.MAX_READ_WINDOW_CHARS + 5000) + "\nsecond\n", encoding="utf-8")
    bounded = files_mod.read_file.invoke({"path": "oneline.txt", "offset": 0, "limit": 10})
    assert "已截断（达到有界窗口上限" in bounded
    assert len(bounded) <= files_mod.MAX_READ_WINDOW_CHARS + 300

    # 3. search_text 交代扫描文件数与大文件截断路径
    search_out = files_mod.search_text.invoke({"query": "list_records"})
    assert "共扫描" in search_out
    assert "records.py" in search_out
    assert "只搜索了前" in search_out
