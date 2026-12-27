"""危急值公共 DTO、危急项解析与角色辅助。"""

from __future__ import annotations

from apps.kernel import facade as kernel
from apps.patient_resource import facade as pr

from ..models import CriticalValueAck, CriticalValueDelivery
from .common import error, require_roles, staff_snapshot, utc_iso, uuid_value

SYSTEM_STAFF = {"id": "system", "username": "diagnostics.critical", "role": "system"}
CRITICAL_FLAGS = {"CRITICAL", "PANIC", "CRITICAL_HIGH", "CRITICAL_LOW", "HIGH", "LOW"}


def delivery_dto(row: CriticalValueDelivery, *, can_ack: bool = False) -> dict:
    return {
        "delivery_id": str(row.pk),
        "id": str(row.pk),
        "report_id": str(row.report_id),
        "report_version": int(row.report_version),
        "item_code": row.item_code,
        "value_snapshot": row.value_snapshot or {},
        "rule_version": row.rule_version,
        "target_doctor_id": str(row.target_doctor_id) if row.target_doctor_id else None,
        "patient_id": str(row.patient_id),
        "encounter_id": str(row.encounter_id),
        "status": row.status,
        "delivered_at": utc_iso(row.delivered_at),
        "acked_at": utc_iso(row.acked_at),
        "acked_by": str(row.acked_by) if row.acked_by else None,
        "escalated_at": utc_iso(row.escalated_at),
        "escalation_level": int(row.escalation_level),
        "version": int(row.version),
        "can_ack": bool(can_ack),
    }


def ack_dto(ack: CriticalValueAck, delivery: CriticalValueDelivery) -> dict:
    return {
        "ack_id": str(ack.pk),
        "delivery_id": str(delivery.pk),
        "acked_by": str(ack.acked_by),
        "credential_method": ack.credential_method,
        "opinion": ack.opinion,
        "acked_at": utc_iso(ack.acked_at),
        "evidence": ack.evidence or {},
        "status": delivery.status,
        "delivery_version": int(delivery.version),
        "can_ack": False,
    }


def actor_staff(actor, roles=None):
    if actor is None:
        return dict(SYSTEM_STAFF)
    staff = staff_snapshot(actor)
    if roles is not None:
        require_roles(staff, roles, code="FORBIDDEN_403")
    return staff


def normalize_items(raw) -> list[dict]:
    items: list[dict] = []
    if isinstance(raw, dict):
        if "item_code" in raw or "code" in raw:
            raw = [raw]
        else:
            raw = [
                {"item_code": str(code), **(value if isinstance(value, dict) else {"value": value})}
                for code, value in raw.items()
            ]
    if not isinstance(raw, list):
        return items
    for entry in raw:
        if isinstance(entry, str):
            entry = {"item_code": entry}
        if not isinstance(entry, dict):
            continue
        code = (entry.get("item_code") or entry.get("code") or entry.get("test_code")
                or entry.get("analyte") or "")
        code = str(code).strip()
        if not code:
            error("INVALID_REQUEST_422", "危急值项缺少 item_code", 422)
        items.append({**entry, "item_code": code})
    return items


def extract_critical_items(result_json: dict, explicit_items=None) -> list[dict]:
    if explicit_items is not None:
        return normalize_items(explicit_items)
    content = result_json if isinstance(result_json, dict) else {}
    direct_flag = str(content.get("flag") or content.get("severity") or "").upper()
    if content.get("item_code") and (
        content.get("critical") or content.get("is_critical")
        or direct_flag in CRITICAL_FLAGS
    ):
        return normalize_items([content])
    for key in ("critical_items", "critical_values", "criticals"):
        if isinstance(content.get(key), list):
            return normalize_items(content.get(key))
    for key in ("items", "observations", "results", "tests", "lab_items"):
        value = content.get(key)
        if not isinstance(value, list):
            continue
        found = []
        for entry in value:
            if not isinstance(entry, dict):
                continue
            flag = str(
                entry.get("flag") or entry.get("severity") or entry.get("abnormal_flag") or ""
            ).upper()
            if (
                bool(entry.get("critical"))
                or bool(entry.get("is_critical"))
                or str(entry.get("level") or "").upper() in ("CRITICAL", "PANIC")
                or flag in CRITICAL_FLAGS
            ):
                found.append(entry)
        if found:
            return normalize_items(found)
    return []


def target_from_encounter(encounter_id):
    try:
        encounter = pr.get_encounter(str(encounter_id))
    except Exception:
        return None
    attending = encounter.get("attending_id")
    return uuid_value(attending) if attending else None


def get_delivery(delivery_id) -> CriticalValueDelivery:
    key = uuid_value(delivery_id, code="CRIT_DELIVERY_NOT_FOUND", status=404)
    row = CriticalValueDelivery.objects.filter(pk=key).first()
    if row is None:
        error("CRIT_DELIVERY_NOT_FOUND", "危急值递送不存在", 404)
    return row
