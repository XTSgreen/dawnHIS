"""响应式数据流医技侧系统入口：待采标本物化、停嘱撤回与患者预警摘要。"""

from __future__ import annotations

from uuid import UUID, uuid4

from django.db import transaction

from apps.kernel import facade as kernel
from apps.orders_med import facade as orders

from ..models import CriticalValueDelivery, Specimen
from .common import (
    PHYSICIANS, db_now, digest, error, staff_snapshot, uuid_value,
)
from .specimen_common import binding_audit, cas_specimen, specimen_dto

SYSTEM_UUID = UUID("00000000-0000-0000-0000-000000000000")
ACTIVE_CRITICAL_STATUSES = ("PENDING", "DELIVERED", "ESCALATED")
UNCOLLECTED_STATUSES = ("REQUESTED", "APPLIED")


def request_specimen_for_order(
    order_id,
    patient_id=None,
    encounter_id=None,
    item_codes=None,
    barcode=None,
    idempotency_key="",
) -> dict:
    order_key = uuid_value(order_id, code="ORDER_NOT_FOUND_404", status=404)
    order = orders.get_order_for_diagnostics(str(order_key))
    if order is None:
        error("ORDER_NOT_FOUND_404", "医嘱不存在", 404)
    if order.get("status") != "ACTIVE" or order.get("is_stopped"):
        error("SPEC_ORDER_NOT_ACTIVE", "医嘱未生效或已停嘱", 409,
              {"order_id": str(order_key)})
    pid = str(uuid_value(patient_id)) if patient_id not in (None, "") else str(order["patient_id"])
    eid = str(uuid_value(encounter_id)) if encounter_id not in (None, "") else str(order["encounter_id"])
    if pid != str(order["patient_id"]) or eid != str(order["encounter_id"]):
        error("SPEC_PATIENT_MISMATCH", "患者/就诊与医嘱归属不一致", 409)
    codes = [str(item) for item in (item_codes or []) if str(item).strip()]
    key = str(idempotency_key or f"dataflow:specimen:{order_key}").strip()[:128]
    request_hash = digest(
        ["request_specimen", str(order_key), pid, eid, codes, str(barcode or "")],
        purpose="diag-dataflow-specimen",
    )

    def run():
        with transaction.atomic():
            existing = Specimen.objects.filter(order_id=order_key).order_by(
                "-created_at", "-pk",
            ).first()
            if existing is not None:
                return {**specimen_dto(existing), "replayed": True, "dataflow": True}
            text = str(barcode or f"SPEC-{uuid4().hex[:12].upper()}").strip()
            if not text or len(text) > 128:
                error("INVALID_REQUEST_422", "标本条码无效", 422)
            if Specimen.objects.filter(barcode=text).exists():
                error("SPEC_BARCODE_DUP", "标本条码已存在", 409)
            now = db_now()
            row = Specimen.objects.create(
                barcode=text, order_id=order_key, patient_id=uuid_value(pid),
                encounter_id=uuid_value(eid), status="REQUESTED",
                item_codes=codes, container_type="",
            )
            binding_audit(row, "REQUEST", SYSTEM_UUID, {"order_id": str(order_key)}, now)
            kernel.enqueue_outbox(
                "SpecimenRequested",
                {
                    "specimen_id": str(row.pk), "order_id": str(order_key),
                    "barcode": row.barcode, "status": row.status,
                    "patient_id": str(row.patient_id),
                    "encounter_id": str(row.encounter_id),
                },
                idempotency_key=key,
            )
            return {**specimen_dto(row), "replayed": False, "dataflow": True}

    return kernel.run_idempotent(key, request_hash, run)


def cancel_uncollected_specimens_for_order(
    order_id, reason="ORDER_STOPPED", idempotency_key="",
) -> dict:
    order_key = uuid_value(order_id, code="ORDER_NOT_FOUND_404", status=404)
    key = str(idempotency_key or f"dataflow:cancel-specimen:{order_key}").strip()[:128]
    request_hash = digest(
        ["cancel_uncollected_specimens", str(order_key), str(reason or "")],
        purpose="diag-dataflow-specimen-cancel",
    )

    def run():
        with transaction.atomic():
            rows = list(
                Specimen.objects.select_for_update().filter(
                    order_id=order_key, status__in=UNCOLLECTED_STATUSES,
                ).order_by("pk")
            )
            cancelled_ids = []
            for row in rows:
                cas_specimen(row, guards={"status__in": UNCOLLECTED_STATUSES}, status="CANCELLED")
                binding_audit(row, "CANCEL", SYSTEM_UUID, {"reason": str(reason or "")}, db_now())
                kernel.enqueue_outbox(
                    "SpecimenCancelled",
                    {
                        "specimen_id": str(row.pk), "status": row.status,
                        "version": int(row.version), "reason": str(reason or ""),
                    },
                    idempotency_key=f"{key}:{row.pk}",
                )
                cancelled_ids.append(str(row.pk))
            return {
                "order_id": str(order_key), "cancelled_specimen_ids": cancelled_ids,
                "count": len(cancelled_ids),
            }

    return kernel.run_idempotent(key, request_hash, run)


def get_unacked_criticals(patient_id=None, encounter_id=None, actor=None, limit=20) -> dict:
    role = ""
    if actor is not None:
        try:
            role = str(staff_snapshot(actor).get("role") or "")
        except Exception:
            role = ""
    qs = CriticalValueDelivery.objects.filter(status__in=ACTIVE_CRITICAL_STATUSES)
    if patient_id not in (None, ""):
        qs = qs.filter(patient_id=uuid_value(patient_id))
    if encounter_id not in (None, ""):
        qs = qs.filter(encounter_id=uuid_value(encounter_id))
    total = qs.count()
    rows = list(qs.order_by("-created_at", "-pk")[: max(1, min(int(limit or 20), 100))])
    items = []
    for row in rows:
        snapshot = row.value_snapshot if isinstance(row.value_snapshot, dict) else {}
        severity = str(snapshot.get("severity") or snapshot.get("flag") or "CRITICAL").upper()
        items.append({
            "id": str(row.pk),
            "item_code": row.item_code,
            "severity": severity,
            "status": row.status,
            "can_ack": bool(role in PHYSICIANS and row.status in ("DELIVERED", "ESCALATED")),
        })
    return {"count": total, "items": items}


def specimen_workflow_counts(patient_id=None, encounter_id=None) -> dict:
    qs = Specimen.objects.filter(
        status__in=("REQUESTED", "APPLIED", "COLLECTED", "IN_TRANSIT"),
    )
    if patient_id not in (None, ""):
        qs = qs.filter(patient_id=uuid_value(patient_id))
    if encounter_id not in (None, ""):
        qs = qs.filter(encounter_id=uuid_value(encounter_id))
    return {"pending_specimens": qs.count()}


__all__ = [
    "cancel_uncollected_specimens_for_order",
    "get_unacked_criticals",
    "request_specimen_for_order",
    "specimen_workflow_counts",
]
