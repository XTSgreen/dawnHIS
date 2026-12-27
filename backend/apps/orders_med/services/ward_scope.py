"""临床病区范围隔离：与 unified MAR 共用同一授权就诊/科室/破窗基线。"""

from __future__ import annotations

from apps.kernel import facade as kernel
from apps.patient_resource import facade as pr

GLOBAL_READ_ROLES = {"sys_admin", "ops_director", "sec_auditor"}


def _actor_ref(staff):
    return {"id": staff["id"], "role": staff["role"]}


def _break_glass_patient_ids(staff):
    ids = set()
    for ref in kernel.list_active_break_glass_patient_refs(_actor_ref(staff)):
        key = str(ref or "").strip()
        if not key:
            continue
        patient = None
        try:
            patient = pr.get_patient_ref(key)
        except Exception:
            found = pr.search_patients_dto(mrn=key, limit=1).get("items") or []
            patient = found[0] if found else None
        if patient and patient.get("patient_id"):
            ids.add(str(patient["patient_id"]))
    return ids


def authorized_encounter_ids(staff) -> set[str]:
    ids = set()

    def collect(**filters):
        offset = 0
        while True:
            res = pr.list_encounters_dto(limit=200, offset=offset, **filters)
            items = res.get("items") or []
            ids.update(str(item["encounter_id"]) for item in items if item.get("encounter_id"))
            if len(items) < 200:
                return
            offset += 200

    own_dept = staff.get("department_code") or ""
    if own_dept:
        collect(department_code=own_dept)
    if staff.get("id"):
        collect(attending_id=str(staff["id"]))
    for patient_id in _break_glass_patient_ids(staff):
        collect(patient_id=patient_id)
    return ids


def encounter_access_allowed(staff, encounter_id, *, encounter=None) -> bool:
    if staff.get("role") in GLOBAL_READ_ROLES:
        return True
    try:
        enc = encounter or pr.get_encounter(str(encounter_id))
    except Exception:
        return False
    if staff.get("department_code") and staff.get("department_code") == enc.get("department_code"):
        return True
    if enc.get("attending_id") and str(enc.get("attending_id")) == str(staff.get("id")):
        return True
    patient_id = str(enc.get("patient_id") or "")
    actor_ref = _actor_ref(staff)
    if patient_id and kernel.has_active_break_glass(actor_ref, patient_id):
        return True
    try:
        patient = pr.get_patient_ref(patient_id)
        mrn = patient.get("mrn") if isinstance(patient, dict) else None
        if mrn and kernel.has_active_break_glass(actor_ref, str(mrn)):
            return True
    except Exception:
        pass
    return False
