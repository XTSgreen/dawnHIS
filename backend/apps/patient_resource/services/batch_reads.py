"""批量只读引用查询：以固定 SQL 返回与单条门面完全一致的 DTO。"""

from __future__ import annotations

from uuid import UUID

from django.db.models import Exists, OuterRef

from ..models import Encounter, Patient, PatientAlias
from .common import error
from .empi import canonical_patient
from .encounters import encounter_dto


def _valid_uuid(value):
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def get_encounter_refs_batch(encounter_ids) -> dict[str, dict]:
    keys = []
    seen = set()
    for raw in encounter_ids or []:
        key = _valid_uuid(raw)
        if key is None or key in seen:
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        return {}
    rows = Encounter.objects.select_related("patient").filter(id__in=keys)
    return {str(obj.pk): encounter_dto(obj) for obj in rows}


def _patient_min_dto(patient) -> dict:
    return {
        "patient_id": str(patient.pk), "mrn": patient.mrn, "name": patient.name,
        "birth_date": patient.birth_date, "sex": patient.sex, "status": patient.status,
        "department_code": patient.department_code, "version": patient.version,
    }


def get_patients_min_batch(patient_ids) -> dict[str, dict]:
    keys = []
    seen = set()
    for raw in patient_ids or []:
        key = _valid_uuid(raw)
        if key is None or key in seen:
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        return {}
    alias = PatientAlias.objects.filter(alias_mrn=OuterRef("mrn"))
    rows = Patient.objects.filter(pk__in=keys).annotate(_has_alias=Exists(alias))
    output: dict[str, dict] = {}
    for patient in rows:
        if patient.status == "ACTIVE":
            if patient._has_alias:
                error("EMPI_ALIAS_BROKEN_409")
            canonical = patient
        else:
            canonical = canonical_patient(patient)
        output[str(patient.pk)] = _patient_min_dto(canonical)
    return output
