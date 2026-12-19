"""Phase 2 多语言代码理解增强测试。"""

from __future__ import annotations

from pathlib import Path

from agent.tools import code_nav
from agent.tools.files import MAX_READ_BYTES, read_file
from agent.workspace import workspace_scope


def test_find_symbol_across_ts_rust_go_and_python(tmp_path: Path):
    """find_symbol 应通过 tree-sitter 与 AST 精确区分定义与引用。"""
    (tmp_path / "web.ts").write_text(
        "export interface OrderItem { id: string; }\n"
        "export function submitOrder(item: OrderItem): boolean {\n"
        "  return item.id.length > 0;\n"
        "}\n"
        "export const ok = submitOrder({ id: '1' });\n",
        encoding="utf-8",
    )
    (tmp_path / "worker.rs").write_text(
        "pub struct WorkerConfig { pub retries: usize }\n"
        "pub fn run_worker(cfg: &WorkerConfig) -> usize {\n"
        "    cfg.retries\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "svc.go").write_text(
        "package main\n"
        "type TaskRunner struct { Name string }\n"
        "func StartRunner(r TaskRunner) string {\n"
        "    return r.Name\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "calc.py").write_text(
        "def compute_total(x: int) -> int:\n"
        "    return x * 2\n\n"
        "res = compute_total(3)\n",
        encoding="utf-8",
    )

    with workspace_scope(tmp_path):
        ts_res = code_nav.find_symbol.invoke({"name": "submitOrder", "kind": "all"})
        assert "web.ts:L2-L4" in ts_res
        assert "web.ts:L5" in ts_res

        rs_res = code_nav.find_symbol.invoke({"name": "run_worker", "kind": "def"})
        assert "worker.rs:L2-L4" in rs_res

        go_res = code_nav.find_symbol.invoke({"name": "StartRunner", "kind": "def"})
        assert "svc.go:L3-L5" in go_res

        py_res = code_nav.find_symbol.invoke({"name": "compute_total", "kind": "all"})
        assert "calc.py:L1-L2" in py_res
        assert "calc.py:L4" in py_res


def test_tree_sitter_fallback_to_regex_when_unavailable(tmp_path: Path, monkeypatch):
    """tree-sitter 解析不可用时应自动降级到正则大纲与符号提取。"""
    (tmp_path / "app.ts").write_text(
        "export function fallbackFn(x: number) {\n  return x + 1;\n}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(code_nav, "_extract_symbols_tree_sitter", lambda *_args, **_kwargs: None)

    with workspace_scope(tmp_path):
        outline = code_nav.code_outline.invoke({"path": "app.ts"})
        assert "fallbackFn" in outline
        sym_res = code_nav.find_symbol.invoke({"name": "fallbackFn", "kind": "def"})
        assert "app.ts:L1" in sym_res


def test_repo_map_ranks_referenced_files_first_and_respects_budget(tmp_path: Path):
    """repo_map 应按跨文件引用频次排序并严格遵守字符预算。"""
    (tmp_path / "core_service.py").write_text(
        "def shared_helper():\n    return 1\n",
        encoding="utf-8",
    )
    for idx in range(4):
        (tmp_path / f"consumer_{idx}.py").write_text(
            "from core_service import shared_helper\n"
            f"def use_{idx}():\n    return shared_helper()\n",
            encoding="utf-8",
        )
    (tmp_path / "orphan.py").write_text("def unused_fn():\n    pass\n", encoding="utf-8")

    with workspace_scope(tmp_path):
        out = code_nav.repo_map.invoke({"budget_chars": 4000})
        assert "core_service.py" in out
        assert out.index("core_service.py") < out.index("orphan.py")

        tight = code_nav.repo_map.invoke({"budget_chars": 500})
        assert len(tight) <= 520


def test_trace_call_path_follows_vue_react_api_wrapper(tmp_path: Path):
    """trace_call_path 应能穿透 Vue/React 组件相对导入的 API 封装文件关联后端路由。"""
    (tmp_path / "package.json").write_text('{"name": "demo"}', encoding="utf-8")
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "orders.ts").write_text(
        "export async function listOrders() {\n"
        "  return fetch('/api/orders');\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "OrdersView.vue").write_text(
        "<template><div>订单列表</div></template>\n"
        "<script setup lang=\"ts\">\n"
        "import { listOrders } from './api/orders';\n"
        "listOrders();\n"
        "</script>\n",
        encoding="utf-8",
    )
    (tmp_path / "server.py").write_text(
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n\n"
        "@app.get('/api/orders')\n"
        "def get_orders():\n"
        "    return []\n",
        encoding="utf-8",
    )

    with workspace_scope(tmp_path):
        out = code_nav.trace_call_path.invoke({"query": "订单列表"})
        assert "/api/orders" in out
        assert "get_orders" in out


def test_read_file_by_symbol_bypasses_200kb_head_limit(tmp_path: Path):
    """read_file(symbol=...) 应能绕过 200KB 头部截断读取大文件尾部符号。"""
    big_file = tmp_path / "huge_module.ts"
    padding = "// " + ("x" * 95) + "\n"
    repeats = (MAX_READ_BYTES // len(padding)) + 200
    tail = "export function tailTargetFn(val: string): string {\n  return 'TAIL_OK:' + val;\n}\n"
    big_file.write_text((padding * repeats) + tail, encoding="utf-8")
    assert big_file.stat().st_size > MAX_READ_BYTES

    with workspace_scope(tmp_path):
        content = read_file.invoke({"path": "huge_module.ts", "symbol": "tailTargetFn"})
        assert "TAIL_OK:" in content
        assert "tailTargetFn" in content
