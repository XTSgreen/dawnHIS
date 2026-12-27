"""模块 09 桥接：医嘱/药事/给药只读 DTO 与受控 FHIR/HL7 写命令。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.patient_resource import facade as pr

from ..models import (
    ClinicalOrder, DrugCatalog, MedicationAdministration, OrderExecutionPlan,
    PatientAllergy, PharmacyDispense,
)
from .common import CLINICAL, error, jsonable, utc_iso

__all__ = [
    "get_allergy_refs", "get_dispense_refs", "get_mar_refs", "get_medication_refs",
    "get_order_by_external_no", "get_order_ref", "mark_late_result_after_stop",
    "search_orders_dto", "submit_external_order", "submit_fhir_command",
]


def _uuid(value):
    if value in (None, ""):
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _order_dto(row):
    return {
        "order_id": str(row.pk), "id": str(row.pk), "order_no": row.order_no,
        "patient_id": str(row.patient_id), "encounter_id": str(row.encounter_id),
        "order_type": row.order_type, "drug_code": row.drug_code,
        "medication_code": row.drug_code, "dose": str(row.dose),
        "dose_unit": row.dose_unit, "route": row.route, "freq_code": row.freq_code,
        "status": row.status, "review_status": row.review_status,
        "version": int(row.version), "created_by": str(row.created_by),
        "created_at": utc_iso(row.created_at), "updated_at": utc_iso(row.updated_at),
        "start_at": utc_iso(row.start_at), "end_at": utc_iso(row.end_at),
        "discontinued_at": utc_iso(row.discontinued_at),
        "indication_codes": list(row.indication_codes or []),
        "is_stopped": row.status in ("DISCONTINUED", "CANCELLED"),
        "is_active": row.status == "ACTIVE",
    }


def get_order_ref(order_id):
    key = _uuid(order_id)
    if key is None:
        return None
    row = ClinicalOrder.objects.filter(pk=key).first()
    return _order_dto(row) if row is not None else None


def get_order_by_external_no(order_no, encounter_id=None):
    text = str(order_no or "").strip()
    if not text:
        return None
    qs = ClinicalOrder.objects.filter(order_no=text)
    if encounter_id not in (None, ""):
        key = _uuid(encounter_id)
        if key:
            qs = qs.filter(encounter_id=key)
    row = qs.order_by("-created_at").first()
    return _order_dto(row) if row is not None else None


def search_orders_dto(
    *, patient_id=None, encounter_id=None, order_id=None, order_no=None,
    status=None, order_type=None, drug_code=None, start=None, end=None,
    limit=100, offset=0,
):
    qs = ClinicalOrder.objects.all()
    if patient_id not in (None, ""):
        key = _uuid(patient_id)
        qs = qs.filter(patient_id=key) if key else qs.none()
    if encounter_id not in (None, ""):
        key = _uuid(encounter_id)
        qs = qs.filter(encounter_id=key) if key else qs.none()
    if order_id not in (None, ""):
        key = _uuid(order_id)
        qs = qs.filter(pk=key) if key else qs.none()
    if order_no:
        qs = qs.filter(order_no=str(order_no).strip())
    if status:
        values = status if isinstance(status, (list, tuple)) else [status]
        qs = qs.filter(status__in=[str(x).upper() for x in values])
    if order_type:
        qs = qs.filter(order_type=str(order_type).upper())
    if drug_code:
        qs = qs.filter(drug_code=str(drug_code))
    rows = list(qs.order_by("-created_at"))
    rows = [r for r in rows if _in_window(r.created_at, start, end)]
    offset = max(0, int(offset or 0))
    limit = max(0, min(int(limit or 100), 200))
    items = [_order_dto(row) for row in rows[offset:offset + limit]]
    return {"count": len(rows), "total": len(rows), "items": items}


def get_medication_refs(patient_id=None, encounter_id=None, status=None, limit=100, offset=0):
    result = search_orders_dto(
        patient_id=patient_id, encounter_id=encounter_id, status=status,
        order_type="DRUG", limit=limit, offset=offset,
    )
    return result


def get_dispense_refs(patient_id=None, encounter_id=None, order_id=None, limit=100):
    qs = PharmacyDispense.objects.all()
    if patient_id not in (None, ""):
        key = _uuid(patient_id)
        qs = qs.filter(patient_id=key) if key else qs.none()
    if encounter_id not in (None, ""):
        key = _uuid(encounter_id)
        qs = qs.filter(encounter_id=key) if key else qs.none()
    if order_id not in (None, ""):
        key = _uuid(order_id)
        qs = qs.filter(order_id=key) if key else qs.none()
    rows = list(qs.order_by("-created_at")[:max(0, min(int(limit or 100), 200))])
    return {
        "count": len(rows), "total": len(rows),
        "items": [{
            "dispense_id": str(r.pk), "id": str(r.pk), "dispense_no": r.dispense_no,
            "order_id": str(r.order_id), "patient_id": str(r.patient_id),
            "encounter_id": str(r.encounter_id), "warehouse_id": r.warehouse_id,
            "status": r.status, "version": int(r.version),
            "created_at": utc_iso(r.created_at), "updated_at": utc_iso(r.updated_at),
        } for r in rows],
    }


def get_mar_refs(patient_id=None, encounter_id=None, order_id=None, limit=100):
    qs = MedicationAdministration.objects.all()
    if patient_id not in (None, ""):
        key = _uuid(patient_id)
        qs = qs.filter(patient_id=key) if key else qs.none()
    if encounter_id not in (None, ""):
        key = _uuid(encounter_id)
        qs = qs.filter(encounter_id=key) if key else qs.none()
    if order_id not in (None, ""):
        key = _uuid(order_id)
        qs = qs.filter(order_id=key) if key else qs.none()
    rows = list(qs.order_by("-administered_at")[:max(0, min(int(limit or 100), 200))])
    return {
        "count": len(rows), "total": len(rows),
        "items": [{
            "mar_id": str(r.pk), "id": str(r.pk), "order_id": str(r.order_id),
            "plan_id": str(r.plan_id), "admin_seq": int(r.admin_seq),
            "patient_id": str(r.patient_id), "encounter_id": str(r.encounter_id),
            "drug_code": r.drug_code, "dose_given": str(r.dose_given),
            "route": r.route, "administered_at": utc_iso(r.administered_at),
            "status": r.status, "version": int(r.version),
            "created_at": utc_iso(r.created_at),
        } for r in rows],
    }


def get_allergy_refs(patient_id=None, limit=100, actor=None):
    if actor is not None:
        from .common import staff_snapshot
        staff = staff_snapshot(actor)
        if staff["role"] not in CLINICAL | {"pharmacist", "sys_admin", "ops_director", "sec_auditor"}:
            error("FORBIDDEN_403", "无权查看过敏记录", 403)
    qs = PatientAllergy.objects.filter(status="ACTIVE")
    if patient_id not in (None, ""):
        key = _uuid(patient_id)
        qs = qs.filter(patient_id=key) if key else qs.none()
    rows = list(qs.order_by("allergen_code")[:max(0, min(int(limit or 100), 200))])
    return [{
        "allergy_id": str(r.pk), "id": str(r.pk), "patient_id": str(r.patient_id),
        "code": r.allergen_code, "display": r.allergen_name or r.allergen_code,
        "reaction": r.reaction, "severity": r.severity, "status": r.status,
        "version": int(r.version), "created_at": utc_iso(r.created_at),
    } for r in rows]


def submit_external_order(command=None, **kwargs):
    data = dict(command) if isinstance(command, dict) else {}
    data.update(kwargs)
    encounter_id = _uuid(data.get("encounter_id"))
    if encounter_id is None:
        raise _domain("HL7_MAPPING_INVALID", "缺少就诊标识", 422)
    try:
        encounter = pr.get_encounter(str(encounter_id))
    except Exception as exc:
        raise _domain("HL7_DEPENDENCY_UNAVAILABLE", "就诊信息暂不可用", 503) from exc
    patient_id = _uuid(data.get("patient_id") or encounter.get("patient_id"))
    if patient_id is None or str(patient_id) != str(encounter.get("patient_id")):
        raise _domain("HL7_PATIENT_MISMATCH", "患者与就诊不一致", 422)
    order_no = str(data.get("order_no") or data.get("order_id") or "").strip()
    if not order_no:
        raise _domain("HL7_MAPPING_INVALID", "缺少医嘱号", 422)
    existing = ClinicalOrder.objects.filter(encounter_id=encounter_id, order_no=order_no).first()
    if existing is not None:
        return _order_dto(existing) | {"duplicate": True}
    drug_code = str(data.get("drug_code") or data.get("code") or "").strip()
    if not drug_code:
        raise _domain("HL7_MAPPING_INVALID", "缺少药品代码", 422)
    try:
        dose = Decimal(str(data.get("dose") or data.get("quantity") or "1"))
        if dose <= 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise _domain("HL7_MAPPING_INVALID", "剂量无效", 422) from exc
    route = str(data.get("route") or "PO").upper()[:16] or "PO"
    freq = str(data.get("freq_code") or data.get("frequency") or "QD").upper()[:24] or "QD"
    actor_raw = data.get("actor_id") or data.get("created_by")
    actor_uuid = _uuid(actor_raw) or UUID("00000000-0000-0000-0000-000000000000")
    now = timezone.now()
    try:
        with transaction.atomic():
            row = ClinicalOrder.objects.create(
                encounter_id=encounter_id, patient_id=patient_id, order_no=order_no,
                order_type=str(data.get("order_type") or "DRUG")[:32],
                drug_code=drug_code[:64], dose=dose, dose_unit=str(data.get("dose_unit") or "mg")[:16],
                route=route, freq_code=freq,
                status=str(data.get("status") or "ACTIVE").upper(),
                safety_snapshot=jsonable(data.get("safety_snapshot") or {"source": "HL7"}),
                created_by=actor_uuid, activated_at=now, version=1,
                start_at=now, authorized_qty=dose,
            )
            return _order_dto(row) | {"duplicate": False}
    except Exception as exc:
        if "unique" in str(exc).lower() or "constraint" in str(exc).lower():
            existing = ClinicalOrder.objects.filter(encounter_id=encounter_id, order_no=order_no).first()
            if existing is not None:
                return _order_dto(existing) | {"duplicate": True}
        raise


def submit_fhir_command(
    actor=None, resource_type=None, operation=None, payload=None, *,
    resource_id=None, patient_id=None, encounter_id=None, tenant_id="default",
    purpose="CLINICAL", idempotency_key="", request_digest="", actor_id=None,
):
    rtype = str(resource_type or "").strip()
    op = str(operation or "").strip().lower()
    body = payload if isinstance(payload, dict) else {}
    if rtype == "MedicationRequest":
        if op not in ("create", "put", "update"):
            raise _domain("FHIR_WRITE_FORBIDDEN", "MedicationRequest 仅支持受控创建/更新", 403)
        enc_id = _uuid(body.get("encounter_id") or encounter_id or _ref_id(body.get("encounter")))
        if enc_id is None:
            raise _domain("FHIR_OBJECT_NOT_FOUND", "缺少就诊引用", 404)
        try:
            enc = pr.get_encounter(str(enc_id))
        except Exception as exc:
            raise _domain("FHIR_OBJECT_NOT_FOUND", "就诊不存在", 404) from exc
        pid = _uuid(body.get("patient_id") or patient_id or enc.get("patient_id"))
        if pid is None or str(pid) != str(enc.get("patient_id")):
            raise _domain("FHIR_WRITE_FORBIDDEN", "禁止跨患者写入", 403)
        med_code = _medication_code(body)
        if not med_code:
            raise _domain("FHIR_WRITE_FORBIDDEN", "缺少映射的药品字段", 403)
        order_no = str(body.get("order_no") or body.get("identifier") or
                       f"FHIR-{idempotency_key or uuid4().hex[:12]}")[:64]
        existing = ClinicalOrder.objects.filter(encounter_id=enc_id, order_no=order_no).first()
        if existing is not None:
            return _map_med_request(existing)
        dose_raw = body.get("dose") or _first_dose(body) or "1"
        try:
            dose = Decimal(str(dose_raw))
            if dose <= 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise _domain("FHIR_WRITE_FORBIDDEN", "剂量字段无映射或非法", 403) from exc
        now = timezone.now()
        row = ClinicalOrder.objects.create(
            encounter_id=enc_id, patient_id=pid, order_no=order_no, order_type="DRUG",
            drug_code=med_code[:64], dose=dose,
            dose_unit=str(body.get("dose_unit") or "mg")[:16],
            route=str(body.get("route") or "PO").upper()[:16],
            freq_code=str(body.get("freq_code") or "QD").upper()[:24],
            status="DRAFT", safety_snapshot={"source": "FHIR"},
            created_by=_uuid(actor_id) or _attr_uuid(actor) or UUID("00000000-0000-0000-0000-000000000000"),
            version=1, authorized_qty=dose,
        )
        return _map_med_request(row)
    if rtype == "MedicationAdministration":
        if op not in ("create", "put"):
            raise _domain("FHIR_WRITE_FORBIDDEN", "MedicationAdministration 仅支持创建", 403)
        order_id = _uuid(body.get("order_id") or _ref_id(body.get("request")) or
                         body.get("medication_request_id"))
        order = ClinicalOrder.objects.filter(pk=order_id).first() if order_id else None
        if order is None:
            raise _domain("FHIR_OBJECT_NOT_FOUND", "医嘱不存在", 404)
        pid = _uuid(body.get("patient_id") or patient_id or order.patient_id)
        if str(pid) != str(order.patient_id):
            raise _domain("FHIR_WRITE_FORBIDDEN", "禁止跨患者写入", 403)
        key = str(idempotency_key or body.get("idempotency_key") or uuid4().hex)[:128]
        existing = MedicationAdministration.objects.filter(idempotency_key=key).first()
        if existing is not None:
            return _map_med_admin(existing)
        plan = OrderExecutionPlan.objects.filter(order=order).order_by("seq").first()
        if plan is None:
            plan = OrderExecutionPlan.objects.create(
                order=order, seq=1, planned_at=timezone.now(), rule_type="PRN",
                status="PLANNED",
            )
        seq = MedicationAdministration.objects.filter(plan=plan).count() + 1
        try:
            dose = Decimal(str(body.get("dose_given") or body.get("dose") or order.dose))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise _domain("FHIR_WRITE_FORBIDDEN", "给药剂量非法", 403) from exc
        patient_ref = pr.get_patient_min(str(order.patient_id))
        row = MedicationAdministration.objects.create(
            order=order, plan=plan, admin_seq=seq, encounter_id=order.encounter_id,
            patient_id=order.patient_id, patient_no=str(patient_ref.get("mrn") or order.patient_id),
            drug_code=order.drug_code, batch_no=str(body.get("batch_no") or "FHIR-BATCH"),
            dose_given=dose, route=str(body.get("route") or order.route or "PO"),
            administered_at=timezone.now(), is_retrospective=False, status="EXECUTED",
            executed_by=_uuid(actor_id) or _attr_uuid(actor) or UUID("00000000-0000-0000-0000-000000000000"),
            idempotency_key=key,
        )
        return _map_med_admin(row)
    raise _domain("FHIR_WRITE_FORBIDDEN", "资源类型不在 FHIR 写白名单", 403)


def mark_late_result_after_stop(order_id, report_id=None):
    key = _uuid(order_id)
    row = ClinicalOrder.objects.filter(pk=key).first() if key else None
    if row is None:
        return {"found": False, "late_after_stop": False}
    stopped = row.status in ("DISCONTINUED", "CANCELLED")
    return {
        "found": True, "order_id": str(row.pk), "order_status": row.status,
        "stopped": stopped, "late_after_stop": stopped, "report_id": str(report_id or ""),
        "reactivated": False,
    }


def _map_med_request(row):
    status = "active" if row.status == "ACTIVE" else (
        "stopped" if row.status in ("DISCONTINUED", "CANCELLED") else "draft"
    )
    return {
        "resourceType": "MedicationRequest", "id": str(row.pk),
        "status": status, "intent": "order",
        "identifier": [{"value": row.order_no}],
        "subject": {"reference": f"Patient/{row.patient_id}"},
        "encounter": {"reference": f"Encounter/{row.encounter_id}"},
        "medicationCodeableConcept": {"coding": [{"code": row.drug_code}]},
        "dosageInstruction": [{
            "doseAndRate": [{"doseQuantity": {"value": float(row.dose), "unit": row.dose_unit}}],
            "route": {"text": row.route}, "timing": {"code": {"text": row.freq_code}},
        }],
        "authoredOn": utc_iso(row.created_at),
        "meta": {"versionId": str(row.version), "lastUpdated": utc_iso(row.updated_at)},
    }


def _map_med_admin(row):
    return {
        "resourceType": "MedicationAdministration", "id": str(row.pk),
        "status": "completed", "subject": {"reference": f"Patient/{row.patient_id}"},
        "encounter": {"reference": f"Encounter/{row.encounter_id}"},
        "effectiveDateTime": utc_iso(row.administered_at),
        "medicationCodeableConcept": {"coding": [{"code": row.drug_code}]},
        "dosage": {"dose": {"value": float(row.dose_given)}, "route": {"text": row.route}},
        "meta": {"versionId": str(row.version), "lastUpdated": utc_iso(row.updated_at)},
    }


def _medication_code(body):
    med = body.get("medicationCodeableConcept") or body.get("medication") or {}
    if isinstance(med, dict):
        coding = med.get("coding")
        if isinstance(coding, list) and coding and isinstance(coding[0], dict):
            return str(coding[0].get("code") or "")
        return str(med.get("code") or med.get("text") or "")
    return str(med or "")


def _first_dose(body):
    dosage = body.get("dosageInstruction")
    if isinstance(dosage, list) and dosage and isinstance(dosage[0], dict):
        rates = dosage[0].get("doseAndRate")
        if isinstance(rates, list) and rates and isinstance(rates[0], dict):
            qty = rates[0].get("doseQuantity")
            if isinstance(qty, dict):
                return qty.get("value")
    return body.get("dose_given")


def _ref_id(value):
    if isinstance(value, dict):
        ref = str(value.get("reference") or "")
        return ref.rsplit("/", 1)[-1] if ref else value.get("id")
    if isinstance(value, str) and "/" in value:
        return value.rsplit("/", 1)[-1]
    return value


def _attr_uuid(actor):
    if isinstance(actor, dict):
        return _uuid(actor.get("id") or actor.get("pk"))
    return _uuid(getattr(actor, "pk", None) or getattr(actor, "id", None))


def _domain(code, message, status):
    from dawn_his.exceptions import DomainError
    return DomainError(code, message, status)


def _in_window(value, start, end):
    if value is None:
        return True
    for bound, is_start in ((start, True), (end, False)):
        if bound in (None, ""):
            continue
        try:
            parsed = datetime.fromisoformat(str(bound).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
        except ValueError:
            continue
        moment = value if value.tzinfo else timezone.make_aware(value)
        if is_start and moment < parsed:
            return False
        if not is_start and moment > parsed:
            return False
    return True
