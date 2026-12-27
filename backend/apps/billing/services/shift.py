"""收费员班次封账、差异守卫与复核服务。"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction

from apps.kernel import facade as kernel

from ..models import (
    CashierShift, ChargeItem, DepositLedger, InsuranceSettlement, RefundTransaction,
    ShiftCloseSnapshot,
)
from .common import (
    ADMIN_ROLES, FINANCE_ROLES, MONEY, actor_id, canonical_json, db_now, decimal_value,
    emit_event, error, local_date, require_roles, uuid_or_none, uuid_value,
)
from .shift_common import (
    ZERO, _data, actor_info_role, open_shift, shift_dto, snapshot_dto,
)


def resolve_open_shift_id(cashier_id):
    if cashier_id is None:
        return None
    row = CashierShift.objects.filter(
        cashier_id=cashier_id, status="OPEN",
    ).order_by("-opened_at").first()
    return row.pk if row is not None else None


def lock_settlement_shift_id(*, actor, explicit_shift_id=None, current_shift_id=None):
    """在结算事务内锁定并复验班次；收费员无开放班次时拒绝无班次销账。"""
    role = actor_info_role(actor)
    act_id = actor_id(actor)
    if explicit_shift_id not in (None, ""):
        shift_id = uuid_or_none(explicit_shift_id)
        if shift_id is None:
            error("INVALID_REQUEST_422", "班次标识无效", 422)
        row = CashierShift.objects.select_for_update().filter(pk=shift_id).first()
        if row is None:
            error("BILL_SHIFT_NOT_FOUND", "班次不存在", 404)
        if row.status != "OPEN":
            error("BILL_SHIFT_NOT_OPEN", "班次不在可入账状态", 409)
        if actor is not None and role not in ADMIN_ROLES and row.cashier_id != act_id:
            error("BILL_SHIFT_SCOPE_DENIED", "不可使用他人班次结算", 403)
        return row.pk
    if current_shift_id not in (None, ""):
        current_id = uuid_or_none(current_shift_id)
        row = CashierShift.objects.select_for_update().filter(pk=current_id).first() if current_id else None
        if row is not None:
            if row.status != "OPEN":
                error("BILL_SHIFT_NOT_OPEN", "班次已封账，禁止结算改数", 409)
            if actor is not None and role not in ADMIN_ROLES and row.cashier_id != act_id:
                error("BILL_SHIFT_SCOPE_DENIED", "不可使用他人班次结算", 403)
            return row.pk
    row = (
        CashierShift.objects.select_for_update().filter(
            cashier_id=act_id, status="OPEN",
        ).order_by("-opened_at").first()
        if act_id is not None else None
    )
    if row is None or row.status != "OPEN":
        if role == "front_desk":
            error("BILL_SHIFT_REQUIRED", "收费员无开放班次，禁止无班次结算", 409)
        return None
    return row.pk


def _shift_totals(shift: CashierShift):
    charges = sum(
        (row.amount for row in ChargeItem.objects.filter(
            shift_id=shift.pk, status__in=("POSTED", "INVOICED", "SETTLED")
        )), ZERO,
    )
    refunds = sum(
        (row.amount for row in RefundTransaction.objects.filter(
            shift_id=shift.pk, status="SUCCESS"
        )), ZERO,
    )
    deposits = sum(
        (row.amount for row in DepositLedger.objects.filter(
            shift_id=shift.pk, direction__in=("CREDIT", "REFUND", "ADJUST")
        )), ZERO,
    )
    debits = sum(
        (row.amount for row in DepositLedger.objects.filter(
            shift_id=shift.pk, direction="DEBIT"
        )), ZERO,
    )
    settled = sum(
        (row.total_amount for row in InsuranceSettlement.objects.filter(
            shift_id=shift.pk, status__in=("ACCEPTED", "RECONCILED")
        )), ZERO,
    )
    totals = {
        "charge_total": str(charges.quantize(MONEY)),
        "refund_total": str(refunds.quantize(MONEY)),
        "deposit_credit_total": str(deposits.quantize(MONEY)),
        "deposit_debit_total": str(debits.quantize(MONEY)),
        "insurance_settled_total": str(settled.quantize(MONEY)),
        "opening_float": str(shift.opening_float.quantize(MONEY)),
    }
    expected_cash = (shift.opening_float + charges - refunds).quantize(MONEY)
    return totals, expected_cash


def close_shift(cmd=None, **kwargs) -> dict:
    if isinstance(cmd, str) and "shift_id" not in kwargs:
        kwargs = {**kwargs, "shift_id": cmd}
        cmd = None
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    shift_id = uuid_or_none(data.get("shift_id"))
    if shift_id is None:
        aid = actor_id(actor)
        row = CashierShift.objects.filter(
            cashier_id=aid, status__in=("OPEN", "CLOSING")
        ).order_by("-opened_at").first() if aid else None
    else:
        row = CashierShift.objects.filter(pk=shift_id).first()
    if row is None:
        error("BILL_SHIFT_NOT_FOUND", "班次不存在或不在授权范围", 404)
    act_id = actor_id(actor)
    if (
        actor is not None and actor_info_role(actor) not in ADMIN_ROLES
        and act_id is not None and row.cashier_id != act_id
    ):
        error("BILL_SHIFT_SCOPE_DENIED", "不可操作他人班次", 403)
    key = str(data.get("idempotency_key") or "").strip()
    if key:
        existing_snap = ShiftCloseSnapshot.objects.filter(idempotency_key=key[:160]).first()
        if existing_snap is not None:
            return snapshot_dto(existing_snap, replayed=True, duplicate_close=True)
    if row.status in ("CLOSED", "RECONCILED"):
        error("BILL_SHIFT_CLOSED", "班次已封账，禁止重开或改数", 409)
    counted_cash = decimal_value(
        data.get("counted_cash", data.get("counted_amount", 0)), "0.01",
        field="盘点现金", code="INVALID_REQUEST_422",
    )
    if counted_cash < ZERO:
        error("INVALID_REQUEST_422", "盘点现金不得为负", 422)
    channel_totals = data.get("channel_totals") or data.get("channels") or {}
    if not isinstance(channel_totals, dict):
        error("INVALID_REQUEST_422", "渠道汇总必须为对象", 422)
    variance_reason = str(
        data.get("variance_reason") or data.get("reason") or data.get("note") or ""
    ).strip()
    now = db_now()
    try:
        with transaction.atomic():
            locked = kernel.lock_one(CashierShift, row.pk)
            if locked.status in ("CLOSED", "RECONCILED"):
                if key:
                    snap = ShiftCloseSnapshot.objects.filter(
                        idempotency_key=key[:160]
                    ).first()
                    if snap is not None:
                        return snapshot_dto(snap, replayed=True, duplicate_close=True)
                error("BILL_SHIFT_CLOSED", "班次已封账，禁止重开或改数", 409)
            if locked.status not in ("OPEN", "CLOSING"):
                error("BILL_SHIFT_NOT_OPEN", "班次不在可封账状态", 409)
            totals, expected_cash = _shift_totals(locked)
            variance = (counted_cash - expected_cash).quantize(MONEY)
            if variance != ZERO and not variance_reason:
                error("BILL_SHIFT_CLOSE_UNBALANCED", "账实差异必须填写差异说明", 409,
                      {"variance_amount": str(variance)})
            closed_at = max(now, locked.opened_at + timedelta(microseconds=1))
            business_date = local_date(locked.opened_at)
            totals = {
                **totals,
                "counted_cash": str(counted_cash.quantize(MONEY)),
                "expected_cash": str(expected_cash),
                "variance_amount": str(variance),
            }
            material = {
                "shift_id": str(locked.pk),
                "business_date": business_date.isoformat(),
                "totals": totals,
                "channel_totals": channel_totals,
                "closed_at": closed_at.isoformat(),
            }
            checksum = hashlib.sha256(
                canonical_json(material).encode("utf-8")
            ).hexdigest()
            snap = ShiftCloseSnapshot.objects.create(
                shift=locked, business_date=business_date, totals=totals,
                channel_totals=channel_totals, checksum=checksum, sealed_at=closed_at,
                operator_id=act_id, idempotency_key=key[:160] if key else None,
            )
            locked.status = "CLOSED"
            locked.closed_at = closed_at
            locked.closed_by = act_id
            locked.counted_cash = counted_cash
            locked.channel_totals = channel_totals
            locked.totals = totals
            locked.variance_amount = variance
            locked.variance_reason = variance_reason
            locked.checksum = checksum
            locked.version = int(locked.version or 0) + 1
            locked.updated_at = closed_at
            locked.save()
            emit_event(
                actor, stream_type="cashier_shift", stream_id=str(locked.pk),
                event_type="ShiftClosed",
                payload={"shift_id": str(locked.pk), "checksum": checksum,
                         "variance_amount": str(variance),
                         "business_date": business_date.isoformat()},
                action="BILLING_SHIFT_CLOSED",
                resource_type="cashier_shift", resource_id=str(locked.pk),
                detail={"checksum": checksum, "variance_amount": str(variance)},
            )
            return snapshot_dto(snap, replayed=False, duplicate_close=False,
                                cashier_id=str(locked.cashier_id),
                                variance_amount=str(variance))
    except IntegrityError:
        snap = ShiftCloseSnapshot.objects.filter(shift_id=row.pk).first()
        if snap is not None:
            return snapshot_dto(snap, replayed=True, duplicate_close=True)
        error("BILL_SHIFT_CLOSED", "班次已封账", 409)


def reconcile_shift(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    shift_id = uuid_value(data.get("shift_id") or data.get("id"),
                          code="BILL_SHIFT_NOT_FOUND", status=404)
    with transaction.atomic():
        row = kernel.lock_one(CashierShift, shift_id)
        if row.status == "RECONCILED":
            return shift_dto(row, replayed=True)
        if row.status != "CLOSED":
            error("BILL_SHIFT_NOT_OPEN", "仅已封账班次可财务复核", 409)
        now = db_now()
        row.status = "RECONCILED"
        row.reconciled_at = now
        row.reconciled_by = actor_id(actor)
        row.version = int(row.version or 0) + 1
        row.updated_at = now
        row.save(update_fields=["status", "reconciled_at", "reconciled_by", "version",
                                "updated_at"])
        snap = ShiftCloseSnapshot.objects.filter(shift_id=row.pk).first()
        emit_event(
            actor, stream_type="cashier_shift", stream_id=str(row.pk),
            event_type="ShiftReconciled",
            payload={"shift_id": str(row.pk), "status": row.status,
                     "checksum": snap.checksum if snap else row.checksum},
            action="BILLING_SHIFT_RECONCILED",
            resource_type="cashier_shift", resource_id=str(row.pk),
            detail={"status": row.status},
        )
        return shift_dto(row)


from .shift_common import late_dto  # noqa: E402
from .shift_late import adjust_shift, attribute_late, record_late_if_needed  # noqa: E402

open = open_shift
close = close_shift
reconcile = reconcile_shift
adjust = adjust_shift
