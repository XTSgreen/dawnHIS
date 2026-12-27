"""班次服务公共 DTO、开班与调整单响应工具。"""

from __future__ import annotations

from decimal import Decimal

from django.db import IntegrityError, transaction

from ..models import CashierShift
from .common import (
    ADMIN_ROLES, FINANCE_ROLES, actor_id, db_now, decimal_value, digest, emit_event,
    error, require_roles, uuid_or_none,
)

ZERO = Decimal("0.00")


def shift_dto(row: CashierShift, **extra) -> dict:
    data = {
        "shift_id": str(row.pk),
        "id": str(row.pk),
        "cashier_id": str(row.cashier_id),
        "status": row.status,
        "opening_float": str(row.opening_float),
        "counted_cash": str(row.counted_cash),
        "variance_amount": str(row.variance_amount),
        "variance_reason": row.variance_reason,
        "totals": row.totals or {},
        "channel_totals": row.channel_totals or {},
        "checksum": row.checksum,
        "opened_at": row.opened_at.isoformat() if row.opened_at else None,
        "closed_at": row.closed_at.isoformat() if row.closed_at else None,
        "reconciled_at": row.reconciled_at.isoformat() if row.reconciled_at else None,
        "idempotency_key": row.idempotency_key,
        "version": int(row.version or 0),
    }
    data.update(extra)
    return data


def snapshot_dto(row, **extra) -> dict:
    data = {
        "snapshot_id": str(row.pk),
        "id": str(row.pk),
        "shift_id": str(row.shift_id),
        "business_date": row.business_date.isoformat(),
        "totals": row.totals or {},
        "channel_totals": row.channel_totals or {},
        "checksum": row.checksum,
        "sealed_at": row.sealed_at.isoformat() if row.sealed_at else None,
        "operator_id": str(row.operator_id) if row.operator_id else None,
        "idempotency_key": row.idempotency_key,
        "status": "CLOSED",
    }
    data.update(extra)
    return data


def late_dto(row, **extra) -> dict:
    data = {
        "adjustment_id": str(row.pk),
        "id": str(row.pk),
        "txn_type": row.txn_type,
        "txn_id": row.txn_id,
        "original_period": row.original_period,
        "recognized_period": row.recognized_period,
        "accounting_period": row.accounting_period,
        "late_flag": bool(row.late_flag),
        "original_shift_id": str(row.original_shift_id) if row.original_shift_id else None,
        "shift_id": str(row.shift_id) if row.shift_id else None,
        "amount": str(row.amount),
        "reason_code": row.reason_code,
        "reason": row.reason,
        "idempotency_key": row.idempotency_key,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
    data.update(extra)
    return data


def adjust_dto(row, **extra) -> dict:
    data = {
        "adjustment_id": str(row.pk),
        "id": str(row.pk),
        "shift_id": str(row.shift_id) if row.shift_id else None,
        "accounting_period": row.accounting_period,
        "amount": str(row.amount),
        "reason": row.reason,
        "ref_txn_type": row.ref_txn_type,
        "ref_txn_id": row.ref_txn_id,
        "idempotency_key": row.idempotency_key,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
    data.update(extra)
    return data


def _data(cmd, kwargs):
    if isinstance(cmd, dict):
        merged = dict(cmd)
        merged.update(kwargs)
        return merged
    return dict(kwargs)


def actor_info_role(actor) -> str:
    if actor is None:
        return "system"
    if isinstance(actor, dict):
        return str(actor.get("role") or "")
    return str(getattr(actor, "role", "") or "")


def open_shift(cmd=None, **kwargs) -> dict:
    if isinstance(cmd, str) and "cashier_id" not in kwargs:
        kwargs = {**kwargs, "cashier_id": cmd}
        cmd = None
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    act_id = actor_id(actor)
    cashier_id = uuid_or_none(data.get("cashier_id")) or act_id
    if cashier_id is None:
        error("AUTH_REQUIRED", "缺少收费员身份", 401)
    if act_id is not None and cashier_id != act_id and actor_info_role(actor) not in ADMIN_ROLES:
        error("BILL_SHIFT_SCOPE_DENIED", "不可代他人开班", 403)
    opening_float = decimal_value(
        data.get("opening_float", data.get("opening_balance", 0)), "0.01",
        field="备用金", code="INVALID_REQUEST_422",
    )
    if opening_float < ZERO:
        error("INVALID_REQUEST_422", "备用金不得为负", 422)
    key = str(data.get("idempotency_key") or "").strip() or (
        f"open:{cashier_id}:{db_now().timestamp()}"
    )[:160]
    request_hash = digest({"cashier_id": str(cashier_id),
                           "opening_float": str(opening_float)},
                          purpose="billing-shift-open")
    existing_key = CashierShift.objects.filter(idempotency_key=key).first()
    if existing_key is not None:
        if existing_key.request_hash and existing_key.request_hash != request_hash:
            error("BILL_SHIFT_ALREADY_OPEN", "开班幂等键已用于不同参数", 409)
        return shift_dto(existing_key, replayed=True)
    if CashierShift.objects.filter(cashier_id=cashier_id, status__in=("OPEN", "CLOSING")).exists():
        error("BILL_SHIFT_ALREADY_OPEN", "收费员已有未结班次", 409)
    now = db_now()
    try:
        with transaction.atomic():
            row = CashierShift.objects.create(
                cashier_id=cashier_id, status="OPEN", opening_float=opening_float,
                opened_at=now, idempotency_key=key, request_hash=request_hash,
                version=1, created_at=now, updated_at=now,
            )
            emit_event(
                actor, stream_type="cashier_shift", stream_id=str(row.pk),
                event_type="ShiftOpened",
                payload={"shift_id": str(row.pk), "cashier_id": str(cashier_id),
                         "opening_float": str(opening_float)},
                action="BILLING_SHIFT_OPENED",
                resource_type="cashier_shift", resource_id=str(row.pk),
                detail={"opening_float": str(opening_float)},
            )
            return shift_dto(row)
    except IntegrityError:
        replay = CashierShift.objects.filter(idempotency_key=key).first()
        if replay is not None:
            return shift_dto(replay, replayed=True)
        error("BILL_SHIFT_ALREADY_OPEN", "收费员已有未结班次", 409)
