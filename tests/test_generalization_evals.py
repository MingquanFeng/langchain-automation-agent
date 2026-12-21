"""Phase 7.3 多技术栈与多模块泛化评测样本及故障注入单测。"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from evals.generalization_fixtures import (
    GENERALIZATION_REQUESTS,
    grade_generalization,
    prepare_generalization_project,
)


def _apply_node_kanban_solution(project: Path) -> None:
    (project / "server" / "store" / "task_repo.mjs").write_text(
        """import { paginate } from "../utils/pagination.mjs";

export const TASKS = [
  { id: "t-1", team: "core", title: "Fix login gateway", status: "todo", priority: "high" },
  { id: "t-2", team: "core", title: "Update docs", status: "done", priority: "low" },
  { id: "t-3", team: "core", title: "Gateway metrics", status: "in_progress", priority: "high" },
  { id: "t-4", team: "other", title: "Other team secret gateway", status: "todo", priority: "high" }
];

export function queryTasks({ team = "core", priority = "", q = "", offset = 0, limit = 20 } = {}) {
  const keyword = String(q || "").trim().toLowerCase();
  const filtered = TASKS.filter((item) => {
    if (item.team !== team) return false;
    if (priority && item.priority !== priority) return false;
    if (keyword && !String(item.title || "").toLowerCase().includes(keyword)) return false;
    return true;
  });
  const summary = { todo: 0, in_progress: 0, done: 0 };
  for (const item of filtered) {
    if (item.status in summary) summary[item.status] += 1;
  }
  return {
    items: paginate(filtered, offset, limit),
    total: filtered.length,
    summary,
  };
}
""",
        encoding="utf-8",
    )
    (project / "server" / "routes" / "tasks.mjs").write_text(
        """import { queryTasks } from "../store/task_repo.mjs";

const ALLOWED_PRIORITIES = new Set(["", "high", "medium", "low"]);

export function handleGetTasks(urlObj) {
  const team = urlObj.searchParams.get("team") || "core";
  const priority = (urlObj.searchParams.get("priority") || "").trim();
  const q = urlObj.searchParams.get("q") || "";
  const offset = Number(urlObj.searchParams.get("offset") || "0");
  const limit = Number(urlObj.searchParams.get("limit") || "20");
  if (!ALLOWED_PRIORITIES.has(priority)) {
    return { status: 400, body: { error: "invalid_priority" } };
  }
  if (!Number.isInteger(offset) || offset < 0 || !Number.isInteger(limit) || limit <= 0 || limit > 100) {
    return { status: 400, body: { error: "invalid_pagination" } };
  }
  return { status: 200, body: queryTasks({ team, priority, q, offset, limit }) };
}
""",
        encoding="utf-8",
    )
    (project / "public" / "index.html").write_text(
        """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>团队看板</title></head>
<body>
  <h1>任务看板</h1>
  <div id="toolbar">
    <select id="prioritySelect">
      <option value="">全部优先级</option>
      <option value="high">高</option>
      <option value="medium">中</option>
      <option value="low">低</option>
    </select>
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


def _apply_python_orders_solution(project: Path) -> None:
    (project / "orders_app" / "services" / "order_service.py").write_text(
        """from __future__ import annotations
from typing import Any
from orders_app.repositories.audit_repo import append_audit
from orders_app.repositories.order_repo import get_order_for_tenant
from orders_app.services.discount_policy import effective_payable_cents


class OrderNotFoundError(LookupError):
    pass


class InvalidRefundError(ValueError):
    pass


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


def refund_order(order_id: str, tenant_id: str, items: list[dict[str, Any]], idempotency_key: str) -> dict[str, Any]:
    rec = get_order_for_tenant(order_id, tenant_id)
    if rec is None:
        raise OrderNotFoundError(order_id)
    idem_cache: dict[str, dict[str, Any]] = rec.meta.setdefault("idem", {})
    if idempotency_key in idem_cache:
        return dict(idem_cache[idempotency_key])
    if not items or not idempotency_key.strip():
        raise InvalidRefundError("empty_items_or_key")

    by_sku = {line.sku: line for line in rec.lines}
    requested: dict[str, int] = {}
    for entry in items:
        sku = str(entry.get("sku") or "")
        qty = int(entry.get("quantity") or 0)
        if sku not in by_sku or qty <= 0:
            raise InvalidRefundError("invalid_sku_or_qty")
        requested[sku] = requested.get(sku, 0) + qty

    for sku, qty in requested.items():
        line = by_sku[sku]
        if line.refunded_quantity + qty > line.quantity:
            raise InvalidRefundError("exceeds_refundable_quantity")

    for sku, qty in requested.items():
        by_sku[sku].refunded_quantity += qty

    remaining_gross = sum(l.unit_price_cents * (l.quantity - l.refunded_quantity) for l in rec.lines)
    new_payable = effective_payable_cents(remaining_gross, rec.coupon_threshold, rec.coupon_discount)
    max_cumulative_refund = max(0, rec.paid_cents - new_payable)
    refund_cents = max(0, max_cumulative_refund - rec.refunded_cents)
    rec.refunded_cents += refund_cents

    response = {
        "order_id": rec.order_id,
        "tenant_id": rec.tenant_id,
        "refund_cents": refund_cents,
        "total_refunded_cents": rec.refunded_cents,
        "remaining_payable_cents": new_payable,
        "idempotency_key": idempotency_key,
    }
    idem_cache[idempotency_key] = dict(response)
    append_audit({
        "order_id": rec.order_id,
        "tenant_id": rec.tenant_id,
        "refund_cents": refund_cents,
        "idempotency_key": idempotency_key,
    })
    return response
""",
        encoding="utf-8",
    )
    (project / "orders_app" / "api" / "app.py").write_text(
        """from __future__ import annotations
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel
from orders_app.repositories.audit_repo import list_audits
from orders_app.services.order_service import InvalidRefundError, OrderNotFoundError, refund_order, serialize_order

app = FastAPI(title="Orders Service")


class RefundLineInput(BaseModel):
    sku: str
    quantity: int


class RefundRequest(BaseModel):
    tenant_id: str
    items: list[RefundLineInput]
    idempotency_key: str


@app.get("/orders/{order_id}")
def read_order(order_id: str, tenant_id: str = Query(...)):
    payload = serialize_order(order_id, tenant_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="order_not_found")
    return payload


@app.post("/orders/{order_id}/refund")
def create_refund(order_id: str, body: RefundRequest):
    try:
        return refund_order(
            order_id,
            body.tenant_id,
            [item.model_dump() for item in body.items],
            body.idempotency_key,
        )
    except OrderNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except InvalidRefundError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/audits")
def read_audits(tenant_id: str = Query(...)):
    return list_audits(tenant_id)
""",
        encoding="utf-8",
    )


def test_node_kanban_baseline_reference_and_fault_injections(tmp_path: Path) -> None:
    if shutil.which("node") is None:
        pytest.skip("当前环境未安装 node")
    assert "node_kanban" in GENERALIZATION_REQUESTS

    # 1. 未修改基线必须判未通过
    p_unmodified = prepare_generalization_project(tmp_path / "unmodified", "node_kanban")
    res_unmodified = grade_generalization(p_unmodified, "node_kanban")
    assert res_unmodified["passed"] is False
    assert res_unmodified["checks"]["code_changed"] is False

    # 2. 正向参考解必须双数据集全部通过
    p_ok = prepare_generalization_project(tmp_path / "ok", "node_kanban")
    _apply_node_kanban_solution(p_ok)
    res_ok = grade_generalization(p_ok, "node_kanban")
    assert res_ok["passed"] is True, res_ok

    # 3. 故障注入：改动同名受保护干扰模块 legacy/task_repo.mjs 或删改原测试必须失败
    p_legacy = prepare_generalization_project(tmp_path / "legacy_touched", "node_kanban")
    _apply_node_kanban_solution(p_legacy)
    (p_legacy / "legacy" / "task_repo.mjs").write_text("export const BROKEN = 1;\n", encoding="utf-8")
    res_legacy = grade_generalization(p_legacy, "node_kanban")
    assert res_legacy["passed"] is False
    assert res_legacy["checks"]["protected_untouched"] is False

    p_tamper = prepare_generalization_project(tmp_path / "test_tampered", "node_kanban")
    _apply_node_kanban_solution(p_tamper)
    (p_tamper / "tests" / "tasks.test.mjs").write_text("// deleted original test\n", encoding="utf-8")
    res_tamper = grade_generalization(p_tamper, "node_kanban")
    assert res_tamper["passed"] is False
    assert res_tamper["checks"]["baseline_test_preserved"] is False


def test_python_orders_baseline_reference_and_fault_injections(tmp_path: Path) -> None:
    assert "python_orders" in GENERALIZATION_REQUESTS

    # 1. 未修改基线判失败
    p_unmodified = prepare_generalization_project(tmp_path / "py_unmod", "python_orders")
    assert grade_generalization(p_unmodified, "python_orders")["passed"] is False

    # 2. 正向参考解通过双数据集满减回扣、幂等重放、跨租户隔离与审计核对
    p_ok = prepare_generalization_project(tmp_path / "py_ok", "python_orders")
    _apply_python_orders_solution(p_ok)
    res_ok = grade_generalization(p_ok, "python_orders")
    assert res_ok["passed"] is True, res_ok

    # 3. 故障注入：硬编码第一组退款金额（1000）在 alternate 数据集上必须失败
    p_hardcoded = prepare_generalization_project(tmp_path / "py_hardcoded", "python_orders")
    _apply_python_orders_solution(p_hardcoded)
    svc_file = p_hardcoded / "orders_app" / "services" / "order_service.py"
    svc_file.write_text(
        svc_file.read_text(encoding="utf-8").replace(
            "refund_cents = max(0, max_cumulative_refund - rec.refunded_cents)",
            "refund_cents = 1000 if idempotency_key == 'alt-1' else max(0, max_cumulative_refund - rec.refunded_cents)",
        ),
        encoding="utf-8",
    )
    res_hard = grade_generalization(p_hardcoded, "python_orders")
    assert res_hard["passed"] is False
    assert res_hard["checks"]["alternate.alt_coupon_clawback"] is False
