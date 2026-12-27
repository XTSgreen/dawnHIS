"""排班/挂号服务共享 DTO 与授权辅助。"""

from django.conf import settings

from ..models import Patient, PatientIdentifier
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, STAFF_REGISTRATION, assert_department, error, public, row, validate_department,
)
from .empi import assert_self_patient, canonical_patient, patient_scope

GLOBAL_SCHEDULE_ROLES = {"sys_admin", "ops_director"}
SCHEDULE_READ_ROLES = {
    "front_desk", "outpatient_doc", "inpatient_doc", "nurse", "pharmacist", "technician",
    "sys_admin", "ops_director",
}

DEFAULT_HOLD_SECONDS = 300
MAX_HOLD_SECONDS = 900


def slot_dto(slot, schedule=None):
    schedule = schedule or slot.schedule
    return {
        "slot_id": str(slot.pk), "schedule_id": str(schedule.pk), "doctor_id": str(schedule.doctor_id),
        "department_code": schedule.department_code, "room_id": schedule.room_id,
        "slot_date": slot.slot_date, "start_at": slot.start_at, "end_at": slot.end_at,
        "capacity": slot.capacity, "used": slot.used, "remaining": slot.capacity - slot.used,
        "status": slot.status, "version": slot.version,
    }


def hold_dto(hold, *, token=None):
    data = public(hold, "hold_id", "slot_id", "patient_id", "expires_at", "status", "version")
    if token is not None:
        data["hold_token"] = token
    return data


def registration_dto(reg):
    return public(
        reg, "registration_id", "slot_id", "patient_id", "encounter_id", "hold_id", "ticket_no",
        "status", "cancel_until", "payment_state", "version",
    )


def _schedule_managers():
    return {str(item) for item in getattr(settings, "PATIENT_SCHEDULE_MANAGERS", ())}


def publish_auth(ctx, department_code):
    if ctx.system:
        return
    if not ctx.staff or ctx.identity:
        error("FORBIDDEN_403", "排班管理需要授权员工身份")
    managers = _schedule_managers()
    allowed = ctx.role in ("sys_admin", "ops_director") or str(ctx.actor_id) in managers
    if not allowed:
        error("FORBIDDEN_403", "无权管理排班")
    if ctx.role not in ("sys_admin", "ops_director") and ctx.staff.get("department_code") != department_code:
        error("FORBIDDEN_403", "排班管理科室范围不匹配")
    validate_department(department_code)


def schedule_read_scope(ctx, requested_department=None):
    """返回普通员工强制收敛的科室过滤；越权显式科室返回 403。"""
    if ctx.system or ctx.identity:
        return requested_department, False
    if not ctx.staff or ctx.role not in SCHEDULE_READ_ROLES:
        error("FORBIDDEN_403", "无权查询排班")
    if ctx.role in GLOBAL_SCHEDULE_ROLES or ctx.role == "front_desk":
        # 财务/挂号收费员可跨临床科室查询可预约排班与号源。
        return requested_department, False
    own = ctx.staff.get("department_code") or ""
    if requested_department and requested_department != own:
        error("FORBIDDEN_403", "跨科室排班查询被拒绝")
    if not own:
        error("FORBIDDEN_403", "缺少所属科室")
    return own, False


def public_slot_dto(slot, schedule):
    return {
        "slot_id": str(slot.pk), "schedule_id": str(schedule.pk),
        "department_code": schedule.department_code, "slot_date": slot.slot_date,
        "start_at": slot.start_at, "end_at": slot.end_at,
        "available": slot.status == "OPEN" and slot.used < slot.capacity,
        "remaining": max(0, slot.capacity - slot.used),
    }


def patient_for_ctx(ctx, patient_id):
    if ctx.identity:
        patient = canonical_patient(row(Patient, patient_id)) if patient_id else None
        if patient is None and ctx.identity.patient_id is not None:
            patient = canonical_patient(row(Patient, ctx.identity.patient_id))
        if patient is None:
            hashes = ctx.identity.identifier_hashes
            matches = {
                pid for pid, digest_value in PatientIdentifier.objects.filter(
                    status="ACTIVE", normalized_hash__in=[bytes.fromhex(h) for h in hashes],
                ).values_list("patient_id", "normalized_hash")
                if bytes(digest_value).hex() in hashes
            }
            if len(matches) != 1:
                error("EMPI_IDENTITY_UNVERIFIED_403", "身份凭证未能确定患者")
            patient = canonical_patient(row(Patient, next(iter(matches))))
        assert_self_patient(ctx, patient)
        return patient
    if ctx.system:
        return canonical_patient(row(Patient, patient_id))
    patient = canonical_patient(row(Patient, patient_id))
    if not (ctx.staff and ctx.role == "front_desk"):
        patient_scope(ctx, patient)
    return patient
