"""就诊生命周期与患者访问范围服务。"""

from apps.kernel import facade as kernel

from ..models import ActiveBedOccupancy, Encounter, Patient, QueueTicket
from ..models.identity import ACTIVE_ENCOUNTERS, ENCOUNTER_MODES
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, STAFF_REGISTRATION, SYSTEM, assert_department, change, command,
    db_now, error, expect, lock, lock_many, make_context, public, row, same_id, validate_attending_id,
)
from .empi import assert_self_patient, canonical_patient, check_patient_access_scope, patient_scope

__all__ = [
    "check_patient_access_scope", "create_encounter", "get_encounter", "get_encounter_billing_ref",
    "get_patient_billing_ref", "assert_encounter_active",
    "bind_attending", "assert_dischargeable", "close_encounter", "link_previous_encounter",
    "start_encounter", "get_attending", "assert_encounter_closed", "get_patient_min", "get_patient_display", "is_in_care_team",
    "get_department_membership", "is_physician", "ensure_active_encounter", "bind_inpatient_context",
]


def encounter_dto(obj):
    return public(
        obj, "encounter_id", "patient_id", "department_code", "attending_id", "mode", "status",
        "previous_encounter_id", "started_at", "ended_at", "discharge_blocked", "version",
        patient_id=obj.patient_id, previous_encounter_id=obj.previous_encounter_id,
    )


def _validate_mode(mode):
    if mode not in ENCOUNTER_MODES:
        error("ENCOUNTER_MODE_INVALID_422", "就诊模式无效")


def _authorize_encounter_ctx(ctx, patient, department_code, action="write"):
    if ctx.identity:
        assert_self_patient(ctx, patient)
        return
    if ctx.system:
        return
    if action == "create":
        assert_department(ctx, department_code, STAFF_REGISTRATION | STAFF_CLINICAL | STAFF_ADMIN)
    elif action == "close":
        assert_department(ctx, department_code, STAFF_CLINICAL | STAFF_ADMIN)
    else:
        assert_department(ctx, department_code, STAFF_CLINICAL | STAFF_ADMIN)


def _create_encounter_record(ctx, patient, department_code, mode="OUTPATIENT", status="ACTIVE",
                             attending_id=None, started_at=None, previous_encounter=None):
    _validate_mode(mode)
    if not isinstance(department_code, str) or not department_code:
        error("DEPARTMENT_INVALID_422", "科室无效")
    if attending_id is not None:
        validate_attending_id(attending_id, department_code)
    if not ctx.system:
        if ctx.identity:
            assert_self_patient(ctx, patient)
        else:
            assert_department(
                ctx, department_code, STAFF_REGISTRATION | STAFF_CLINICAL | STAFF_ADMIN,
                global_roles=("sys_admin", "ops_director", "front_desk"),
            )
    now = db_now()
    obj = Encounter.objects.create(
        patient=patient, department_code=department_code, mode=mode, status=status,
        attending_id=attending_id, started_at=started_at or now,
        previous_encounter=previous_encounter,
    )
    ctx.emit("encounter", obj.pk, "EncounterCreated", encounter_id=obj.pk, patient_id=patient.pk,
             department_code=department_code, mode=mode, status=status)
    return obj


CREATE_ALLOWED_STATUSES = ("PLANNED", "ARRIVED", "IN_PROGRESS", "ACTIVE", "REGISTERED")


@command
def create_encounter(ctx, patient_id, department_code, mode="OUTPATIENT", status="ACTIVE",
                     attending_id=None, started_at=None, previous_encounter_id=None):
    _validate_mode(mode)
    if status not in CREATE_ALLOWED_STATUSES:
        error("ENCOUNTER_STATUS_INVALID_422", "新就诊状态无效")
    canonical_status = status
    patient = lock(Patient, patient_id)
    if patient.status != "ACTIVE":
        error("EMPI_ALIAS_BROKEN_409", "患者索引不可用")
    if not ctx.system and not (ctx.staff and ctx.role == "front_desk"):
        patient_scope(ctx, patient)
    ctx.set_before({"patient_id": patient.pk, "status": patient.status, "encounters": 0})
    previous = None
    if previous_encounter_id is not None:
        previous = lock(Encounter, previous_encounter_id)
        if previous.patient_id != patient.pk:
            error("ENCOUNTER_PATIENT_MISMATCH_409", "既往就诊归属不一致")
    obj = _create_encounter_record(
        ctx, patient, department_code, mode=mode, status=canonical_status, attending_id=attending_id,
        started_at=started_at, previous_encounter=previous,
    )
    ctx.set_after({
        "encounter_id": obj.pk, "patient_id": patient.pk, "department_code": obj.department_code,
        "mode": obj.mode, "status": obj.status, "attending_id": obj.attending_id, "version": obj.version,
    })
    return encounter_dto(obj)


def _locked_pair(encounter_id):
    encounter = row(Encounter, encounter_id)
    patient = lock(Patient, encounter.patient_id)
    encounter = lock(Encounter, encounter.pk)
    return patient, encounter


def _lock_encounter_by_id(encounter_id):
    return _locked_pair(encounter_id)


def get_encounter(encounter_id, *, actor=SYSTEM):
    return encounter_dto(get_encounter_raw(encounter_id, actor=actor))


def get_encounter_billing_ref(encounter_id, *, actor=SYSTEM):
    """财务/审计最小就诊引用：仅返回计费所需标识，不承载临床正文。"""
    return get_encounter(encounter_id, actor=actor)


def get_encounter_raw(encounter_id, *, actor=SYSTEM):
    """内部/DTO 读取；缺省视为系统内部只读。"""
    obj = row(Encounter, encounter_id)
    if actor is None or actor is SYSTEM:
        return obj
    ctx = make_context(actor)
    if not ctx.system:
        if ctx.identity:
            assert_self_patient(ctx, obj.patient)
        elif ctx.role in ("front_desk", "sec_auditor"):
            return obj
        else:
            assert_department(ctx, obj.department_code, STAFF_ADMIN | STAFF_REGISTRATION | STAFF_CLINICAL)
            if ctx.role in ("outpatient_doc", "inpatient_doc") and obj.attending_id and not same_id(obj.attending_id, ctx.actor_id):
                error("FORBIDDEN_403", "缺少就诊诊疗关系")
    return obj


def assert_encounter_active(encounter_id, *, actor=SYSTEM):
    obj = get_encounter_raw(encounter_id, actor=actor)
    if obj.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    return encounter_dto(obj)


def assert_encounter_closed(encounter_id, *, actor=SYSTEM):
    obj = get_encounter_raw(encounter_id, actor=actor)
    if obj.status not in ("CLOSED", "CANCELLED", "DISCHARGED"):
        error("ENCOUNTER_NOT_CLOSED_409", "就诊尚未完结")
    return encounter_dto(obj)


def assert_encounter_admittable(obj):
    if obj.status not in ACTIVE_ENCOUNTERS or obj.mode not in ("INPATIENT", "OBSERVATION", "EMERGENCY"):
        error("ENCOUNTER_NOT_ADMITTABLE_409", "就诊不可占用床位")
    return obj


def bind_attending(encounter_id=None, actor=None, *, attending_id=None, expected_version=None, idempotency_key=""):
    return _bind_attending(encounter_id, attending_id, expected_version, actor=actor, idempotency_key=idempotency_key)


@command
def _bind_attending(ctx, encounter_id, attending_id=None, expected_version=None):
    patient, encounter = _locked_pair(encounter_id)
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    if not ctx.system and ctx.staff:
        if ctx.role not in STAFF_CLINICAL | STAFF_ADMIN:
            error("FORBIDDEN_403")
        assert_department(ctx, encounter.department_code, STAFF_CLINICAL | STAFF_ADMIN)
    target = attending_id if attending_id is not None else ctx.actor_id
    if target is None:
        error("INVALID_REQUEST_422", "缺少主治医师")
    validate_attending_id(target, encounter.department_code)
    if not ctx.system and ctx.role not in STAFF_ADMIN and not same_id(target, ctx.actor_id):
        error("FORBIDDEN_403", "仅可绑定本人为主治")
    expect(encounter, expected_version)
    ctx.set_before({"encounter_id": encounter.pk, "attending_id": encounter.attending_id,
                    "status": encounter.status, "version": encounter.version})
    if encounter.attending_id != target:
        change(encounter, attending_id=target)
        ctx.emit("encounter", encounter.pk, "EncounterAttendingBound", encounter_id=encounter.pk,
                 attending_id=target)
    ctx.set_after({"encounter_id": encounter.pk, "attending_id": encounter.attending_id,
                   "status": encounter.status, "version": encounter.version})
    return encounter_dto(encounter)


def assert_dischargeable(encounter_id, *, actor=SYSTEM):
    obj = get_encounter_raw(encounter_id, actor=actor)
    if obj.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    if obj.discharge_blocked:
        error("DISCHARGE_BLOCKED_409", "离院待办未完成")
    return encounter_dto(obj)


def _close_encounter_locked(ctx, patient, encounter, *, status="CLOSED", ended_at=None, reason="",
                            allow_discharge=False):
    if status == "DISCHARGED" and not allow_discharge:
        error("DISCHARGE_MUST_USE_WORKFLOW_409", "最终离院必须经离院事务完成")
    if status not in ("CLOSED", "CANCELLED", "DISCHARGED"):
        error("ENCOUNTER_STATUS_INVALID_422", "完结状态无效")
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    if encounter.discharge_blocked:
        error("DISCHARGE_BLOCKED_409", "离院待办未完成")
    now = db_now()
    ended = ended_at or now
    if ended > now:
        error("DISCHARGE_TIME_INVALID_422", "结束时间不得晚于当前时间")
    if ended < encounter.created_at:
        error("DISCHARGE_TIME_INVALID_422", "结束时间早于就诊开始")
    if ctx.identity:
        error("FORBIDDEN_403", "就诊完结需要临床员工身份")
    if not ctx.system and not allow_discharge:
        assert_department(ctx, encounter.department_code, STAFF_CLINICAL | STAFF_ADMIN)
        if ctx.role not in STAFF_ADMIN and encounter.attending_id and not same_id(encounter.attending_id, ctx.actor_id):
            if ctx.role != "nurse":
                error("FORBIDDEN_403", "缺少就诊诊疗关系")
    if not ctx.before:
        ctx.set_before({"encounter_id": encounter.pk, "status": encounter.status, "version": encounter.version})
    change(encounter, status=status, ended_at=ended)
    event = {"DISCHARGED": "EncounterDischarged", "CANCELLED": "EncounterCancelled"}.get(
        status, "EncounterClosed")
    ctx.emit("encounter", encounter.pk, event, encounter_id=encounter.pk, patient_id=patient.pk,
             status=status)
    if not ctx.after:
        ctx.set_after({"encounter_id": encounter.pk, "status": encounter.status, "version": encounter.version})
    return encounter


@command
def close_encounter(ctx, encounter_id, status="CLOSED", ended_at=None, reason="", expected_version=None):
    if status == "DISCHARGED":
        error("DISCHARGE_MUST_USE_WORKFLOW_409", "最终离院必须经离院事务完成")
    if status not in ("CLOSED", "CANCELLED"):
        error("ENCOUNTER_STATUS_INVALID_422", "完结状态无效")
    patient, encounter = _locked_pair(encounter_id)
    ctx.set_before({"encounter_id": encounter.pk, "status": encounter.status, "version": encounter.version})
    ctx.set_reason(reason)
    if ActiveBedOccupancy.objects.filter(encounter=encounter).exists():
        error("ENCOUNTER_HAS_ACTIVE_BED_409", "就诊仍有活动床位占用")
    ticket_ids = list(QueueTicket.objects.filter(encounter=encounter).values_list("pk", flat=True))
    tickets = lock_many(QueueTicket, ticket_ids) if ticket_ids else []
    if any(ticket.status in ("CALLED", "IN_CONSULTATION") for ticket in tickets):
        error("ENCOUNTER_HAS_ACTIVE_TICKET_409", "就诊仍有叫号或接诊中票据")
    expect(encounter, expected_version)
    for ticket in tickets:
        if ticket.status == "WAITING":
            change(ticket, status="CANCELLED")
    _close_encounter_locked(ctx, patient, encounter, status=status, ended_at=ended_at, reason=reason,
                            allow_discharge=False)
    return encounter_dto(encounter)


def _start_encounter_locked(ctx, patient, encounter):
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    if encounter.status in ("ACTIVE", "REGISTERED", "PLANNED", "ARRIVED"):
        change(encounter, status="IN_CONSULTATION")
        ctx.emit("encounter", encounter.pk, "EncounterStarted", encounter_id=encounter.pk,
                 patient_id=patient.pk, status="IN_CONSULTATION")
    return encounter


@command
def start_encounter(ctx, encounter_id, expected_version=None):
    patient, encounter = _locked_pair(encounter_id)
    expect(encounter, expected_version)
    if not ctx.system:
        if ctx.identity or not ctx.staff:
            error("FORBIDDEN_403", "开始接诊需要临床员工身份")
        assert_department(ctx, encounter.department_code, STAFF_CLINICAL | STAFF_ADMIN)
        if ctx.role not in STAFF_ADMIN and encounter.attending_id and not same_id(encounter.attending_id, ctx.actor_id):
            if ctx.role != "nurse":
                error("FORBIDDEN_403", "缺少就诊诊疗关系")
    ctx.set_before({"encounter_id": encounter.pk, "status": encounter.status, "version": encounter.version})
    _start_encounter_locked(ctx, patient, encounter)
    ctx.set_after({"encounter_id": encounter.pk, "status": encounter.status, "version": encounter.version})
    return encounter_dto(encounter)


@command
def link_previous_encounter(ctx, encounter_id, previous_encounter_id, expected_version=None):
    current = row(Encounter, encounter_id)
    patient = lock(Patient, current.patient_id)
    rows = lock_many(Encounter, [current.pk, previous_encounter_id])
    by_pk = {obj.pk: obj for obj in rows}
    current = by_pk.get(current.pk) or row(Encounter, current.pk)
    previous = by_pk.get(previous_encounter_id) or row(Encounter, previous_encounter_id)
    if previous.pk == current.pk or previous.patient_id != patient.pk:
        error("ENCOUNTER_LINK_INVALID_422", "既往就诊关联无效")
    if previous.status not in ("CLOSED", "CANCELLED", "DISCHARGED"):
        error("ENCOUNTER_LINK_INVALID_422", "关联就诊尚未完结")
    expect(current, expected_version)
    ctx.set_before({"encounter_id": current.pk, "previous_encounter_id": current.previous_encounter_id,
                    "version": current.version})
    if current.previous_encounter_id != previous.pk:
        change(current, previous_encounter=previous)
        ctx.emit("encounter", current.pk, "EncounterLinked", encounter_id=current.pk,
                 previous_encounter_id=previous.pk)
    ctx.set_after({"encounter_id": current.pk, "previous_encounter_id": current.previous_encounter_id,
                   "version": current.version})
    return encounter_dto(current)


def get_attending(encounter_id, *, actor=SYSTEM):
    obj = get_encounter_raw(encounter_id, actor=actor)
    snapshot = kernel.get_staff_identity_snapshot(obj.attending_id) if obj.attending_id else None
    return {
        "encounter_id": str(obj.pk), "attending_id": str(obj.attending_id) if obj.attending_id else None,
        "attending_name": snapshot["role"] if snapshot else None,
        "department_code": obj.department_code, "status": obj.status,
    }


def get_patient_min(patient_id, *, actor=SYSTEM):
    patient = canonical_patient(row(Patient, patient_id))
    if actor is not None and actor is not SYSTEM:
        ctx = make_context(actor)
        if not ctx.system:
            patient_scope(ctx, patient)
    return {
        "patient_id": str(patient.pk), "mrn": patient.mrn, "name": patient.name,
        "birth_date": patient.birth_date, "sex": patient.sex, "status": patient.status,
        "department_code": patient.department_code, "version": patient.version,
    }


def get_patient_billing_ref(patient_id, *, actor=SYSTEM):
    """财务/审计最小患者引用：仅允许合法财务结算/审计读取最小身份标识。"""
    return get_patient_min(patient_id, actor=actor)


def get_patient_display(patient_id, *, actor=SYSTEM):
    dto = get_patient_min(patient_id, actor=actor)
    name = dto["name"] or ""
    dto["name"] = (name[0] + "*" * max(0, len(name) - 1)) if name else ""
    return dto


def get_department_membership(encounter_id, *, actor=SYSTEM):
    obj = get_encounter_raw(encounter_id, actor=actor)
    snapshot = kernel.get_staff_identity_snapshot(obj.attending_id) if obj.attending_id else None
    return {"encounter_id": str(obj.pk), "department_code": obj.department_code,
            "attending_id": str(obj.attending_id) if obj.attending_id else None,
            "is_physician": bool(snapshot and snapshot["role"] in ("outpatient_doc", "inpatient_doc"))}


def is_in_care_team(encounter_id, staff_id):
    obj = row(Encounter, encounter_id)
    return same_id(obj.attending_id, staff_id)


def is_physician(staff_id):
    snapshot = kernel.get_staff_identity_snapshot(staff_id)
    return bool(snapshot and snapshot["is_active"] and snapshot["role"] in ("outpatient_doc", "inpatient_doc"))


def assert_care_team(encounter_id, staff_id, role=None):
    obj = row(Encounter, encounter_id)
    if not same_id(obj.attending_id, staff_id):
        error("FORBIDDEN_403", "缺少诊疗团队关系")
    if role and role not in STAFF_CLINICAL:
        error("FORBIDDEN_403")
    return True


def ensure_active_encounter(patient_id, department_code="", *, actor=None, idempotency_key=""):
    ctx = make_context(actor)
    patient = canonical_patient(row(Patient, patient_id))
    if not (ctx.staff and ctx.role == "front_desk"):
        patient_scope(ctx, patient)
    active = Encounter.objects.filter(patient=patient, status__in=ACTIVE_ENCOUNTERS).order_by("-created_at").first()
    if active:
        return encounter_dto(active)
    dept = department_code or patient.department_code or (ctx.staff or {}).get("department_code") or ""
    return create_encounter(patient.pk, dept, actor=actor, idempotency_key=idempotency_key)


def bind_inpatient_context(encounter_id=None, actor=None, *, expected_version=None, idempotency_key=""):
    return _bind_inpatient(encounter_id, expected_version, actor=actor, idempotency_key=idempotency_key)


@command
def _bind_inpatient(ctx, encounter_id, expected_version=None):
    patient, encounter = _locked_pair(encounter_id)
    expect(encounter, expected_version)
    if not ctx.system and (ctx.identity or not ctx.staff):
        error("FORBIDDEN_403", "绑定住院上下文需要临床员工身份")
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    ctx.set_before({"encounter_id": encounter.pk, "mode": encounter.mode, "version": encounter.version})
    if encounter.mode not in ("INPATIENT", "OBSERVATION", "EMERGENCY"):
        change(encounter, mode="INPATIENT")
    ctx.emit("encounter", encounter.pk, "EncounterInpatientBound", encounter_id=encounter.pk,
             patient_id=patient.pk, mode=encounter.mode)
    ctx.set_after({"encounter_id": encounter.pk, "mode": encounter.mode, "version": encounter.version})
    return encounter_dto(encounter)
