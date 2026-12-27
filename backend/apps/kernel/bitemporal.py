"""双时态状态投影（有效时间 + 知识时间）内部算法。"""

from __future__ import annotations

from datetime import datetime, timezone as dt_timezone

from django.db.models import Q
from django.utils import timezone

from apps.kernel.models import StateBT
from dawn_his.exceptions import DomainError


def utc(value: datetime | None) -> datetime:
    dt = value or timezone.now()
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt.astimezone(dt_timezone.utc)


def _overlaps(old_valid_from, old_valid_to, vf, vt) -> bool:
    if old_valid_to is not None and old_valid_to <= vf:
        return False
    if vt is not None and old_valid_from >= vt:
        return False
    return True


def apply_state_update(state_update, tx_time: datetime, fallback_valid_at):
    vf = utc(state_update.valid_from or fallback_valid_at or tx_time)
    vt = utc(state_update.valid_to) if state_update.valid_to is not None else None
    if vt is not None and vt <= vf:
        raise DomainError("INVALID_VALID_AT", "valid_to 必须晚于 valid_from", 422)
    entity_id = str(state_update.entity_id)
    current = list(
        StateBT.objects.filter(
            entity_type=state_update.entity_type,
            entity_id=entity_id,
            tx_to__isnull=True,
        )
    )
    for old in current:
        if not _overlaps(old.valid_from, old.valid_to, vf, vt):
            continue
        old.tx_to = tx_time
        old.save(update_fields=["tx_to"])
        if old.valid_from < vf:
            StateBT.objects.create(
                entity_type=state_update.entity_type,
                entity_id=entity_id,
                valid_from=old.valid_from,
                valid_to=vf,
                tx_from=tx_time,
                tx_to=None,
                state_json=old.state_json,
            )
        if vt is not None and (old.valid_to is None or old.valid_to > vt):
            StateBT.objects.create(
                entity_type=state_update.entity_type,
                entity_id=entity_id,
                valid_from=vt,
                valid_to=old.valid_to,
                tx_from=tx_time,
                tx_to=None,
                state_json=old.state_json,
            )
    return StateBT.objects.create(
        entity_type=state_update.entity_type,
        entity_id=entity_id,
        valid_from=vf,
        valid_to=vt,
        tx_from=tx_time,
        tx_to=None,
        state_json=state_update.state_json or {},
    )


def query_state_at(
    entity_type: str,
    entity_id: str,
    valid_at: datetime,
    as_of: datetime | None = None,
):
    valid_dt = utc(valid_at)
    as_of_dt = utc(as_of) if as_of is not None else timezone.now()
    qs = StateBT.objects.filter(
        entity_type=entity_type,
        entity_id=str(entity_id),
        valid_from__lte=valid_dt,
        tx_from__lte=as_of_dt,
    ).filter(Q(valid_to__isnull=True) | Q(valid_to__gt=valid_dt)).filter(
        Q(tx_to__isnull=True) | Q(tx_to__gt=as_of_dt)
    )
    return qs.order_by("-tx_from", "-valid_from").first()
