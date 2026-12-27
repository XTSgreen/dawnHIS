"""医嘱只读 DTO 查询，供下游模块经 facade 读取，不暴露 ORM 模型。"""

from __future__ import annotations

from uuid import UUID

from ..models import ClinicalOrder, OrderDiscontinue


def _uuid_or_none(value):
    if value is None or value == "":
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _stop_version(order_id) -> int:
    record = OrderDiscontinue.objects.filter(order_id=order_id).only("version").first()
    return int(record.version) if record is not None else 0


def order_dto_for_diagnostics(order: ClinicalOrder) -> dict:
    stop_version = _stop_version(order.pk)
    return {
        "order_id": str(order.pk),
        "order_no": order.order_no,
        "patient_id": str(order.patient_id),
        "encounter_id": str(order.encounter_id),
        "status": order.status,
        "version": int(order.version),
        "stop_version": stop_version,
        "is_active": order.status == "ACTIVE",
        "is_stopped": order.status == "DISCONTINUED" or stop_version > 0,
        "discontinued_at": (
            order.discontinued_at.isoformat() if order.discontinued_at else None
        ),
        "order_type": order.order_type,
        "drug_code": order.drug_code,
        "ordered_at": order.created_at.isoformat() if order.created_at else None,
    }


def get_order_for_diagnostics(order_id) -> dict | None:
    key = _uuid_or_none(order_id)
    if key is None:
        return None
    order = ClinicalOrder.objects.filter(pk=key).first()
    return order_dto_for_diagnostics(order) if order is not None else None


def find_orders_by_order_no(order_no) -> list[dict]:
    text = str(order_no or "").strip()
    if not text:
        return []
    rows = ClinicalOrder.objects.filter(order_no=text).order_by("created_at")[:50]
    return [order_dto_for_diagnostics(row) for row in rows]


def list_orders_for_diagnostics(
    *,
    patient_id=None,
    encounter_id=None,
    order_no=None,
    status=None,
    limit: int = 100,
) -> list[dict]:
    qs = ClinicalOrder.objects.all()
    patient_key = _uuid_or_none(patient_id)
    encounter_key = _uuid_or_none(encounter_id)
    if patient_id not in (None, ""):
        if patient_key is None:
            return []
        qs = qs.filter(patient_id=patient_key)
    if encounter_id not in (None, ""):
        if encounter_key is None:
            return []
        qs = qs.filter(encounter_id=encounter_key)
    if order_no:
        qs = qs.filter(order_no=str(order_no).strip())
    if status:
        qs = qs.filter(status=str(status).strip().upper())
    rows = qs.order_by("-created_at")[: max(0, min(int(limit), 200))]
    return [order_dto_for_diagnostics(row) for row in rows]
