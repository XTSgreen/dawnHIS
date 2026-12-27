"""不可变日结快照封存服务。"""

from __future__ import annotations

import hashlib
from datetime import date, datetime

from django.db import IntegrityError, transaction

from ..models import (
    CashierShift, DailyCloseSnapshot, LateAccountingAdjustment, ShiftCloseSnapshot,
)
from .common import (
    FINANCE_ROLES, canonical_json, db_now, emit_event, error, local_date,
    require_roles, text_value,
)


def daily_dto(row: DailyCloseSnapshot, **extra) -> dict:
    data = {
        "snapshot_id": str(row.pk),
        "id": str(row.pk),
        "institution_id": row.institution_id,
        "business_date": row.business_date.isoformat(),
        "snapshot": row.snapshot or {},
        "checksum": row.checksum,
        "sealed_at": row.sealed_at.isoformat() if row.sealed_at else None,
        "created_by": str(row.created_by) if row.created_by else None,
    }
    data.update(extra)
    return data


def _parse_date(value) -> date:
    if value is None or value == "":
        return local_date(db_now())
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        error("INVALID_REQUEST_422", "业务日期格式无效", 422)


def _data(cmd, kwargs):
    if isinstance(cmd, str) and "business_date" not in kwargs:
        merged = dict(kwargs)
        merged["business_date"] = cmd
        return merged
    if isinstance(cmd, dict):
        merged = dict(cmd)
        merged.update(kwargs)
        return merged
    return dict(kwargs)


def seal_daily_close(cmd=None, institution_id: str = "DEFAULT", **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    business_date = _parse_date(data.get("business_date"))
    institution = text_value(
        data.get("institution_id") or institution_id or "DEFAULT",
        field="机构标识", max_length=64, code="INVALID_REQUEST_422",
    )
    existing = DailyCloseSnapshot.objects.filter(business_date=business_date).first()
    if existing is not None:
        return daily_dto(existing, replayed=True)
    snapshots = list(
        ShiftCloseSnapshot.objects.filter(business_date=business_date)
        .order_by("shift_id")
    )
    late_rows = list(
        LateAccountingAdjustment.objects.filter(
            recognized_period=business_date.isoformat()
        ).order_by("id")
    )
    shift_items = [
        {
            "shift_id": str(row.shift_id),
            "checksum": row.checksum,
            "totals": row.totals or {},
            "channel_totals": row.channel_totals or {},
            "sealed_at": row.sealed_at.isoformat() if row.sealed_at else None,
        }
        for row in snapshots
    ]
    late_items = [
        {
            "adjustment_id": str(row.pk),
            "txn_type": row.txn_type,
            "txn_id": row.txn_id,
            "original_period": row.original_period,
            "recognized_period": row.recognized_period,
            "amount": str(row.amount),
            "late_flag": bool(row.late_flag),
            "reason_code": row.reason_code,
        }
        for row in late_rows
    ]
    totals = {"shift_count": len(shift_items), "late_count": len(late_items)}
    snapshot = {
        "institution_id": institution,
        "business_date": business_date.isoformat(),
        "shifts": shift_items,
        "late_adjustments": late_items,
        "totals": totals,
    }
    extra_snapshot = data.get("snapshot")
    if isinstance(extra_snapshot, dict):
        snapshot["extra"] = extra_snapshot
    checksum = hashlib.sha256(canonical_json(snapshot).encode("utf-8")).hexdigest()
    now = db_now()
    try:
        with transaction.atomic():
            row = DailyCloseSnapshot.objects.create(
                institution_id=institution,
                business_date=business_date,
                snapshot=snapshot,
                checksum=checksum,
                sealed_at=now,
                created_by=(
                    actor.get("id") if isinstance(actor, dict)
                    else (getattr(actor, "pk", None) if actor is not None else None)
                ),
                version=1,
                created_at=now,
            )
            emit_event(
                actor, stream_type="daily_close", stream_id=str(row.pk),
                event_type="DailyCloseSealed",
                payload={"snapshot_id": str(row.pk), "business_date": business_date.isoformat(),
                         "checksum": checksum, "institution_id": institution},
                action="BILLING_DAILY_CLOSE_SEALED",
                resource_type="daily_close_snapshot", resource_id=str(row.pk),
                detail={"business_date": business_date.isoformat(), "checksum": checksum},
            )
            return daily_dto(row, replayed=False)
    except IntegrityError:
        again = DailyCloseSnapshot.objects.filter(business_date=business_date).first()
        if again is not None:
            return daily_dto(again, replayed=True)
        raise


def get_daily_close(business_date=None, *, actor=None) -> dict:
    if actor is not None:
        require_roles(actor, FINANCE_ROLES | {"sec_auditor"})
    day = _parse_date(business_date)
    row = DailyCloseSnapshot.objects.filter(business_date=day).first()
    if row is None:
        error("NOT_FOUND_404", "日结快照不存在", 404)
    return daily_dto(row)


def list_daily_closes(*, limit: int = 100, actor=None) -> dict:
    if actor is not None:
        require_roles(actor, FINANCE_ROLES | {"sec_auditor"})
    rows = list(DailyCloseSnapshot.objects.order_by("-business_date")[: max(1, min(int(limit), 200))])
    return {"count": len(rows), "items": [daily_dto(row) for row in rows]}


seal = seal_daily_close
