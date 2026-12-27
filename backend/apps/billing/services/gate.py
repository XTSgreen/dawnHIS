"""发药资金闸门：精确匹配目标医嘱药费及退款/冻结事实，严禁无关费用顶替。"""

from __future__ import annotations

from decimal import Decimal

from django.db import transaction
from django.db.models import Q

from apps.orders_med import facade as orders

from ..models import ChargeItem, RefundTransaction
from .common import MONEY, decimal_value, error, uuid_or_none, uuid_value

FROZEN_STATUSES = ("REQUESTED", "SUBMITTED", "UNKNOWN", "RECONCILING")
VALID_CHARGE_STATUSES = ("POSTED", "INVOICED", "SETTLED")


def _lines(value) -> list[dict]:
    if value is None:
        return []
    if isinstance(value, dict):
        if isinstance(value.get("drug_lines"), list):
            return [dict(item) for item in value["drug_lines"] if isinstance(item, dict)]
        if isinstance(value.get("lines"), list):
            return [dict(item) for item in value["lines"] if isinstance(item, dict)]
        return [dict(value)]
    if isinstance(value, (list, tuple)):
        return [dict(item) for item in value if isinstance(item, dict)]
    return []


def _refunds_for(charge: ChargeItem):
    return RefundTransaction.objects.filter(
        Q(charge_item_id=charge.pk) | Q(original_txn_no=str(charge.pk))
    )


def assert_order_dispense_billing_eligible(
    order_id,
    drug_lines=None,
    *,
    actor=None,
    lines=None,
    encounter_id=None,
    **kwargs,
) -> dict:
    """确定性资金闸门：目标药费缺失/无效/已退款/冻结一律 409 拒绝。

    - 只匹配 source_type in (ORDER, ORDER_LINE) 且 source_id 精确等于本医嘱/明细
      且 charge_kind='DRUG' 的费用项；
    - 其他订单、其他药品、其他就诊、其他 kind 的有效费用绝不参与匹配；
    - 已成功退款或存在在途冻结的目标药费直接拒绝；部分退时按本次发药量额校验剩余覆盖。
    """
    if isinstance(order_id, dict):
        data = dict(order_id)
        data.update(kwargs)
        if drug_lines is None:
            drug_lines = data.get("drug_lines") if data.get("drug_lines") is not None else data.get("lines")
        actor = data.get("actor", actor)
        encounter_id = data.get("encounter_id", encounter_id)
        order_id = data.get("order_id")
    order_uuid = uuid_value(order_id, code="BILL_DISPENSE_UNPAID", status=409)
    supplied_lines = _lines(drug_lines if drug_lines is not None else lines)
    if not supplied_lines and "drug_lines" in kwargs:
        supplied_lines = _lines(kwargs.get("drug_lines"))
    dispense_qty = kwargs.get("dispense_qty")
    if not supplied_lines and dispense_qty in (None, ""):
        try:
            dispense_qty = orders.get_order_dispense_remaining_qty(order_uuid)
        except Exception:
            dispense_qty = None
    if not supplied_lines and dispense_qty not in (None, ""):
        supplied_lines = [{"qty": dispense_qty}]
    order_dto = orders.get_order_for_diagnostics(order_uuid)
    order_encounter = None
    if order_dto is not None:
        order_encounter = uuid_or_none(order_dto.get("encounter_id"))
    line_ids = []
    for item in supplied_lines:
        for name in ("order_line_id", "source_line_id", "line_id"):
            value = uuid_or_none(item.get(name))
            if value is not None:
                line_ids.append(value)
                break
    query = Q(source_type="ORDER", source_id=order_uuid)
    if line_ids:
        query = query | Q(source_type="ORDER_LINE", source_id__in=line_ids)
    with transaction.atomic():
        return _evaluate_locked(
            order_uuid=order_uuid, query=query, supplied_lines=supplied_lines,
            order_encounter=order_encounter, encounter_id=encounter_id,
        )


def _evaluate_locked(*, order_uuid, query, supplied_lines, order_encounter, encounter_id):
    """在事务内按主键升序锁费用行与退款行后执行资金闸门校验。"""
    target_qs = ChargeItem.objects.select_for_update().filter(query, charge_kind="DRUG")
    if order_encounter is not None:
        target_qs = target_qs.filter(encounter_id=order_encounter)
    elif encounter_id is not None:
        target_qs = target_qs.filter(encounter_id=uuid_value(encounter_id))
    target_rows = list(target_qs.order_by("id"))
    active_charges = [
        row for row in target_rows
        if row.status in VALID_CHARGE_STATUSES
    ]
    if not active_charges:
        unrelated = False
        if order_encounter or encounter_id:
            enc_filter = order_encounter or uuid_value(encounter_id)
            unrelated = ChargeItem.objects.filter(
                encounter_id=enc_filter, status__in=VALID_CHARGE_STATUSES,
            ).exclude(pk__in=[row.pk for row in target_rows]).exists()
        error(
            "BILL_DISPENSE_UNPAID",
            "目标医嘱药费缺失、已作废或未入账，禁止发药",
            409,
            {"order_id": str(order_uuid), "unrelated_valid_items": bool(unrelated)},
        )

    remaining_amount = Decimal("0.00")
    remaining_qty = Decimal("0.00")
    matched_ids = []
    saw_refund = False
    charge_by_line: dict[str, ChargeItem] = {}
    for charge in active_charges:
        refunds = list(
            _refunds_for(charge).select_for_update().order_by("id")
        )
        frozen = [row for row in refunds if row.status in FROZEN_STATUSES]
        if frozen:
            error(
                "BILL_DISPENSE_BLOCKED_REFUNDED",
                "目标药费处于退款冻结/在途状态，禁止发药",
                409,
                {"charge_item_id": str(charge.pk), "reason": "REFUND_FROZEN",
                 "refund_ids": [str(row.pk) for row in frozen]},
            )
        successes = [row for row in refunds if row.status == "SUCCESS"]
        refunded_amount = sum((Decimal(str(row.amount)) for row in successes), Decimal("0.00"))
        refunded_qty = sum((Decimal(str(row.qty or 0)) for row in successes), Decimal("0.00"))
        if successes:
            saw_refund = True
        if refunded_amount >= charge.amount:
            error(
                "BILL_DISPENSE_BLOCKED_REFUNDED",
                "目标药费已全额退款，禁止发药",
                409,
                {"charge_item_id": str(charge.pk), "reason": "FULL_REFUND",
                 "refunded_amount": str(refunded_amount)},
            )
        if successes:
            error(
                "BILL_DISPENSE_BLOCKED_REFUNDED",
                "目标药费已发生部分退款，禁止发药/放行",
                409,
                {"charge_item_id": str(charge.pk), "reason": "PARTIAL_REFUND",
                 "refunded_amount": str(refunded_amount)},
            )
        remaining_amount += (charge.amount - refunded_amount)
        remaining_qty += (charge.qty - refunded_qty)
        matched_ids.append(str(charge.pk))
        charge_by_line[str(charge.source_id)] = charge
        if charge.source_line_id:
            charge_by_line[str(charge.source_line_id)] = charge

    remaining_amount = remaining_amount.quantize(MONEY)
    remaining_qty = remaining_qty.quantize(Decimal("0.0001"))
    if not supplied_lines:
        error(
            "BILL_DISPENSE_QTY_REQUIRED",
            "发药资金闸门必须校验本次实发数量，禁止因缺少 qty 跳过数量覆盖检查",
            409,
            {"order_id": str(order_uuid)},
        )
    if supplied_lines:
        required_amount = Decimal("0.00")
        required_qty = Decimal("0.00")
        has_amount = False
        has_qty = False
        for item in supplied_lines:
            if item.get("amount") not in (None, ""):
                required_amount += decimal_value(item.get("amount"), "0.01", field="发药金额",
                                                 code="BILL_DISPENSE_AMOUNT_UNCOVERED")
                has_amount = True
            if item.get("qty") not in (None, ""):
                required_qty += decimal_value(item.get("qty"), "0.0001", field="发药数量",
                                              code="BILL_DISPENSE_AMOUNT_UNCOVERED")
                has_qty = True
            if not has_amount and not has_qty:
                # 仅传明细 ID 时按 1 件最小覆盖校验
                required_qty += Decimal("1.0000")
                has_qty = True
        if has_amount and required_amount > remaining_amount:
            if saw_refund:
                error(
                    "BILL_DISPENSE_BLOCKED_REFUNDED",
                    "部分退款后剩余有效金额不足以覆盖本次发药",
                    409,
                    {"required_amount": str(required_amount),
                     "remaining_amount": str(remaining_amount)},
                )
            error(
                "BILL_DISPENSE_AMOUNT_UNCOVERED",
                "有效未退费用金额不足以覆盖本次发药",
                409,
                {"required_amount": str(required_amount),
                 "remaining_amount": str(remaining_amount)},
            )
        if has_qty and required_qty > remaining_qty:
            if saw_refund:
                error(
                    "BILL_DISPENSE_BLOCKED_REFUNDED",
                    "部分退款后剩余有效数量不足以覆盖本次发药",
                    409,
                    {"required_qty": str(required_qty), "remaining_qty": str(remaining_qty)},
                )
            error(
                "BILL_DISPENSE_AMOUNT_UNCOVERED",
                "有效未退费用数量不足以覆盖本次发药",
                409,
                {"required_qty": str(required_qty), "remaining_qty": str(remaining_qty)},
            )
    return {
        "allowed": True,
        "reason": "ALLOW",
        "reason_code": "ALLOW",
        "matched_items": matched_ids,
        "remaining_amount": str(remaining_amount),
        "remaining_qty": str(remaining_qty),
        "encounter_id": str(order_encounter) if order_encounter else None,
        "order_id": str(order_uuid),
    }
