"""跨岗位响应式数据流投影器：Outbox 事件幂等物化下游岗位待办。"""

from __future__ import annotations

import logging
from typing import Any

from django.db import transaction

from apps.billing import facade as billing
from apps.diagnostics import facade as diagnostics
from apps.orders_med import facade as orders
from dawn_his.exceptions import DomainError

logger = logging.getLogger(__name__)

ORDER_ACTIVATED_EVENTS = frozenset({"ORDER_ACTIVATED"})
ORDER_STOP_EVENTS = frozenset({
    "ORDER_STOPPED", "ORDER_DISCONTINUED", "ORDER_CANCELLED",
})
MED_ORDER_TYPES = frozenset({"DRUG", "MEDICATION", "MED", "PHARMACY"})
LAB_ORDER_TYPES = frozenset({"LAB", "LABORATORY", "TEST", "检验"})
# 仅幂等/非适用业务冲突允许跳过；锁冲突、临时状态冲突、配置/校验异常等必须回滚重试。
SKIPPABLE_DOMAIN_ERROR_CODES = frozenset({
    "BILL_CATALOG_NOT_FOUND",
    "BILL_DUPLICATE_CHARGE",
    "ORDER_NOT_ACTIVE_409",
    "PLAN_DUPLICATE_409",
    "PLAN_ALREADY_EXECUTED_409",
    "SPEC_ORDER_NOT_ACTIVE",
    "SPEC_BARCODE_DUP",
})


def _is_med_order(order: dict[str, Any]) -> bool:
    text = str(order.get("order_type") or "").strip().upper()
    return text in MED_ORDER_TYPES or text.startswith(("MED", "DRUG"))


def _is_lab_order(order: dict[str, Any]) -> bool:
    text = str(order.get("order_type") or "").strip().upper()
    item = str(order.get("item_code") or order.get("drug_code") or "").strip().upper()
    return text in LAB_ORDER_TYPES or item.startswith(("LAB", "检验"))


def _run_action(name: str, fn, results: dict[str, Any]) -> None:
    try:
        with transaction.atomic():
            results[name] = fn()
    except DomainError as exc:
        results[name] = {"error": f"{type(exc).__name__}: {exc}"[:240]}
        if str(exc.code) in SKIPPABLE_DOMAIN_ERROR_CODES:
            results[name]["skipped"] = True
            logger.warning("dataflow action %s skipped: %s", name, exc)
            return
        logger.warning("dataflow action %s failed; propagating for retry: %s", name, exc)
        raise
    except Exception as exc:
        results[name] = {"error": f"{type(exc).__name__}: {exc}"[:240]}
        logger.warning("dataflow action %s failed; propagating for retry: %s", name, exc)
        raise


def _order_id(row, payload: dict[str, Any]) -> str:
    value = payload.get("order_id")
    if value in (None, "") and str(getattr(row, "aggregate_type", "")) == "clinical_order":
        value = getattr(row, "aggregate_id", None)
    return str(value).strip() if value not in (None, "") else ""


def _materialize_charge(order: dict[str, Any]) -> dict[str, Any]:
    item_code = str(order.get("item_code") or order.get("drug_code") or "").strip()
    if not item_code:
        return {"skipped": True, "reason": "NO_ITEM_CODE"}
    catalog = billing.find_fee_catalog(item_code)
    if catalog is None:
        return {"skipped": True, "reason": "NO_CHARGE_CATALOG"}
    qty = order.get("authorized_qty") or order.get("dose") or "1"
    return billing.ensure_order_draft_charge(
        order["order_id"], encounter_id=order.get("encounter_id"),
        catalog_code=item_code, qty=qty, charge_kind=catalog.get("charge_kind"),
        idempotency_key=f"dataflow:charge:{order['order_id']}",
    )


def _materialize_activated_order(order: dict[str, Any], results: dict[str, Any]) -> None:
    order_id = str(order.get("order_id") or "").strip()
    if not order_id:
        return
    _run_action("charge", lambda: _materialize_charge(order), results)
    if _is_med_order(order):
        _run_action(
            "schedule",
            lambda: orders.ensure_execution_plans_for_order(
                order_id, idempotency_key=f"dataflow:schedule:{order_id}",
            ),
            results,
        )
    if _is_lab_order(order):
        item_code = str(order.get("item_code") or order.get("drug_code") or "").strip()
        _run_action(
            "specimen",
            lambda: diagnostics.request_specimen_for_order(
                order_id, patient_id=order.get("patient_id"),
                encounter_id=order.get("encounter_id"),
                item_codes=[item_code] if item_code else [],
                idempotency_key=f"dataflow:specimen:{order_id}",
            ),
            results,
        )


def _retract_stopped_order(
    order_id: str, reason: str, results: dict[str, Any],
) -> None:
    if not order_id:
        return
    _run_action(
        "void_charge",
        lambda: billing.void_unsettled_charges_for_order(
            order_id, reason=reason,
            idempotency_key=f"dataflow:void-charge:{order_id}",
        ),
        results,
    )
    _run_action(
        "cancel_plans",
        lambda: orders.cancel_open_plans_for_order(
            order_id, reason=reason,
            idempotency_key=f"dataflow:cancel-plans:{order_id}",
        ),
        results,
    )
    _run_action(
        "cancel_specimens",
        lambda: diagnostics.cancel_uncollected_specimens_for_order(
            order_id, reason=reason,
            idempotency_key=f"dataflow:cancel-specimen:{order_id}",
        ),
        results,
    )


def apply_dataflow_event(row, event_type: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """按规范化事件类型幂等展开跨岗位待办；任何子动作异常均被隔离。"""
    data = payload if isinstance(payload, dict) else {}
    if event_type not in ORDER_ACTIVATED_EVENTS and event_type not in ORDER_STOP_EVENTS:
        return {}
    order_id = _order_id(row, data)
    results: dict[str, Any] = {}
    if event_type in ORDER_ACTIVATED_EVENTS:
        order = orders.get_order_dataflow(order_id, lock=True)
        if order is None:
            results["skipped"] = {"reason": "ORDER_NOT_FOUND"}
            return results
        status = str(order.get("status") or "").upper()
        if status != "ACTIVE":
            results["skipped"] = {"reason": f"ORDER_STATUS_{status}"}
            return results
        _materialize_activated_order(order, results)
        return results
    reason = str(
        data.get("reason_code") or data.get("reason") or event_type or "ORDER_STOPPED"
    )
    _retract_stopped_order(order_id, reason, results)
    return results


__all__ = ["apply_dataflow_event"]
