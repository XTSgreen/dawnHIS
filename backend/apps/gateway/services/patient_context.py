"""患者响应式上下文聚合快照：仅经各模块 facade 聚合，按角色最小化输出。"""

from __future__ import annotations

from datetime import date
from typing import Any
from uuid import UUID

from django.utils import timezone

from apps.billing import facade as billing
from apps.diagnostics import facade as diagnostics
from apps.kernel import facade as kernel
from apps.kernel.models import Department
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

GLOBAL_READ_ROLES = {"front_desk", "sys_admin", "ops_director", "sec_auditor"}
CLINICAL_SCOPED_ROLES = {"outpatient_doc", "inpatient_doc", "nurse"}
DEPT_SCOPED_ROLES = {"pharmacist", "technician"}
MINIMAL_ROLES = {"front_desk", "sys_admin", "ops_director", "sec_auditor"}


def _identity(actor: Any) -> dict[str, str]:
    raw = getattr(actor, "pk", None) or getattr(actor, "id", None)
    if isinstance(actor, dict):
        raw = actor.get("id") or actor.get("pk")
    if raw is None:
        raise DomainError("AUTH_REQUIRED", "需要有效员工身份", 401)
    snap = kernel.get_staff_identity_snapshot(raw, include_department_code=True)
    if not snap or not snap.get("is_active"):
        raise DomainError("AUTH_REQUIRED", "账号不存在或已停用", 401)
    return {
        "id": str(snap["id"]),
        "role": str(snap.get("role") or ""),
        "department_code": str(snap.get("department_code") or ""),
    }


def _uuid(value, field: str) -> str:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise DomainError("INVALID_REQUEST_422", f"{field}格式无效", 422) from exc


def _mask_name(name: Any) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    if "*" in text:
        return text[:120]
    if len(text) == 1:
        return "*"
    if len(text) == 2:
        return text[0] + "*"
    return text[0] + "*" * (len(text) - 2) + text[-1]


def _date_text(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)[:10]


def _age_display(birth_date: Any) -> str:
    if not birth_date:
        return ""
    try:
        if isinstance(birth_date, str):
            born = date.fromisoformat(birth_date[:10])
        else:
            born = birth_date
        today = timezone.localdate()
        years = today.year - born.year - (
            (today.month, today.day) < (born.month, born.day)
        )
        return f"{max(0, years)}岁"
    except Exception:
        return ""


def _has_ancillary_relation(role: str, enc_key: str, pid: str, actor: Any) -> bool:
    """药师/医技在跨临床科室协同时，仅对存在对应协同事实的就诊放行。"""
    if role == "pharmacist":
        for lookup in (
            lambda: orders.get_medication_refs(encounter_id=enc_key, limit=1),
            lambda: orders.get_dispense_refs(encounter_id=enc_key, limit=1),
        ):
            try:
                res = lookup() or {}
                if int(res.get("count") or 0) > 0 or (res.get("items") or []):
                    return True
            except Exception:
                continue
        return False
    if role == "technician":
        try:
            counts = diagnostics.specimen_workflow_counts(patient_id=pid, encounter_id=enc_key)
            if sum(int(v or 0) for v in counts.values()) > 0:
                return True
        except Exception:
            pass
        for obj_type in ("specimen", "lab_report", "imaging_report", "critical_value"):
            try:
                res = diagnostics.list_objects(
                    actor=actor, object_type=obj_type, encounter_id=enc_key, limit=1,
                )
                if (res or {}).get("items"):
                    return True
            except Exception:
                continue
    return False


def _department_record(code: str, cache: dict) -> dict | None:
    text = str(code or "")
    if not text:
        return None
    if text not in cache:
        cache[text] = Department.objects.filter(code=text).values("name", "is_active").first()
    return cache[text]


def _resolve_scope(actor, identity: dict, encounter_id, patient_id, dept_cache):
    role = identity["role"]
    if not encounter_id and not patient_id:
        raise DomainError("INVALID_REQUEST_422", "需要 encounter_id 或 patient_id", 422)
    if role not in GLOBAL_READ_ROLES | CLINICAL_SCOPED_ROLES | DEPT_SCOPED_ROLES:
        raise DomainError("FORBIDDEN_403", "当前角色无权查看患者上下文", 403)
    if encounter_id:
        enc_key = _uuid(encounter_id, "encounter_id")
        if role in GLOBAL_READ_ROLES:
            encounter = pr.get_encounter(enc_key)
        elif role in CLINICAL_SCOPED_ROLES:
            encounter = pr.get_encounter(enc_key)
            dept = str(encounter.get("department_code") or "")
            if not dept or identity["department_code"] != dept:
                raise DomainError("FORBIDDEN_403", "科室范围不匹配", 403)
            dept_row = _department_record(dept, dept_cache)
            if not dept_row or not dept_row.get("is_active"):
                raise DomainError("DEPARTMENT_INVALID_422", "科室无效", 422)
            attending = encounter.get("attending_id")
            if (role in {"outpatient_doc", "inpatient_doc"} and attending
                    and str(attending) != identity["id"]):
                raise DomainError("FORBIDDEN_403", "缺少就诊诊疗关系", 403)
        else:
            encounter = pr.get_encounter(enc_key)
            dept = str(encounter.get("department_code") or "")
            enc_pid = str(encounter.get("patient_id") or "")
            same_dept = bool(dept and identity["department_code"] == dept)
            if not same_dept and not _has_ancillary_relation(role, enc_key, enc_pid, actor):
                raise DomainError("FORBIDDEN_403", "缺少就诊科室或业务协同关系", 403)
        enc_patient = str(encounter.get("patient_id") or "")
        if patient_id:
            pid = _uuid(patient_id, "patient_id")
            if pid != enc_patient:
                raise DomainError("INVALID_REQUEST_422", "患者与就诊归属不一致", 422)
        else:
            pid = enc_patient
        return enc_key, pid, encounter
    pid = _uuid(patient_id, "patient_id")
    pr.get_patient_min(pid)
    if role in GLOBAL_READ_ROLES:
        refs = pr.get_patient_encounter_ref(pid) or {}
        encounters = refs.get("encounters") or []
        encounter = pr.get_encounter(encounters[0]["encounter_id"]) if encounters else None
        return (str(encounter["encounter_id"]) if encounter else None), pid, encounter
    if role in CLINICAL_SCOPED_ROLES:
        result = pr.list_encounters(patient_id=pid, actor=actor, limit=1)
        items = result.get("items") or []
        if not items:
            raise DomainError("FORBIDDEN_403", "不在患者访问范围内", 403)
        encounter = pr.get_encounter(items[0]["encounter_id"])
        return str(encounter["encounter_id"]), pid, encounter
    refs = pr.get_patient_encounter_ref(pid) or {}
    encounters = refs.get("encounters") or []
    matches = [
        item for item in encounters
        if str(item.get("department_code") or "") == identity["department_code"]
        or _has_ancillary_relation(role, str(item.get("encounter_id") or ""), pid, actor)
    ]
    if not matches:
        raise DomainError("FORBIDDEN_403", "缺少就诊科室或业务协同关系", 403)
    encounter = pr.get_encounter(matches[0]["encounter_id"])
    return str(encounter["encounter_id"]), pid, encounter


def _encounter_payload(encounter: dict | None, dept_cache) -> dict[str, Any]:
    if not encounter:
        return {
            "encounter_id": None, "encounter_type": "", "status": "",
            "department_code": "", "department_name": "", "bed_code": "", "ward_code": "",
        }
    enc_key = str(encounter.get("encounter_id") or "")
    dept_code = str(encounter.get("department_code") or "")
    dept_row = _department_record(dept_code, dept_cache) if dept_code else None
    dept_name = (dept_row or {}).get("name") or ""
    bed_code, ward_code = "", ""
    if enc_key:
        try:
            occupancy = pr.get_active_occupancy(encounter_id=enc_key)
            if occupancy and occupancy.get("bed_id"):
                bed = pr.get_bed(occupancy["bed_id"])
                bed_code = str(bed.get("code") or "")
                ward_code = str(bed.get("ward_id") or "")
        except Exception:
            bed_code, ward_code = "", ""
    return {
        "encounter_id": enc_key or None,
        "encounter_type": str(encounter.get("mode") or ""),
        "status": str(encounter.get("status") or ""),
        "department_code": dept_code,
        "department_name": str(dept_name),
        "bed_code": bed_code,
        "ward_code": ward_code,
    }


def _patient_payload(pid: str, role: str) -> dict[str, Any]:
    patient = pr.get_patients_min_batch([pid]).get(pid)
    if patient is None:
        patient = pr.get_patient_min(pid)
    full_name = str(patient.get("name") or "")
    minimal = role in MINIMAL_ROLES
    if minimal:
        try:
            display = str((pr.get_patient_display(pid) or {}).get("name") or "")
        except Exception:
            display = ""
        name = display or _mask_name(full_name)
    else:
        name = full_name
    birth = patient.get("birth_date")
    return {
        "patient_id": pid,
        "mrn": str(patient.get("mrn") or ""),
        "name": name,
        "sex": str(patient.get("sex") or ""),
        "birth_date": _date_text(birth),
        "age_display": _age_display(birth),
    }


def _alerts_payload(pid: str, enc_key: str | None, actor, role: str) -> dict[str, Any]:
    if role in MINIMAL_ROLES:
        return {
            "allergies": [], "skin_tests": [],
            "unacked_critical_count": 0, "unacked_criticals": [],
        }
    if role in {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist",
                "sys_admin", "ops_director", "sec_auditor"}:
        try:
            allergies = orders.get_allergy_refs(patient_id=pid, limit=50)
        except Exception:
            allergies = []
    else:
        allergies = []
    try:
        skin_result = orders.list_skin_tests(patient_id=pid, actor=actor) or {}
        skin_tests = [
            {**item, "expires_at": item.get("expires_at") or item.get("valid_until")}
            for item in (skin_result.get("skin_tests") or [])
        ]
    except Exception:
        skin_tests = []
    try:
        criticals = diagnostics.get_unacked_criticals(
            patient_id=pid, encounter_id=enc_key, actor=actor,
        )
    except Exception:
        criticals = {"count": 0, "items": []}
    return {
        "allergies": allergies,
        "skin_tests": skin_tests,
        "unacked_critical_count": int(criticals.get("count") or 0),
        "unacked_criticals": list(criticals.get("items") or []),
    }


def _workflow_payload(pid: str, enc_key: str | None) -> dict[str, int]:
    try:
        order_counts = orders.order_workflow_counts(
            encounter_id=enc_key, patient_id=None if enc_key else pid,
        )
    except Exception:
        order_counts = {}
    try:
        billing_counts = billing.charge_workflow_counts(
            encounter_id=enc_key, patient_id=None if enc_key else pid,
        )
    except Exception:
        billing_counts = {}
    try:
        diag_counts = diagnostics.specimen_workflow_counts(
            patient_id=pid, encounter_id=enc_key,
        )
    except Exception:
        diag_counts = {}
    return {
        "pending_review_orders": int(order_counts.get("pending_review_orders") or 0),
        "active_orders": int(order_counts.get("active_orders") or 0),
        "unpaid_charges": int(billing_counts.get("unpaid_charges") or 0),
        "pending_dispenses": int(order_counts.get("pending_dispenses") or 0),
        "pending_schedules": int(order_counts.get("pending_schedules") or 0),
        "pending_specimens": int(diag_counts.get("pending_specimens") or 0),
    }


def build_patient_context(
    actor: Any, *, encounter_id=None, patient_id=None,
) -> dict[str, Any]:
    identity = _identity(actor)
    dept_cache: dict = {}
    enc_key, pid, encounter = _resolve_scope(
        actor, identity, encounter_id, patient_id, dept_cache,
    )
    role = identity["role"]
    return {
        "patient": _patient_payload(pid, role),
        "encounter": _encounter_payload(encounter, dept_cache),
        "alerts": _alerts_payload(pid, enc_key, actor, role),
        "workflow": _workflow_payload(pid, enc_key),
        "scope": {
            "role": role,
            "minimal": role in MINIMAL_ROLES,
            "masked": role in MINIMAL_ROLES,
        },
        "generated_at": timezone.now().isoformat(),
    }


__all__ = ["build_patient_context"]
