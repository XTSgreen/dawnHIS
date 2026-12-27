"""Outbox 事件安全映射、PII 清洗与路由规则（组合根内部辅助）。"""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from django.utils import timezone

from apps.diagnostics import facade as diagnostics
from apps.diagnostics.models import CriticalValueDelivery
from apps.emr import facade as emr
from apps.kernel import facade as kernel
from apps.kernel.models import OutboxEvent
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr

MAX_RETRIES = 5
PUBLIC_EVENT_TYPES = frozenset({
    "REGISTRATION_CREATED", "QUEUE_WAITING", "QUEUE_CALLED", "QUEUE_SKIPPED",
    "CONSULT_STARTED", "PHARMACY_CALLED", "MEDICATION_DISPENSED",
})
PHARMACY_EVENTS = frozenset({"PHARMACY_CALLED", "MEDICATION_DISPENSED"})
EVENT_TYPE_MAP = {
    "QueueTicketCreated": "QUEUE_WAITING",
    "QueueCalled": "QUEUE_CALLED",
    "QueueAccepted": "CONSULT_STARTED",
    "QueueSkipped": "QUEUE_SKIPPED",
    "RegistrationBooked": "REGISTRATION_CREATED",
    "MedicationDispensed": "MEDICATION_DISPENSED",
    "CriticalValueIdentified": "CRITICAL_VALUE_CREATED",
    "diagnostics.critical.identified": "CRITICAL_VALUE_CREATED",
    "CriticalValueDelivered": "CRITICAL_VALUE_DELIVERED",
    "diagnostics.critical.deliver": "CRITICAL_VALUE_DELIVERED",
    "CriticalValueEscalated": "CRITICAL_VALUE_ESCALATED",
    "diagnostics.critical.escalate": "CRITICAL_VALUE_ESCALATED",
    "CriticalValueAcknowledged": "CRITICAL_VALUE_ACKED",
    "diagnostics.critical.acked": "CRITICAL_VALUE_ACKED",
    "ReportReleased": "REPORT_RELEASED",
    "diagnostics.report.released": "REPORT_RELEASED",
    "ClinicalNoteDraftSaved": "CLINICAL_NOTE_DRAFT_SAVED",
    "ClinicalNoteSigned": "CLINICAL_NOTE_SIGNED",
    "ClinicalNoteAmended": "CLINICAL_NOTE_AMENDED",
    "OrderDrafted": "ORDER_DRAFTED",
    "OrderVerified": "ORDER_VERIFIED",
    "OrderActivated": "ORDER_ACTIVATED",
    "OrderStopped": "ORDER_STOPPED",
    "OrderDiscontinued": "ORDER_DISCONTINUED",
    "OrderCancelled": "ORDER_CANCELLED",
    "OrderReviewed": "ORDER_REVIEWED",
    "ChargeItemCreated": "CHARGE_CREATED",
    "ChargeSettled": "CHARGE_SETTLED",
    "RefundSettled": "REFUND_SETTLED",
    "SpecimenRequested": "SPECIMEN_REQUESTED",
    "SpecimenCollected": "SPECIMEN_COLLECTED",
    "diagnostics.specimen.collected": "SPECIMEN_COLLECTED",
    "MedicationReturnRequested": "MEDICATION_RETURN_REQUESTED",
    "MedicationReturnReceived": "MEDICATION_RETURN_RECEIVED",
    "security.break_glass.opened": "SECURITY_BREAK_GLASS_OPENED",
}
PUBLIC_STATUS_DEFAULT = {
    "REGISTRATION_CREATED": "WAITING",
    "QUEUE_WAITING": "WAITING",
    "QUEUE_CALLED": "CALLED",
    "QUEUE_SKIPPED": "SKIPPED",
    "CONSULT_STARTED": "CONSULTING",
    "PHARMACY_CALLED": "CALLED",
    "MEDICATION_DISPENSED": "DISPENSED",
}
_FORBIDDEN_KEYS = frozenset({
    "name", "patient_name", "patientname", "mrn", "birth_date", "sex", "gender",
    "phone", "mobile", "tel", "id_card", "idcard", "id_number", "national_id",
    "passport", "address", "home_address", "email", "contact", "diagnosis",
    "diagnoses", "condition", "conditions", "allergy", "allergies", "allergy_detail",
    "chief_complaint", "vitals", "result", "result_json", "report_json",
    "value_snapshot", "content", "content_json", "content_jsonb", "evidence",
    "evidence_json", "opinion", "reason", "reason_text", "photo", "item_name",
    "medication_name", "drug_name", "lab_result", "medical_record_no", "password",
    "hold_token", "lease_token", "lease_token_hash", "token_hash", "device_hash",
    "device_fingerprint",
})
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_IDCARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _mask_name(name: Any) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    if "*" in text:
        return text[:64]
    if len(text) == 1:
        return "*"
    if len(text) == 2:
        return text[0] + "*"
    return text[0] + "*" * (len(text) - 2) + text[-1]


def _is_active_department(code: Any) -> bool:
    text = str(code or "").strip()
    if not text:
        return False
    try:
        return bool(kernel.is_valid_department_code(text))
    except Exception:
        return False


def _map_event_type(topic: str) -> str:
    raw = str(topic or "").strip()
    if not raw:
        return "DOMAIN_EVENT"
    if raw in EVENT_TYPE_MAP:
        return EVENT_TYPE_MAP[raw]
    upper = raw.upper()
    if upper in PUBLIC_EVENT_TYPES or upper in {
        "CRITICAL_VALUE_CREATED", "CRITICAL_VALUE_DELIVERED", "CRITICAL_VALUE_ESCALATED",
        "CRITICAL_VALUE_ACKED", "REPORT_RELEASED",
    }:
        return upper
    if "." in raw:
        return raw.replace(".", "_").upper()[:128]
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", raw).upper()
    return snake[:128]


def _department_from_encounter(encounter_id: Any) -> str:
    if not encounter_id:
        return ""
    try:
        encounter = pr.get_encounter_ref(str(encounter_id))
    except Exception:
        return ""
    code = str((encounter or {}).get("department_code") or "")
    return code if _is_active_department(code) else ""


def _derive_department(row: OutboxEvent, payload: dict[str, Any]) -> str:
    candidate = payload.get("department_code")
    if _is_active_department(candidate):
        return str(candidate)
    enc = payload.get("encounter_id")
    if enc:
        code = _department_from_encounter(enc)
        if code:
            return code
    if payload.get("report_id"):
        try:
            dto = diagnostics.get_lab_report(payload["report_id"])
        except Exception:
            try:
                dto = diagnostics.get_imaging_report(payload["report_id"])
            except Exception:
                dto = None
        if dto:
            code = _department_from_encounter(dto.get("encounter_id"))
            if code:
                return code
    if payload.get("order_id"):
        try:
            order_dto = orders.get_order_for_diagnostics(payload["order_id"])
        except Exception:
            order_dto = None
        if order_dto:
            code = _department_from_encounter(order_dto.get("encounter_id"))
            if code:
                return code
    if payload.get("delivery_id"):
        try:
            delivery = CriticalValueDelivery.objects.filter(
                pk=payload["delivery_id"]
            ).values_list("encounter_id", flat=True).first()
        except Exception:
            delivery = None
        if delivery:
            code = _department_from_encounter(delivery)
            if code:
                return code
    if payload.get("dispense_id"):
        try:
            refs = orders.get_dispense_refs(order_id=payload.get("order_id"), limit=1)
            items = refs.get("items") or []
        except Exception:
            items = []
        if items:
            code = _department_from_encounter(items[0].get("encounter_id"))
            if code:
                return code
    aggregate_id = row.aggregate_id
    aggregate_type = str(row.aggregate_type or "")
    if aggregate_id:
        if aggregate_type == "encounter":
            code = _department_from_encounter(aggregate_id)
            if code:
                return code
        elif aggregate_type == "clinical_order":
            try:
                order_dto = orders.get_order_for_diagnostics(aggregate_id)
            except Exception:
                order_dto = None
            if order_dto:
                code = _department_from_encounter(order_dto.get("encounter_id"))
                if code:
                    return code
        elif aggregate_type == "emr_note":
            try:
                doc = emr.get_clinical_doc_ref(aggregate_id)
            except Exception:
                doc = None
            if doc:
                code = _department_from_encounter(doc.get("encounter_id"))
                if code:
                    return code
        elif aggregate_type in ("lab_report", "imaging_report"):
            try:
                dto = (diagnostics.get_lab_report(aggregate_id)
                       if aggregate_type == "lab_report"
                       else diagnostics.get_imaging_report(aggregate_id))
            except Exception:
                dto = None
            if dto:
                code = _department_from_encounter(dto.get("encounter_id"))
                if code:
                    return code
        elif aggregate_type == "critical_delivery":
            try:
                enc_id = CriticalValueDelivery.objects.filter(
                    pk=aggregate_id
                ).values_list("encounter_id", flat=True).first()
            except Exception:
                enc_id = None
            if enc_id:
                code = _department_from_encounter(enc_id)
                if code:
                    return code
    return ""


def _public_entity_key(event_type: str, payload: dict[str, Any]):
    if event_type in PHARMACY_EVENTS:
        return payload.get("dispense_id")
    return payload.get("ticket_id") or payload.get("registration_id")


def _public_payload(
    row: OutboxEvent, event_type: str, payload: dict[str, Any], dept: str
) -> dict[str, Any]:
    ticket_key = "pickup_no" if event_type in PHARMACY_EVENTS else "ticket_no"
    raw_ticket = (
        payload.get(ticket_key)
        if payload.get(ticket_key) not in (None, "")
        else payload.get("ticket_no")
    )
    if event_type == "REGISTRATION_CREATED" and payload.get("pending_triage"):
        raw_ticket = None
    if raw_ticket in (None, "") and event_type in PHARMACY_EVENTS:
        raw_ticket = payload.get("pickup_no")
    ticket = ""
    if raw_ticket not in (None, "") and not isinstance(raw_ticket, bool):
        ticket = str(raw_ticket).strip()[:16]
    masked_name = ""
    if payload.get("masked_name"):
        masked_name = _mask_name(payload.get("masked_name"))
    elif payload.get("patient_name") or payload.get("name"):
        masked_name = _mask_name(payload.get("patient_name") or payload.get("name"))
    else:
        patient_ref = payload.get("patient_id")
        if not patient_ref and payload.get("encounter_id"):
            try:
                encounter = pr.get_encounter_ref(str(payload["encounter_id"]))
                patient_ref = (encounter or {}).get("patient_id")
            except Exception:
                patient_ref = None
        if patient_ref:
            try:
                display = pr.get_patient_display(str(patient_ref))
                masked_name = _mask_name((display or {}).get("name"))
            except Exception:
                masked_name = ""
    room = (
        payload.get("room_or_window")
        or payload.get("room_code")
        or payload.get("room_id")
        or payload.get("window_code")
        or ""
    )
    status = str(payload.get("status") or PUBLIC_STATUS_DEFAULT.get(event_type, "WAITING")).upper()
    called_at = payload.get("called_at")
    if not called_at:
        called_at = row.created_at.isoformat() if row.created_at else timezone.now().isoformat()
    display_seq = payload.get("display_seq")
    if type(display_seq) is not int or not 0 <= display_seq <= 99999:
        display_seq = int(ticket) if ticket.isdigit() and len(ticket) <= 5 else 0
    return {
        ticket_key: ticket,
        "masked_name": masked_name,
        "department_code": dept,
        "room_or_window": str(room or ""),
        "status": status,
        "called_at": str(called_at),
        "display_seq": display_seq,
    }


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).strip().lower()
            if lowered in _FORBIDDEN_KEYS:
                continue
            if lowered.endswith(("_password", "_token", "_secret", "_token_hash")):
                continue
            if any(tok in lowered for tok in (
                "patient_name", "diagnosis", "allerg", "chief_complaint", "id_card",
                "phone", "mobile", "address", "birth_date", "mrn",
            )):
                continue
            result[str(key)] = _scrub(item)
        return result
    if isinstance(value, (list, tuple, set)):
        return [_scrub(item) for item in value]
    if isinstance(value, str):
        stripped = value.strip()
        if _UUID_RE.match(stripped):
            try:
                UUID(stripped)
                return value
            except ValueError:
                pass
        text = _PHONE_RE.sub("[REDACTED]", value)
        return _IDCARD_RE.sub("[REDACTED]", text)
    return value


def _staff_routing(
    event_type: str, dept: str, payload: dict[str, Any]
) -> dict[str, Any]:
    routing: dict[str, Any] = {
        "department_code": dept or "",
        "target_terminal_types": [],
        "target_roles": [],
        "target_staff_ids": [],
        "priority": "ROUTINE",
    }
    if event_type.startswith("CRITICAL_VALUE_"):
        routing["target_roles"] = [
            "outpatient_doc", "inpatient_doc", "nurse", "pharmacist",
        ]
        target_doctor = payload.get("target_doctor_id") or payload.get("acked_by")
        if target_doctor:
            routing["target_staff_ids"] = [str(target_doctor)]
        routing["priority"] = "STAT"
    elif event_type == "REPORT_RELEASED":
        routing["target_roles"] = [
            "outpatient_doc", "inpatient_doc", "nurse", "technician",
        ]
        routing["priority"] = "URGENT"
    elif event_type.startswith("SECURITY_"):
        routing["target_roles"] = ["sys_admin", "sec_auditor", "ops_director"]
        routing["priority"] = "URGENT"
    elif event_type.startswith("DIAGNOSTICS_SPECIMEN_") or event_type.startswith("SPECIMEN_"):
        routing["target_roles"] = [
            "nurse", "technician", "outpatient_doc", "inpatient_doc",
        ]
    elif event_type.startswith(("CLINICAL_NOTE_", "EMR_")):
        routing["target_roles"] = [
            "outpatient_doc", "inpatient_doc", "nurse", "sec_auditor",
        ]
    elif event_type.startswith(("ORDER_", "MEDICATION_")):
        routing["target_roles"] = [
            "outpatient_doc", "inpatient_doc", "nurse", "pharmacist",
        ]
        if event_type in {
            "ORDER_ACTIVATED", "ORDER_STOPPED", "ORDER_DISCONTINUED",
            "ORDER_CANCELLED", "ORDER_REVIEWED",
        }:
            routing["target_roles"].extend(["front_desk", "technician"])
        if event_type in {"MEDICATION_DISPENSED", "PHARMACY_CALLED"}:
            routing["target_roles"] = ["front_desk", "pharmacist", "technician"]
            routing["target_terminal_types"] = ["PHARMACY_SCREEN", "PHARMACY", "KIOSK"]
    elif event_type.startswith(("CHARGE_", "REFUND_", "SETTLEMENT_", "SHIFT_", "DAILY_CLOSE")):
        routing["target_roles"] = ["front_desk", "ops_director", "sec_auditor"]
        if event_type.startswith(("CHARGE_", "REFUND_", "SETTLEMENT_")):
            routing["target_roles"] = [
                "front_desk", "pharmacist", "technician", "ops_director", "sec_auditor",
            ]
    elif event_type.startswith(("BED_", "PATIENT_DISCHARGED", "ENCOUNTER_")):
        routing["target_roles"] = ["inpatient_doc", "nurse", "ops_director"]
    elif event_type.startswith(("QUEUE_", "REGISTRATION_", "CONSULT_")):
        routing["target_roles"] = [
            "outpatient_doc", "inpatient_doc", "nurse", "front_desk", "ops_director",
        ]
    else:
        routing["target_roles"] = ["sys_admin", "ops_director"]
    return routing



__all__ = [
    "PUBLIC_EVENT_TYPES", "PHARMACY_EVENTS", "_derive_department",
    "_map_event_type", "_public_entity_key", "_public_payload",
    "_scrub", "_staff_routing",
]

