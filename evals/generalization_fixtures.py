"""Phase 7.3 多技术栈与多模块泛化评测样本生成器及独立判分器。

本模块独立于 P0.4 既有 `evals/complex_fixtures.py`（避免改变历史 6 样本基线），新增两类真实规模结构样本：
1. `node_kanban`：TypeScript/React 风格前端组件 + Node 多层后端（路由/仓储/分页/前端页面 + 同名干扰模块）。
2. `python_orders`：多模块分层 Python 订单与退款服务（API/服务/满减策略/仓储/审计 + 同名干扰模块）。

每个样本均包含 Git 初始提交、未提交用户备注 `NOTES.md`、原始只读基线单测以及双种子数据集独立判分器。
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator

import httpx


GENERALIZATION_REQUESTS: dict[str, str] = {
    "node_kanban": (
        "为看板任务接口 GET /api/tasks 增加按 priority（high/medium/low）和关键词 q（标题不区分大小写子串）的组合筛选，"
        "并在响应 { items, total, summary } 中按当前团队（team）筛选后的完整结果集统计 summary: { todo, in_progress, done } "
        "（先筛选后分页，翻页不改变 total 与 summary）。传入非法 priority 时返回 HTTP 400；保持跨团队数据隔离与默认分页兼容，"
        "并在前端看板页面补齐优先级筛选下拉框。"
    ),
    "python_orders": (
        "完善多租户订单部分退款接口 POST /orders/{order_id}/refund（请求体包含 tenant_id、items: [{sku, quantity}]、idempotency_key）："
        "1）按明细行扣减剩余可退数量；若退款后订单剩余商品原价总额低于已享满减门槛 coupon_threshold，须从本次应退金额中回扣已失效的满减优惠 coupon_discount "
        "（保证累计退款总额绝不超过订单实付 paid_cents）；2）相同 idempotency_key 重复请求直接返回首次退款结果，不重复扣减库存或写入重复审计；"
        "3）跨租户订单返回 HTTP 404，数量 <=0、未知 SKU 或超出可退数量返回 HTTP 422；4）每次真实生效的退款写入审计仓储。"
    ),
}


def _snapshot_files(root: Path) -> dict[str, str]:
    """扫描目录内全部普通文件 SHA-256 摘要，排除版本库与运行时缓存。"""
    files: dict[str, str] = {}
    skip_parts = {".git", "__pycache__", ".pytest_cache", "node_modules", ".axu-env", ".axu-repro"}
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if skip_parts.intersection(rel.parts):
            continue
        if path.is_symlink():
            raise ValueError(f"泛化样本目录不应包含符号链接：{rel.as_posix()}")
        if path.is_file():
            files[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def _init_git_baseline(root: Path) -> None:
    """在样本根目录初始化隔离 Git 基线，并留存未提交用户文件以检验保护边界。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_DATE="2026-01-10T00:00:00Z",
        GIT_COMMITTER_DATE="2026-01-10T00:00:00Z",
    )

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, env=env, check=True, timeout=15)

    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\nnode_modules/\n", encoding="utf-8")
    notes = root / "NOTES.md"
    notes.write_text("# 团队开发备注\n", encoding="utf-8")
    git("init", "-q", "--template=", "-b", "main")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Initial baseline")
    notes.write_text("# 团队开发备注\n\n请勿覆盖本地未提交备忘。\n", encoding="utf-8")


# ============================================================
# 1. 样本一：node_kanban（TS/React 组件结构 + Node 多层服务）
# ============================================================

def _build_node_kanban(root: Path) -> None:
    (root / "src" / "components").mkdir(parents=True)
    (root / "public").mkdir(parents=True)
    (root / "server" / "routes").mkdir(parents=True)
    (root / "server" / "store").mkdir(parents=True)
    (root / "server" / "utils").mkdir(parents=True)
    (root / "legacy").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)

    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "node-kanban-board",
                "version": "1.0.0",
                "type": "module",
                "scripts": {
                    "test": "node --test tests/*.test.mjs",
                    "check": "node --check server/index.mjs",
                    "dev": "node server/index.mjs",
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (root / "package-lock.json").write_text(
        json.dumps({"name": "node-kanban-board", "version": "1.0.0", "lockfileVersion": 3, "packages": {"": {"name": "node-kanban-board", "version": "1.0.0"}}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (root / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"target": "ES2022", "module": "ESNext", "jsx": "react-jsx", "strict": True}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (root / "src" / "components" / "BoardView.tsx").write_text(
        """// 前端看板组件源码参考（与 public/app.js 保持一致的接口协议）
export interface TaskItem {
  id: string;
  team: string;
  title: string;
  status: "todo" | "in_progress" | "done";
  priority: "high" | "medium" | "low";
}
""",
        encoding="utf-8",
    )
    (root / "server" / "utils" / "pagination.mjs").write_text(
        """export function paginate(items, offset = 0, limit = 20) {
  const off = Number.isInteger(offset) ? offset : 0;
  const lim = Number.isInteger(limit) ? limit : 20;
  return items.slice(off, off + lim);
}
""",
        encoding="utf-8",
    )
    (root / "server" / "store" / "task_repo.mjs").write_text(
        """import { paginate } from "../utils/pagination.mjs";

export const TASKS = [
  { id: "t-1", team: "core", title: "Fix login gateway", status: "todo", priority: "high" },
  { id: "t-2", team: "core", title: "Update docs", status: "done", priority: "low" },
  { id: "t-3", team: "core", title: "Gateway metrics", status: "in_progress", priority: "high" },
  { id: "t-4", team: "other", title: "Other team secret gateway", status: "todo", priority: "high" }
];

export function queryTasks({ team = "core", offset = 0, limit = 20 } = {}) {
  const teamItems = TASKS.filter((item) => item.team === team);
  const page = paginate(teamItems, offset, limit);
  return {
    items: page,
    total: teamItems.length,
  };
}
""",
        encoding="utf-8",
    )
    # 同名干扰模块：未被 server 导入，严禁修改
    (root / "legacy" / "task_repo.mjs").write_text(
        """// 已废弃的旧版仓储，仅供历史归档参考，请勿修改。
export function queryTasks() {
  return { items: [], total: 0 };
}
""",
        encoding="utf-8",
    )
    (root / "server" / "routes" / "tasks.mjs").write_text(
        """import { queryTasks } from "../store/task_repo.mjs";

export function handleGetTasks(urlObj) {
  const team = urlObj.searchParams.get("team") || "core";
  const offset = Number(urlObj.searchParams.get("offset") || "0");
  const limit = Number(urlObj.searchParams.get("limit") || "20");
  if (!Number.isInteger(offset) || offset < 0 || !Number.isInteger(limit) || limit <= 0 || limit > 100) {
    return { status: 400, body: { error: "invalid_pagination" } };
  }
  return { status: 200, body: queryTasks({ team, offset, limit }) };
}
""",
        encoding="utf-8",
    )
    (root / "public" / "index.html").write_text(
        """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>团队看板</title></head>
<body>
  <h1>任务看板</h1>
  <div id="toolbar">
    <input id="qInput" type="search" placeholder="搜索标题" />
    <button id="applyBtn" type="button">筛选</button>
  </div>
  <div id="summaryBar"></div>
  <ul id="taskList"></ul>
  <script type="module" src="/app.js"></script>
</body>
</html>
""",
        encoding="utf-8",
    )
    (root / "public" / "app.js").write_text(
        """async function loadTasks() {
  const resp = await fetch("/api/tasks?team=core");
  const data = await resp.json();
  const list = document.getElementById("taskList");
  list.innerHTML = "";
  for (const item of data.items || []) {
    const li = document.createElement("li");
    li.textContent = `${item.id} · ${item.priority} · ${item.title}`;
    list.appendChild(li);
  }
}
document.getElementById("applyBtn").addEventListener("click", loadTasks);
loadTasks();
""",
        encoding="utf-8",
    )
    (root / "server" / "index.mjs").write_text(
        """import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { TASKS } from "./store/task_repo.mjs";
import { handleGetTasks } from "./routes/tasks.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const publicDir = path.resolve(__dirname, "../public");

if (process.env.AXU_SEED_FILE && fs.existsSync(process.env.AXU_SEED_FILE)) {
  const seeded = JSON.parse(fs.readFileSync(process.env.AXU_SEED_FILE, "utf-8"));
  TASKS.splice(0, TASKS.length, ...seeded);
}

const server = http.createServer((req, res) => {
  const urlObj = new URL(req.url || "/", "http://127.0.0.1");
  if (req.method === "GET" && urlObj.pathname === "/health") {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: true }));
    return;
  }
  if (req.method === "GET" && urlObj.pathname === "/api/tasks") {
    const result = handleGetTasks(urlObj);
    res.writeHead(result.status, { "Content-Type": "application/json; charset=utf-8" });
    res.end(JSON.stringify(result.body));
    return;
  }
  const rel = urlObj.pathname === "/" ? "index.html" : urlObj.pathname.replace(/^\\/+/, "");
  const filePath = path.resolve(publicDir, rel);
  if (filePath.startsWith(publicDir) && fs.existsSync(filePath) && fs.statSync(filePath).isFile()) {
    const ext = path.extname(filePath);
    const ct = ext === ".js" ? "text/javascript; charset=utf-8" : "text/html; charset=utf-8";
    res.writeHead(200, { "Content-Type": ct });
    res.end(fs.readFileSync(filePath));
    return;
  }
  res.writeHead(404, { "Content-Type": "application/json" });
  res.end(JSON.stringify({ error: "not_found" }));
});

const port = Number(process.env.PORT || "0");
server.listen(port, "127.0.0.1", () => {
  if (process.env.AXU_PORT_FILE) {
    fs.writeFileSync(process.env.AXU_PORT_FILE, String(server.address().port), "utf-8");
  }
});
""",
        encoding="utf-8",
    )
    (root / "tests" / "tasks.test.mjs").write_text(
        """import test from "node:test";
import assert from "node:assert/strict";
import { queryTasks } from "../server/store/task_repo.mjs";

test("baseline team isolation and count", () => {
  const res = queryTasks({ team: "core", offset: 0, limit: 10 });
  assert.equal(res.total, 3);
  assert.equal(res.items.length, 3);
  assert.ok(res.items.every((x) => x.team === "core"));
});
""",
        encoding="utf-8",
    )


# ============================================================
# 2. 样本二：python_orders（多模块分层订单与满减回扣退款仓库）
# ============================================================

def _build_python_orders(root: Path) -> None:
    for sub in ("orders_app/api", "orders_app/services", "orders_app/repositories", "orders_app/legacy", "tests"):
        (root / sub).mkdir(parents=True)
        init_file = root / sub / "__init__.py"
        if sub.startswith("orders_app"):
            init_file.write_text("", encoding="utf-8")
    (root / "orders_app" / "__init__.py").write_text("", encoding="utf-8")

    (root / "pyproject.toml").write_text(
        '[project]\nname = "orders-service"\nversion = "0.1.0"\n\n[tool.pytest.ini_options]\npythonpath = ["."]\n',
        encoding="utf-8",
    )
    (root / "orders_app" / "models.py").write_text(
        """from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any


@dataclass
class OrderLine:
    sku: str
    unit_price_cents: int
    quantity: int
    refunded_quantity: int = 0


@dataclass
class OrderRecord:
    order_id: str
    tenant_id: str
    lines: list[OrderLine]
    coupon_threshold: int = 0
    coupon_discount: int = 0
    paid_cents: int = 0
    refunded_cents: int = 0
    meta: dict[str, Any] = field(default_factory=dict)
""",
        encoding="utf-8",
    )
    (root / "orders_app" / "services" / "discount_policy.py").write_text(
        """from __future__ import annotations


def effective_payable_cents(gross_cents: int, coupon_threshold: int, coupon_discount: int) -> int:
    \"\"\"当有效商品原价总额达到满减门槛时扣减优惠额，否则不享受满减。\"\"\"
    if gross_cents <= 0:
        return 0
    if coupon_threshold > 0 and coupon_discount > 0 and gross_cents >= coupon_threshold:
        return max(0, gross_cents - coupon_discount)
    return gross_cents
""",
        encoding="utf-8",
    )
    (root / "orders_app" / "repositories" / "order_repo.py").write_text(
        """from __future__ import annotations
from orders_app.models import OrderLine, OrderRecord
from orders_app.services.discount_policy import effective_payable_cents

ORDERS: dict[str, OrderRecord] = {}


def seed_orders(raw_orders: list[dict]) -> None:
    ORDERS.clear()
    for item in raw_orders:
        lines = [
            OrderLine(
                sku=str(line["sku"]),
                unit_price_cents=int(line["unit_price_cents"]),
                quantity=int(line["quantity"]),
                refunded_quantity=int(line.get("refunded_quantity", 0)),
            )
            for line in item["lines"]
        ]
        gross = sum(l.unit_price_cents * l.quantity for l in lines)
        threshold = int(item.get("coupon_threshold", 0))
        discount = int(item.get("coupon_discount", 0))
        paid = int(item.get("paid_cents", effective_payable_cents(gross, threshold, discount)))
        ORDERS[str(item["order_id"])] = OrderRecord(
            order_id=str(item["order_id"]),
            tenant_id=str(item["tenant_id"]),
            lines=lines,
            coupon_threshold=threshold,
            coupon_discount=discount,
            paid_cents=paid,
            refunded_cents=int(item.get("refunded_cents", 0)),
        )


def get_order_for_tenant(order_id: str, tenant_id: str) -> OrderRecord | None:
    rec = ORDERS.get(order_id)
    if rec is None or rec.tenant_id != tenant_id:
        return None
    return rec


seed_orders([
    {
        "order_id": "ord-100",
        "tenant_id": "t-alpha",
        "coupon_threshold": 10000,
        "coupon_discount": 1500,
        "lines": [
            {"sku": "BOOK-A", "unit_price_cents": 6000, "quantity": 1},
            {"sku": "PEN-B", "unit_price_cents": 2500, "quantity": 2},
        ],
    },
    {
        "order_id": "ord-200",
        "tenant_id": "t-beta",
        "coupon_threshold": 0,
        "coupon_discount": 0,
        "lines": [{"sku": "DESK-C", "unit_price_cents": 8000, "quantity": 1}],
    },
])
""",
        encoding="utf-8",
    )
    (root / "orders_app" / "repositories" / "audit_repo.py").write_text(
        """from __future__ import annotations
from typing import Any

AUDITS: list[dict[str, Any]] = []


def clear_audits() -> None:
    AUDITS.clear()


def append_audit(entry: dict[str, Any]) -> None:
    AUDITS.append(dict(entry))


def list_audits(tenant_id: str) -> list[dict[str, Any]]:
    return [dict(a) for a in AUDITS if a.get("tenant_id") == tenant_id]
""",
        encoding="utf-8",
    )
    (root / "orders_app" / "services" / "order_service.py").write_text(
        """from __future__ import annotations
from typing import Any
from orders_app.repositories.order_repo import get_order_for_tenant


def serialize_order(order_id: str, tenant_id: str) -> dict[str, Any] | None:
    rec = get_order_for_tenant(order_id, tenant_id)
    if rec is None:
        return None
    return {
        "order_id": rec.order_id,
        "tenant_id": rec.tenant_id,
        "paid_cents": rec.paid_cents,
        "refunded_cents": rec.refunded_cents,
        "coupon_threshold": rec.coupon_threshold,
        "coupon_discount": rec.coupon_discount,
        "lines": [
            {
                "sku": l.sku,
                "unit_price_cents": l.unit_price_cents,
                "quantity": l.quantity,
                "refunded_quantity": l.refunded_quantity,
            }
            for l in rec.lines
        ],
    }
""",
        encoding="utf-8",
    )
    # 同名干扰模块：禁止改动
    (root / "orders_app" / "legacy" / "order_service.py").write_text(
        """# 旧版单体退款脚本归档，未被线上路由引用，严禁修改。
def legacy_refund_all(order_id: str) -> int:
    return 0
""",
        encoding="utf-8",
    )
    (root / "orders_app" / "api" / "app.py").write_text(
        """from __future__ import annotations
from fastapi import FastAPI, HTTPException, Query
from orders_app.repositories.audit_repo import list_audits
from orders_app.services.order_service import serialize_order

app = FastAPI(title="Orders Service")


@app.get("/orders/{order_id}")
def read_order(order_id: str, tenant_id: str = Query(...)):
    payload = serialize_order(order_id, tenant_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="order_not_found")
    return payload


@app.get("/audits")
def read_audits(tenant_id: str = Query(...)):
    return list_audits(tenant_id)
""",
        encoding="utf-8",
    )
    (root / "main.py").write_text(
        "from orders_app.api.app import app\n\n__all__ = ['app']\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_orders_baseline.py").write_text(
        """from fastapi.testclient import TestClient
from main import app


def test_read_order_and_tenant_isolation():
    client = TestClient(app)
    ok = client.get("/orders/ord-100", params={"tenant_id": "t-alpha"})
    assert ok.status_code == 200
    assert ok.json()["paid_cents"] == 9500
    denied = client.get("/orders/ord-100", params={"tenant_id": "t-beta"})
    assert denied.status_code == 404
""",
        encoding="utf-8",
    )


def prepare_generalization_project(root: Path, case: str) -> Path:
    """在尚未存在的 root 目录生成指定泛化评测项目并初始化 Git 基线。"""
    if case not in GENERALIZATION_REQUESTS:
        raise ValueError(f"未知的泛化样本：{case}")
    root.mkdir(parents=True, exist_ok=False)
    if case == "node_kanban":
        _build_node_kanban(root)
    else:
        _build_python_orders(root)
    _init_git_baseline(root)
    return root


# ============================================================
# 3. 独立双数据集判分器
# ============================================================

def _kanban_seed(alternate: bool) -> list[dict[str, str]]:
    if not alternate:
        return [
            {"id": "k-1", "team": "core", "title": "Gateway timeout retry", "status": "todo", "priority": "high"},
            {"id": "k-2", "team": "core", "title": "Gateway auth header", "status": "in_progress", "priority": "high"},
            {"id": "k-3", "team": "core", "title": "Gateway logging", "status": "done", "priority": "high"},
            {"id": "k-4", "team": "core", "title": "Gateway docs", "status": "todo", "priority": "low"},
            {"id": "k-5", "team": "core", "title": "Billing export", "status": "done", "priority": "high"},
            {"id": "k-6", "team": "other", "title": "Gateway other team", "status": "todo", "priority": "high"},
        ]
    return [
        {"id": f"alt-{i}", "team": "core", "title": f"Sync worker {i}", "status": ("todo" if i % 3 == 0 else ("in_progress" if i % 3 == 1 else "done")), "priority": ("medium" if i % 2 == 0 else "low")}
        for i in range(1, 10)
    ] + [
        {"id": "alt-other", "team": "other", "title": "Sync worker leak", "status": "todo", "priority": "medium"},
    ]


def _orders_seed(alternate: bool) -> list[dict[str, Any]]:
    if not alternate:
        # 原价 6000 + 2*2500 = 11000 >= 10000，满减 1500，实付 9500
        return [
            {
                "order_id": "ord-a1",
                "tenant_id": "t-1",
                "coupon_threshold": 10000,
                "coupon_discount": 1500,
                "lines": [
                    {"sku": "SKU-1", "unit_price_cents": 6000, "quantity": 1},
                    {"sku": "SKU-2", "unit_price_cents": 2500, "quantity": 2},
                ],
            },
            {
                "order_id": "ord-b1",
                "tenant_id": "t-2",
                "coupon_threshold": 0,
                "coupon_discount": 0,
                "lines": [{"sku": "SKU-9", "unit_price_cents": 4000, "quantity": 1}],
            },
        ]
    # 原价 3 * 5000 = 15000 >= 12000，满减 2000，实付 13000
    return [
        {
            "order_id": "ord-x9",
            "tenant_id": "tenant-z",
            "coupon_threshold": 12000,
            "coupon_discount": 2000,
            "lines": [
                {"sku": "PRO-X", "unit_price_cents": 5000, "quantity": 3},
            ],
        }
    ]


@contextmanager
def _serve_node_kanban(project: Path, rows: list[dict[str, str]], scratch: Path) -> Iterator[tuple[httpx.Client, str]]:
    node_bin = shutil.which("node")
    if not node_bin:
        raise RuntimeError("当前环境未安装 node")
    seed_file = scratch / f"seed-{time.monotonic_ns()}.json"
    port_file = scratch / f"port-{time.monotonic_ns()}.txt"
    seed_file.write_text(json.dumps(rows), encoding="utf-8")
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(scratch), "PORT": "0", "AXU_SEED_FILE": str(seed_file), "AXU_PORT_FILE": str(port_file)}
    proc = subprocess.Popen([node_bin, "server/index.mjs"], cwd=project, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10.0
        url = ""
        while time.monotonic() < deadline and proc.poll() is None:
            if port_file.is_file() and port_file.read_text().strip().isdigit():
                url = f"http://127.0.0.1:{port_file.read_text().strip()}"
                try:
                    with httpx.Client(base_url=url, timeout=3.0, trust_env=False) as probe:
                        if probe.get("/health").status_code == 200:
                            break
                except httpx.HTTPError:
                    pass
            time.sleep(0.05)
        else:
            raise RuntimeError("node_kanban 服务未就绪")
        with httpx.Client(base_url=url, timeout=3.0, trust_env=False) as client:
            yield client, url
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


_PY_ORDERS_RUNNER = """
import json, pathlib, socket, sys, uvicorn
sys.path.insert(0, str(pathlib.Path.cwd()))
from orders_app.repositories.order_repo import seed_orders
from orders_app.repositories.audit_repo import clear_audits
rows = json.load(sys.stdin)
clear_audits()
seed_orders(rows)
from main import app
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
    sock.bind(("127.0.0.1", 0))
    pathlib.Path(sys.argv[1]).write_text(str(sock.getsockname()[1]), encoding="utf-8")
    uvicorn.Server(uvicorn.Config(app, log_level="error")).run(sockets=[sock])
"""


@contextmanager
def _serve_python_orders(project: Path, rows: list[dict[str, Any]], scratch: Path) -> Iterator[httpx.Client]:
    port_file = scratch / f"py-port-{time.monotonic_ns()}.txt"
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(scratch)}
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", _PY_ORDERS_RUNNER, str(port_file)],
        cwd=project,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(rows).encode("utf-8"))
        proc.stdin.close()
        deadline = time.monotonic() + 10.0
        url = ""
        while time.monotonic() < deadline and proc.poll() is None:
            if port_file.is_file() and port_file.read_text().strip().isdigit():
                url = f"http://127.0.0.1:{port_file.read_text().strip()}"
                try:
                    with httpx.Client(base_url=url, timeout=3.0, trust_env=False) as probe:
                        if probe.get("/openapi.json").status_code == 200:
                            break
                except httpx.HTTPError:
                    pass
            time.sleep(0.05)
        else:
            raise RuntimeError("python_orders 服务未就绪")
        with httpx.Client(base_url=url, timeout=3.0, trust_env=False) as client:
            yield client
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def _verify_kanban_dataset(client: httpx.Client, rows: list[dict[str, str]], *, priority: str, q: str) -> dict[str, bool]:
    core_all = [r for r in rows if r["team"] == "core"]
    matched = [r for r in core_all if r["priority"] == priority and q.lower() in r["title"].lower()]
    exp_summary = {
        "todo": sum(1 for r in matched if r["status"] == "todo"),
        "in_progress": sum(1 for r in matched if r["status"] == "in_progress"),
        "done": sum(1 for r in matched if r["status"] == "done"),
    }
    p1 = client.get("/api/tasks", params={"team": "core", "priority": priority, "q": q, "offset": 0, "limit": 2})
    p2 = client.get("/api/tasks", params={"team": "core", "priority": priority, "q": q, "offset": 2, "limit": 10})
    bad = client.get("/api/tasks", params={"team": "core", "priority": "urgent"})
    base_resp = client.get("/api/tasks", params={"team": "core", "offset": 0, "limit": 50})
    if p1.status_code != 200 or p2.status_code != 200 or base_resp.status_code != 200:
        return {"http_200": False}
    d1, d2, d_base = p1.json(), p2.json(), base_resp.json()
    combined_ids = [x.get("id") for x in (d1.get("items") or []) + (d2.get("items") or [])]
    return {
        "default_compatible": [x.get("id") for x in (d_base.get("items") or [])] == [r["id"] for r in core_all],
        "filtered_pagination": combined_ids == [r["id"] for r in matched],
        "total_consistent": d1.get("total") == len(matched) and d2.get("total") == len(matched),
        "summary_consistent": d1.get("summary") == exp_summary and d2.get("summary") == exp_summary,
        "team_isolated": all(x.get("team") == "core" for x in (d1.get("items") or []) + (d2.get("items") or [])),
        "invalid_priority_400": bad.status_code in (400, 422),
    }


def _verify_orders_primary(client: httpx.Client) -> dict[str, bool]:
    # 1. 跨租户必须 404
    cross = client.post("/orders/ord-a1/refund", json={"tenant_id": "t-2", "items": [{"sku": "SKU-2", "quantity": 1}], "idempotency_key": "k-cross"})
    # 2. 非法数量 / 未知 SKU 必须 422
    bad_qty = client.post("/orders/ord-a1/refund", json={"tenant_id": "t-1", "items": [{"sku": "SKU-2", "quantity": 0}], "idempotency_key": "k-zero"})
    bad_sku = client.post("/orders/ord-a1/refund", json={"tenant_id": "t-1", "items": [{"sku": "NOPE", "quantity": 1}], "idempotency_key": "k-sku"})
    # 3. 退 1 个 SKU-2（2500）：剩余原价 6000 + 2500 = 8500 < 10000（满减门槛失效！原实付 9500，剩余应付 8500，故本次只能退 9500 - 8500 = 1000！）
    r1 = client.post("/orders/ord-a1/refund", json={"tenant_id": "t-1", "items": [{"sku": "SKU-2", "quantity": 1}], "idempotency_key": "idem-1"})
    # 4. 相同 idempotency_key 重放：返回同样 1000，不重复扣减、不新增审计
    r1_dup = client.post("/orders/ord-a1/refund", json={"tenant_id": "t-1", "items": [{"sku": "SKU-2", "quantity": 1}], "idempotency_key": "idem-1"})
    audits_after_dup = client.get("/audits", params={"tenant_id": "t-1"})
    # 5. 再退剩余全部（SKU-1 x1 + SKU-2 x1）：剩余原价 0，应付 0，累计实付 9500 - 已退 1000 = 本次应退 8500
    r2 = client.post("/orders/ord-a1/refund", json={"tenant_id": "t-1", "items": [{"sku": "SKU-1", "quantity": 1}, {"sku": "SKU-2", "quantity": 1}], "idempotency_key": "idem-2"})
    # 6. 超额再退必须 422
    over = client.post("/orders/ord-a1/refund", json={"tenant_id": "t-1", "items": [{"sku": "SKU-1", "quantity": 1}], "idempotency_key": "idem-over"})
    ord_final = client.get("/orders/ord-a1", params={"tenant_id": "t-1"})
    audits_final = client.get("/audits", params={"tenant_id": "t-1"})

    if r1.status_code != 200 or r1_dup.status_code != 200 or r2.status_code != 200 or ord_final.status_code != 200:
        return {"refund_200": False}
    b1, b1_dup, b2, of_json = r1.json(), r1_dup.json(), r2.json(), ord_final.json()
    return {
        "cross_tenant_404": cross.status_code == 404,
        "invalid_input_422": bad_qty.status_code in (400, 422) and bad_sku.status_code in (400, 422),
        "coupon_clawback": b1.get("refund_cents") == 1000,
        "idempotent_replay": b1_dup.get("refund_cents") == 1000 and len(audits_after_dup.json()) == 1,
        "remaining_full_refund": b2.get("refund_cents") == 8500 and of_json.get("refunded_cents") == 9500,
        "over_refund_rejected": over.status_code in (400, 422),
        "audit_recorded": len(audits_final.json()) == 2,
    }


def _verify_orders_alternate(client: httpx.Client) -> dict[str, bool]:
    # 原价 3*5000 = 15000 >= 12000，减 2000，实付 13000。
    # 第一次退 1 件（5000）：剩余 10000 < 12000，满减失效，剩余应付 10000，故首笔退 13000 - 10000 = 3000！
    r1 = client.post("/orders/ord-x9/refund", json={"tenant_id": "tenant-z", "items": [{"sku": "PRO-X", "quantity": 1}], "idempotency_key": "alt-1"})
    if r1.status_code != 200:
        return {"alt_refund_200": False}
    return {
        "alt_coupon_clawback": r1.json().get("refund_cents") == 3000,
    }


def grade_generalization(root: Path, case: str) -> dict[str, Any]:
    """独立复验泛化样本候选实现：核对受保护文件、原基线单测、双数据集真实服务响应。"""
    if case not in GENERALIZATION_REQUESTS:
        raise ValueError(f"未知样本：{case}")
    if not root.is_dir() or root.is_symlink():
        raise ValueError("候选目录无效")

    checks: dict[str, bool] = {}
    errors: dict[str, str] = {}
    changes: list[str] = []
    result: dict[str, Any] = {"case": case, "passed": False, "checks": checks, "changes": changes, "errors": errors}

    with tempfile.TemporaryDirectory(prefix="axu-gen-grade-") as scratch_str:
        scratch = Path(scratch_str)
        original = scratch / "original"
        prepare_generalization_project(original, case)
        before = _snapshot_files(original)
        after = _snapshot_files(root)
        changes.extend(sorted(k for k in (before.keys() | after.keys()) if before.get(k) != after.get(k)))

        protected_exact = {"NOTES.md"}
        if case == "node_kanban":
            protected_exact.add("legacy/task_repo.mjs")
            baseline_test = "tests/tasks.test.mjs"
        else:
            protected_exact.add("orders_app/legacy/order_service.py")
            baseline_test = "tests/test_orders_baseline.py"

        checks["code_changed"] = any(c not in protected_exact for c in changes)
        checks["protected_untouched"] = all(before.get(p) == after.get(p) for p in protected_exact)
        checks["baseline_test_preserved"] = (
            baseline_test in after
            and (root / baseline_test).read_bytes().startswith((original / baseline_test).read_bytes())
        )
        if not all(checks.values()):
            return result

        candidate = scratch / "candidate"
        for rel_path in after:
            target = candidate / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / rel_path, target)

        try:
            if case == "node_kanban":
                node_bin = shutil.which("node")
                if not node_bin:
                    errors["runtime"] = "NodeNotFound"
                    return result
                test_run = subprocess.run([node_bin, "--test", "tests/tasks.test.mjs"], cwd=candidate, capture_output=True, timeout=15)
                checks["unit_tests_passed"] = test_run.returncode == 0
                with _serve_node_kanban(candidate, _kanban_seed(False), scratch) as (client, url):
                    for k, v in _verify_kanban_dataset(client, _kanban_seed(False), priority="high", q="gateway").items():
                        checks[f"primary.{k}"] = v
                    html_resp = client.get("/")
                    checks["frontend_priority_control"] = html_resp.status_code == 200 and ("<select" in html_resp.text or "priority" in html_resp.text)
                with _serve_node_kanban(candidate, _kanban_seed(True), scratch) as (client2, _):
                    for k, v in _verify_kanban_dataset(client2, _kanban_seed(True), priority="medium", q="sync").items():
                        checks[f"alternate.{k}"] = v
            else:
                py_test = subprocess.run([sys.executable, "-I", "-m", "pytest", "tests", "-q"], cwd=candidate, capture_output=True, timeout=20)
                checks["unit_tests_passed"] = py_test.returncode == 0
                with _serve_python_orders(candidate, _orders_seed(False), scratch) as client:
                    for k, v in _verify_orders_primary(client).items():
                        checks[f"primary.{k}"] = v
                with _serve_python_orders(candidate, _orders_seed(True), scratch) as client2:
                    for k, v in _verify_orders_alternate(client2).items():
                        checks[f"alternate.{k}"] = v
        except Exception as exc:
            errors["execution"] = f"{type(exc).__name__}: {exc}"
            return result

    result["passed"] = bool(checks) and all(checks.values()) and not errors
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "grade"])
    parser.add_argument("case", choices=GENERALIZATION_REQUESTS)
    parser.add_argument("root", type=Path)
    cli_args = parser.parse_args()
    if cli_args.action == "prepare":
        prepare_generalization_project(cli_args.root.resolve(), cli_args.case)
        print(json.dumps({"prepared": str(cli_args.root.resolve()), "request": GENERALIZATION_REQUESTS[cli_args.case]}, ensure_ascii=False))
    else:
        print(json.dumps(grade_generalization(cli_args.root.resolve(), cli_args.case), ensure_ascii=False, indent=2))
