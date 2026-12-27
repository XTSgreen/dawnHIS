"""FHIR 资源字段白名单映射（领域 DTO -> FHIR R4）。"""

from __future__ import annotations

from apps.diagnostics import facade as diagnostics
from apps.emr import facade as emr

from .fhir_common import canonical_type, fhir_error


def _number(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _gender(sex):
    text = str(sex or "").strip().lower()
    if text in ("m", "male", "男"):
        return "male"
    if text in ("f", "female", "女"):
        return "female"
    if text in ("other", "other_sex"):
        return "other"
    return "unknown"


def _patient_ref(pid):
    return {"reference": f"Patient/{pid}"} if pid else None


def _encounter_ref(eid):
    return {"reference": f"Encounter/{eid}"} if eid else None


def map_resource(resource, resource_type=None):
    """领域 DTO -> 受控 FHIR R4 资源（显式白名单字段）。支持 (dto, type) 与 (type, dto)。"""
    if isinstance(resource, str) and canonical_type(resource) and isinstance(resource_type, dict):
        resource, resource_type = resource_type, resource
    dto = resource if isinstance(resource, dict) else {}
    rtype = canonical_type(resource_type or dto.get("resourceType"))
    if not rtype:
        raise fhir_error("FHIR_UNSUPPORTED_RESOURCE", "未映射的资源类型", 404, issue="not-supported")
    if rtype == "Patient":
        rid = str(dto.get("patient_id") or dto.get("id") or "")
        item = {
            "resourceType": "Patient", "id": rid,
            "identifier": [{"system": "urn:dawn:mrn", "value": str(dto.get("mrn") or "")}]
            if dto.get("mrn") else [],
            "name": [{"text": str(dto.get("name") or "")}] if dto.get("name") else [],
            "gender": _gender(dto.get("sex")),
            "birthDate": str(dto.get("birth_date") or "")[:10] or None,
            "active": str(dto.get("status") or "ACTIVE") == "ACTIVE",
            "meta": {"versionId": str(dto.get("version", 1)),
                     "lastUpdated": dto.get("updated_at") or dto.get("created_at")},
        }
        for key in ("birthDate",):
            if item.get(key) is None:
                item.pop(key, None)
        return item
    if rtype == "Encounter":
        status_map = {"ACTIVE": "in-progress", "IN_PROGRESS": "in-progress",
                      "ARRIVED": "arrived", "REGISTERED": "arrived",
                      "PLANNED": "planned", "CLOSED": "finished", "DISCHARGED": "finished",
                      "CANCELLED": "cancelled"}
        return {
            "resourceType": "Encounter", "id": str(dto.get("encounter_id") or dto.get("id") or ""),
            "status": status_map.get(str(dto.get("status") or "").upper(), "unknown"),
            "class": {"code": str(dto.get("mode") or "OUTPATIENT")},
            "subject": _patient_ref(dto.get("patient_id")),
            "period": {"start": dto.get("started_at"), "end": dto.get("ended_at")},
            "serviceProvider": {"display": str(dto.get("department_code") or "")},
            "meta": {"versionId": str(dto.get("version", 1)), "lastUpdated": dto.get("created_at")},
        }
    if rtype == "Condition":
        return emr.map_to_fhir_condition(dto)
    if rtype in ("DocumentReference", "Composition"):
        return emr.map_to_fhir_document(dto, rtype)
    if rtype == "AllergyIntolerance":
        return {
            "resourceType": "AllergyIntolerance", "id": str(dto.get("allergy_id") or dto.get("id") or ""),
            "clinicalStatus": {"coding": [{"code": str(dto.get("status") or "active").lower()}]},
            "code": {"coding": [{"code": str(dto.get("code") or "")}],
                     "text": str(dto.get("display") or dto.get("code") or "")},
            "patient": _patient_ref(dto.get("patient_id")),
            "reaction": [{"manifestation": [{"text": str(dto.get("reaction") or "")}],
                          "severity": str(dto.get("severity") or "").lower()}],
            "meta": {"versionId": str(dto.get("version", 1)), "lastUpdated": dto.get("created_at")},
        }
    if rtype == "Specimen":
        return diagnostics.map_fhir_specimen(dto)
    if rtype in ("Observation", "DiagnosticReport", "ImagingStudy"):
        report_type = "ImagingStudy" if rtype == "ImagingStudy" else (
            "Observation" if rtype == "Observation" else None
        )
        return diagnostics.map_fhir_report(dto, report_type)
    if rtype == "MedicationRequest":
        status = str(dto.get("status") or "DRAFT").upper()
        return {
            "resourceType": "MedicationRequest", "id": str(dto.get("order_id") or dto.get("id") or ""),
            "status": "active" if status == "ACTIVE" else (
                "stopped" if status in ("DISCONTINUED", "CANCELLED") else "draft"),
            "intent": "order",
            "identifier": [{"value": str(dto.get("order_no") or "")}] if dto.get("order_no") else [],
            "subject": _patient_ref(dto.get("patient_id")),
            "encounter": _encounter_ref(dto.get("encounter_id")),
            "medicationCodeableConcept": {"coding": [{"code": str(dto.get("drug_code") or "")}]},
            "dosageInstruction": [{
                "doseAndRate": [{"doseQuantity": {"value": _number(dto.get("dose")),
                                                  "unit": str(dto.get("dose_unit") or "")}}],
                "route": {"text": str(dto.get("route") or "")},
                "timing": {"code": {"text": str(dto.get("freq_code") or "")}},
            }],
            "authoredOn": dto.get("created_at"),
            "meta": {"versionId": str(dto.get("version", 1)),
                     "lastUpdated": dto.get("updated_at") or dto.get("created_at")},
        }
    if rtype == "MedicationAdministration":
        return {
            "resourceType": "MedicationAdministration", "id": str(dto.get("mar_id") or dto.get("id") or ""),
            "status": "completed" if str(dto.get("status") or "") in ("EXECUTED", "COMPLETED") else "in-progress",
            "subject": _patient_ref(dto.get("patient_id")),
            "encounter": _encounter_ref(dto.get("encounter_id")),
            "effectiveDateTime": dto.get("administered_at"),
            "medicationCodeableConcept": {"coding": [{"code": str(dto.get("drug_code") or "")}]},
            "dosage": {"dose": {"value": _number(dto.get("dose_given")),
                                "unit": str(dto.get("dose_unit") or "")},
                       "route": {"text": str(dto.get("route") or "")}},
            "meta": {"versionId": str(dto.get("version", 1)), "lastUpdated": dto.get("created_at")},
        }
    if rtype == "Procedure":
        status = str(dto.get("status") or "DRAFT").upper()
        return {
            "resourceType": "Procedure", "id": str(dto.get("order_id") or dto.get("id") or ""),
            "status": "completed" if status in ("COMPLETED", "ACTIVE") else (
                "stopped" if status in ("DISCONTINUED", "CANCELLED") else "preparation"),
            "code": {"coding": [{"code": str(dto.get("drug_code") or dto.get("procedure_code") or "PROC")}]},
            "subject": _patient_ref(dto.get("patient_id")),
            "encounter": _encounter_ref(dto.get("encounter_id")),
            "performedDateTime": dto.get("start_at") or dto.get("created_at"),
            "meta": {"versionId": str(dto.get("version", 1)), "lastUpdated": dto.get("created_at")},
        }
    raise fhir_error("FHIR_UNSUPPORTED_RESOURCE", "未映射的资源类型", 404, issue="not-supported")


