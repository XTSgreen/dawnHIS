"""迟到归属与班次调整单服务（不可变只增事实）。"""

from __future__ import annotations

from decimal import Decimal

from django.db import transaction

from ..models import CashierShift, LateAccountingAdjustment, ShiftAdjustment
from .common import (
    FINANCE_ROLES, actor_id, db_now, decimal_value, emit_event, error, local_date,
    require_roles, uuid_or_none,
)
from .shift_common import _data, adjust_dto, late_dto

ZERO = Decimal("0.00")


def record_late_if_needed(
    *, txn_type: str, txn_id, shift_id, amount, reason_code: str,
    actor=None, idempotency_key: str | None = None, accounting_period: str | None = None,
    emit: bool = True,
):
    """交易首次完成/迟到对账落在已封账班次之后：追加显式迟到归属，不改快照。"""
    shift_uuid = uuid_or_none(getattr(shift_id, "pk", shift_id))
    if shift_uuid is None:
        return False, None
    shift = CashierShift.objects.filter(pk=shift_uuid).first()
    if shift is None or shift.status not in ("CLOSED", "RECONCILED"):
        return False, None
    original_period = local_date(shift.opened_at).isoformat()
    recognized = str(accounting_period or local_date(db_now()).isoformat())
    key = str(idempotency_key or "").strip() or (
        f"late:{txn_type}:{txn_id}:{shift.pk}:{reason_code}"
    )[:160]
    existing = LateAccountingAdjustment.objects.filter(idempotency_key=key).first()
    if existing is not None:
        return False, late_dto(existing)
    now = db_now()
    with transaction.atomic():
        row = LateAccountingAdjustment.objects.create(
            txn_type=str(txn_type)[:32], txn_id=str(txn_id)[:128],
            original_period=original_period, recognized_period=recognized,
            accounting_period=recognized, late_flag=True,
            original_shift_id=shift.pk, shift_id=shift.pk,
            amount=decimal_value(amount if amount is not None else 0, "0.01",
                                 field="迟到金额"),
            reason_code=reason_code,
            reason="跨封账首次在途/迟到对账显式归属",
            idempotency_key=key, created_by=actor_id(actor), created_at=now,
        )
        if emit:
            emit_event(
                actor, stream_type="cashier_shift", stream_id=str(shift.pk),
                event_type="LateAttributionRecorded", payload=late_dto(row),
                action="BILLING_LATE_ATTRIBUTION",
                resource_type="late_accounting_adjustment", resource_id=str(row.pk),
                detail={"original_shift_id": str(shift.pk), "reason_code": reason_code},
            )
        return True, late_dto(row)


def attribute_late(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    original_shift_id = uuid_or_none(data.get("original_shift_id") or data.get("shift_id"))
    original_period = str(data.get("original_period") or "").strip()
    if not original_period and original_shift_id is not None:
        shift = CashierShift.objects.filter(pk=original_shift_id).first()
        if shift is not None and shift.opened_at:
            original_period = local_date(shift.opened_at).isoformat()
    recognized = str(
        data.get("recognized_period") or data.get("accounting_period") or ""
    ).strip()
    if not original_period or not recognized:
        error("BILL_LATE_PERIOD_INVALID", "迟到归属必须显式填写原账期与归属账期", 422)
    reason_code = str(
        data.get("reason_code") or data.get("reason_type") or "FIRST_INFLIGHT_CROSS_CLOSE"
    ).strip().upper()
    if reason_code not in (
        "FIRST_INFLIGHT_CROSS_CLOSE", "LATE_RECONCILIATION", "CHANNEL_LATE_CALLBACK",
    ):
        error("BILL_LATE_PERIOD_INVALID", "不支持的迟到归属原因", 422)
    txn_type = str(data.get("txn_type") or "REFUND").strip().upper()[:32]
    txn_id = str(
        data.get("txn_id") or data.get("original_txn_id")
        or data.get("transaction_id") or ""
    ).strip()
    if not txn_id:
        error("BILL_LATE_ATTRIBUTION_REQUIRED", "缺少原交易标识", 409)
    key = str(data.get("idempotency_key") or "").strip() or (
        f"late:{txn_type}:{txn_id}:{original_shift_id or 'none'}:{reason_code}"
    )[:160]
    amount = decimal_value(data.get("amount", 0), "0.01", field="迟到调整金额")
    existing = LateAccountingAdjustment.objects.filter(idempotency_key=key).first()
    if existing is not None:
        return late_dto(existing, replayed=True)
    now = db_now()
    with transaction.atomic():
        row = LateAccountingAdjustment.objects.create(
            txn_type=txn_type, txn_id=txn_id[:128],
            original_period=original_period[:64], recognized_period=recognized[:64],
            accounting_period=recognized[:64], late_flag=True,
            original_shift_id=original_shift_id, shift_id=original_shift_id,
            amount=amount, reason_code=reason_code,
            reason=str(data.get("reason") or "显式迟到归属"),
            idempotency_key=key, created_by=actor_id(actor), created_at=now,
        )
        emit_event(
            actor, stream_type="cashier_shift", stream_id=str(original_shift_id or row.pk),
            event_type="LateAttributionRecorded", payload=late_dto(row),
            action="BILLING_LATE_ATTRIBUTION",
            resource_type="late_accounting_adjustment", resource_id=str(row.pk),
            detail={"original_period": original_period,
                    "recognized_period": recognized, "late_flag": True},
        )
        return late_dto(row)


def adjust_shift(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    reason = str(data.get("reason") or "").strip()
    if not reason:
        error("BILL_ADJUST_REASON_REQUIRED", "调整单必须填写原因", 422)
    amount = decimal_value(data.get("amount"), "0.01", field="调整金额",
                           nonzero=True, code="INVALID_REQUEST_422")
    period = str(data.get("accounting_period") or local_date(db_now()).isoformat()).strip()
    if not period:
        error("BILL_LATE_PERIOD_INVALID", "调整账期非法", 422)
    shift_id = uuid_or_none(data.get("shift_id"))
    key = str(data.get("idempotency_key") or "").strip() or (
        f"adj:{shift_id or 'none'}:{period}:{db_now().timestamp()}"
    )[:160]
    existing = ShiftAdjustment.objects.filter(idempotency_key=key).first()
    if existing is not None:
        return adjust_dto(existing, replayed=True)
    with transaction.atomic():
        row = ShiftAdjustment.objects.create(
            shift_id=shift_id, accounting_period=period[:64], amount=amount,
            reason=reason,
            ref_txn_type=str(data.get("ref_txn_type") or "")[:32],
            ref_txn_id=str(data.get("ref_txn_id") or "")[:128],
            idempotency_key=key, created_by=actor_id(actor), created_at=db_now(),
        )
        emit_event(
            actor, stream_type="cashier_shift", stream_id=str(shift_id or row.pk),
            event_type="AdjustmentPosted", payload=adjust_dto(row),
            action="BILLING_SHIFT_ADJUSTMENT",
            resource_type="shift_adjustment", resource_id=str(row.pk),
            detail={"amount": str(amount), "reason": reason},
        )
        return adjust_dto(row)
