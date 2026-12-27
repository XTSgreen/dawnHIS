"""排班/床位/队列只读匿名聚合快照，供模块 08 温启动仿真使用。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime

from django.db.models import Sum
from django.utils import timezone

from ..models import (
    ActiveBedOccupancy, Bed, DoctorSchedule, Encounter, QueueTicket, ScheduleSlot,
)

SCHEMA_VERSION = 1


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _aware(value):
    if value is None:
        return timezone.now()
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timezone.is_naive(value):
        return timezone.make_aware(value, timezone.get_default_timezone())
    return value


def snapshot_for_sim(tenant_id=None, *, as_of=None, horizon_min=60, **_kwargs) -> dict:
    """返回不含患者身份信息的最小只读聚合快照与 SHA-256 摘要。

    仅经 patient_resource.facade 暴露给下游；字段全部为资源/队列计数，
    不包含患者姓名、证件号、联系方式或诊断。``captured_at`` 不参与摘要。
    """
    captured_at = _aware(as_of)
    bed_statuses = dict(
        Bed.objects.values_list("status").annotate(total=Sum("id")) if False else []
    )
    status_counts = {}
    for status in ("AVAILABLE", "RESERVED", "OCCUPIED", "CLEANING", "MAINTENANCE", "RETIRED"):
        status_counts[status] = Bed.objects.filter(status=status).count()
    total_beds = Bed.objects.count()
    active_occupancy = ActiveBedOccupancy.objects.count()
    occupied_beds = max(
        status_counts["OCCUPIED"],
        ActiveBedOccupancy.objects.filter(status="OCCUPIED").count(),
    )
    reserved_beds = max(
        status_counts["RESERVED"],
        ActiveBedOccupancy.objects.filter(status="RESERVED").count(),
    )

    schedules = DoctorSchedule.objects.filter(status__in=("PUBLISHED", "CLOSED"))
    open_slots_qs = ScheduleSlot.objects.filter(status="OPEN")
    schedules_state = {
        "published_count": schedules.count(),
        "open_slots": open_slots_qs.count(),
        "total_capacity": int(schedules.aggregate(total=Sum("capacity"))["total"] or 0),
        "used_capacity": int(open_slots_qs.aggregate(total=Sum("used"))["total"] or 0),
        "slot_capacity": int(open_slots_qs.aggregate(total=Sum("capacity"))["total"] or 0),
    }

    queue_counts = {
        key: QueueTicket.objects.filter(status=status).count()
        for key, status in (
            ("waiting", "WAITING"),
            ("called", "CALLED"),
            ("in_consultation", "IN_CONSULTATION"),
        )
    }
    oldest = (
        QueueTicket.objects.filter(status="WAITING").order_by("enqueued_at").values_list("enqueued_at", flat=True).first()
    )
    wait_minutes = 0
    if oldest is not None:
        delta = (captured_at - oldest).total_seconds() / 60.0
        wait_minutes = max(0, int(min(delta, 100000)))
    queue_counts["oldest_wait_minutes"] = wait_minutes

    encounters_state = {
        "active": Encounter.objects.filter(
            status__in=("PLANNED", "ARRIVED", "IN_PROGRESS", "ACTIVE", "REGISTERED", "IN_CONSULTATION")
        ).count(),
    }
    state = {
        "beds": {
            "total": int(total_beds),
            "occupied": int(occupied_beds),
            "reserved": int(reserved_beds),
            "available": int(status_counts["AVAILABLE"]),
            "cleaning": int(status_counts["CLEANING"]),
            "maintenance": int(status_counts["MAINTENANCE"]),
            "active_occupancy": int(active_occupancy),
        },
        "schedules": schedules_state,
        "queue": queue_counts,
        "encounters": encounters_state,
    }
    tenant_text = str(tenant_id) if tenant_id else ""
    base = {
        "schema_version": SCHEMA_VERSION,
        "tenant_id": tenant_text,
        "state": state,
    }
    digest = hashlib.sha256(_canonical(base).encode("utf-8")).hexdigest()
    return {
        "schema_version": SCHEMA_VERSION,
        "source": "patient_resource",
        "tenant_id": tenant_text,
        "captured_at": captured_at.isoformat(),
        "source_version": int(digest[:15], 16),
        "digest": digest,
        "snapshot_digest": digest,
        "beds": state["beds"],
        "schedules": state["schedules"],
        "queue": state["queue"],
        "encounters": state["encounters"],
    }


__all__ = ["snapshot_for_sim"]
