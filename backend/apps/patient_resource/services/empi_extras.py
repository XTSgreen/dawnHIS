"""EMPI 与只读门面兼容辅助（最小 DTO、范围断言，不返回证件明文）。"""

from ..models import Bed, Patient, PatientIdentifier
from .common import STAFF_ADMIN, SYSTEM, error, make_context, public, row
from .empi import canonical_patient, patient_scope, resolve_identifier
from .encounters import encounter_dto, get_encounter_raw

__all__ = [
    "find_identifiers", "resolve_identity", "get_patient_ref", "get_encounter_ref", "assert_scope", "get_bed",
]


def find_identifiers(patient_id, *, actor=SYSTEM):
    ctx = make_context(actor)
    patient = canonical_patient(row(Patient, patient_id))
    if not ctx.system:
        patient_scope(ctx, patient)
    result = []
    for item in PatientIdentifier.objects.filter(patient=patient).order_by("created_at", "id_type"):
        result.append({
            "identifier_id": str(item.pk), "id_type": item.id_type, "issuer": item.issuer,
            "status": item.status, "key_version": item.key_version, "version": item.version,
        })
    return result


def resolve_identity(identifiers=None, *, id_type=None, value=None, issuer="", actor=SYSTEM):
    if isinstance(identifiers, dict):
        id_type, value, issuer = identifiers.get("id_type"), identifiers.get("value"), identifiers.get("issuer", "")
    elif isinstance(identifiers, list) and identifiers:
        first = identifiers[0] if isinstance(identifiers[0], dict) else {}
        id_type, value, issuer = first.get("id_type"), first.get("value"), first.get("issuer", "")
    if not id_type or not value:
        error("EMPI_INVALID_IDENTIFIER_422", "需要有效标识")
    return resolve_identifier(id_type, value, issuer, actor=actor)


def get_patient_ref(patient_id, *, actor=SYSTEM):
    from .common import same_id
    from .empi import patient_dto as _patient_dto
    ctx = make_context(actor)
    patient = canonical_patient(row(Patient, patient_id))
    if not ctx.system:
        patient_scope(ctx, patient)
    dto = _patient_dto(patient)
    return {
        "patient_id": dto["patient_id"], "mrn": dto["mrn"], "status": dto["status"],
        "version": dto["version"], "birth_date": dto["birth_date"], "sex": dto["sex"],
    }


def get_encounter_ref(encounter_id, *, actor=SYSTEM):
    return encounter_dto(get_encounter_raw(encounter_id, actor=actor))


def assert_scope(actor, resource=None, action="READ", *, patient_id=None, encounter_id=None):
    ctx = make_context(actor)
    if isinstance(resource, dict):
        patient_id = resource.get("patient_id", patient_id)
        encounter_id = resource.get("encounter_id", encounter_id)
    if patient_id is not None:
        patient = canonical_patient(row(Patient, patient_id))
        if not ctx.system:
            patient_scope(ctx, patient)
        return True
    if encounter_id is not None:
        get_encounter_raw(encounter_id, actor=actor)
        return True
    if ctx.system or (ctx.staff and ctx.role in STAFF_ADMIN):
        return True
    error("FORBIDDEN_403", "缺少资源范围")


def get_bed(bed_id, *, actor=SYSTEM):
    make_context(actor)
    bed = row(Bed, bed_id)
    return public(bed, "bed_id", "ward_id", "department_code", "code", "bed_type", "status", "version")
