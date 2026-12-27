"""床位活动占用聚合：单床唯一断言、预留、占用与释放归档。"""

from datetime import timedelta
from uuid import UUID

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q

from ..models import ActiveBedOccupancy, Bed, BedOccupancyHistory, Encounter, Patient
from ..models.identity import ACTIVE_ENCOUNTERS
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, SYSTEM, assert_department, assert_relationship, aware_datetime, change,
    command, database_conflict, db_now, digest, error, expect, lock, lock_many, make_context, public,
    row, text_value, uuid_value, validate_department,
)
from .encounters import assert_encounter_admittable

DEFAULT_RESERVATION_SECONDS = 7200
OUT_OF_SERVICE = ("CLEANING", "MAINTENANCE", "RETIRED")
LIST_CLINICAL_ROLES = {"outpatient_doc", "inpatient_doc", "nurse"}
GLOBAL_READ_ROLES = {"sys_admin", "ops_director", "sec_auditor"}


def _ward_filter(ward_code) -> dict:
    text = str(ward_code or "").strip()
    try:
        return {"ward_id": UUID(text)}
    except (TypeError, ValueError):
        return {"department_code": text}


def resolve_bed_scope(ctx, department_code=None, ward_code=None):
    """按角色/科室/病区解析可见床位：临床仅本科室，管理/审计可全院。"""
    if ctx is None or ctx.system:
        qs = Bed.objects.all()
        if department_code:
            qs = qs.filter(department_code=str(department_code))
        if ward_code:
            qs = qs.filter(**_ward_filter(ward_code))
        return qs
    staff = ctx.staff or {}
    role = staff.get("role")
    dept = str(department_code or "").strip()
    ward = str(ward_code or "").strip()
    if role in GLOBAL_READ_ROLES:
        qs = Bed.objects.all()
        if dept:
            qs = qs.filter(department_code=dept)
        if ward:
            qs = qs.filter(**_ward_filter(ward))
        return qs
    if role not in LIST_CLINICAL_ROLES:
        error("FORBIDDEN_403", "缺少查询范围")
    own = str(staff.get("department_code") or "")
    if not own or (dept and dept != own):
        error("FORBIDDEN_403", "跨科室查询未授权")
    qs = Bed.objects.filter(department_code=own)
    if ward:
        matched = Bed.objects.filter(department_code=own, **_ward_filter(ward))
        if not matched.exists():
            error("FORBIDDEN_403", "跨病区查询未授权")
        qs = qs.filter(**_ward_filter(ward))
    return qs


def resolve_department_scope(ctx, department_code=None, ward_code=None):
    """返回列表查询允许的科室码集合；None 表示全院管理/审计未限定。"""
    if ctx is None or ctx.system:
        if department_code:
            return {str(department_code)}
        if ward_code:
            return set(Bed.objects.filter(**_ward_filter(ward_code)).values_list(
                "department_code", flat=True,
            ))
        return None
    staff = ctx.staff or {}
    role = staff.get("role")
    dept = str(department_code or "").strip()
    ward = str(ward_code or "").strip()
    if role in GLOBAL_READ_ROLES:
        if dept:
            return {dept}
        if ward:
            return set(Bed.objects.filter(**_ward_filter(ward)).values_list(
                "department_code", flat=True,
            ))
        return None
    if role not in LIST_CLINICAL_ROLES:
        error("FORBIDDEN_403", "缺少查询范围")
    own = str(staff.get("department_code") or "")
    if not own or (dept and dept != own):
        error("FORBIDDEN_403", "跨科室查询未授权")
    if ward and not Bed.objects.filter(department_code=own, **_ward_filter(ward)).exists():
        error("FORBIDDEN_403", "跨病区查询未授权")
    return {own}


def occupancy_dto(obj):
    return public(
        obj, "occupancy_id", "patient_id", "encounter_id", "bed_id", "status", "reserved_by",
        "reserved_at", "occupied_at", "expires_at", "admission_ref", "version",
    )


def history_dto(obj):
    return public(
        obj, "history_id", "occupancy_id", "patient_id", "encounter_id", "bed_id", "from_status",
        "to_status", "event_type", "actor_id", "occurred_at", "reason",
    )


def _map_integrity(exc):
    _sqlstate, detail = database_conflict(exc)
    text = str(detail or exc).lower()
    if "patient_id" in text:
        error("PATIENT_ALREADY_ADMITTED_409", "患者已有活动床位占用")
    if "bed_id" in text:
        error("BED_OCCUPIED_409", "床位已被占用")
    if "encounter_id" in text:
        error("ENCOUNTER_OCCUPIED_409", "就诊已有活动床位占用")
    error("RESOURCE_CONFLICT_409", "床位占用约束冲突")


def _bed_auth(ctx, encounter, bed=None):
    if ctx.system:
        return
    if not ctx.staff:
        error("FORBIDDEN_403", "需要临床员工身份")
    assert_relationship(ctx, encounter, STAFF_CLINICAL | STAFF_ADMIN, allow_unassigned=True)
    if bed is not None and ctx.role not in STAFF_ADMIN and bed.department_code != encounter.department_code:
        error("FORBIDDEN_403", "跨病区操作未授权")


def discharge_auth(ctx, encounter):
    """最终离院独立签发授权：仅主管/本科室住院医师或受信 SYSTEM。"""
    if ctx.system:
        return
    if ctx.identity or not ctx.staff:
        error("FORBIDDEN_403", "最终离院需要住院医师身份")
    if ctx.role != "inpatient_doc":
        error("FORBIDDEN_403", "仅住院医师可签发最终离院")
    department = ctx.staff.get("department_code") or ""
    if department != encounter.department_code:
        error("FORBIDDEN_403", "离院签发科室不匹配")
    validate_department(department)


def precheck_discharge(occupancy_id, *, actor):
    """护士/病区预办理只读预检：校验可离院条件，不关闭就诊、不写离院记录。"""
    ctx = make_context(actor)
    occ = row(ActiveBedOccupancy, occupancy_id)
    encounter = row(Encounter, occ.encounter_id)
    bed = row(Bed, occ.bed_id)
    if not ctx.system:
        if ctx.identity or not ctx.staff:
            error("FORBIDDEN_403", "预检需要病区员工身份")
        assert_department(ctx, encounter.department_code, STAFF_CLINICAL | STAFF_ADMIN)
    if occ.status != "OCCUPIED":
        error("OCCUPANCY_NOT_OCCUPIED_409", "仅已占用床位可预检离院")
    if bed.status != "OCCUPIED":
        error("BED_STATE_CONFLICT_409", "床位状态与占用不一致")
    return {
        "occupancy_id": str(occ.pk), "encounter_id": str(encounter.pk),
        "patient_id": str(occ.patient_id), "bed_id": str(bed.pk),
        "occupancy_status": occ.status, "bed_status": bed.status,
        "encounter_status": encounter.status,
        "discharge_blocked": bool(encounter.discharge_blocked),
        "ready": bool(encounter.status in ACTIVE_ENCOUNTERS and not encounter.discharge_blocked),
        "requires_signer_role": "inpatient_doc",
        "read_only": True,
    }


pre_discharge_check = precheck_discharge
nurse_pre_discharge = precheck_discharge


def _lock_patient_encounter_bed(patient_id, encounter_id, bed_id):
    row(Patient, patient_id)
    row(Encounter, encounter_id)
    row(Bed, bed_id)
    patient = lock(Patient, patient_id)
    encounter = lock(Encounter, encounter_id)
    bed = lock(Bed, bed_id)
    if encounter.patient_id != patient.pk:
        error("ENCOUNTER_PATIENT_MISMATCH_409", "就诊患者归属不一致")
    return patient, encounter, bed


def assert_single_active(patient_id=None, bed_id=None, encounter_id=None, exclude_occupancy_id=None):
    qs = ActiveBedOccupancy.objects.all()
    if exclude_occupancy_id is not None:
        qs = qs.exclude(pk=uuid_value(exclude_occupancy_id))
    if encounter_id is not None and qs.filter(encounter_id=uuid_value(encounter_id)).exists():
        error("ENCOUNTER_OCCUPIED_409", "就诊已有活动床位占用")
    if bed_id is not None and qs.filter(bed_id=uuid_value(bed_id)).exists():
        error("BED_OCCUPIED_409", "床位已被占用")
    if patient_id is not None and qs.filter(patient_id=uuid_value(patient_id)).exists():
        error("PATIENT_ALREADY_ADMITTED_409", "患者已有活动床位占用")
    return None


def list_active_occupancies(*, department_code=None, ward_code=None, actor=None):
    ctx = make_context(actor) if actor is not None and actor is not SYSTEM else None
    beds = resolve_bed_scope(ctx, department_code, ward_code)
    rows = (
        ActiveBedOccupancy.objects.filter(bed_id__in=beds.values("pk"))
        .order_by("-occupied_at", "-reserved_at", "-pk")
    )
    return [occupancy_dto(obj) for obj in rows]


def get_active_occupancy(patient_id=None, bed_id=None, encounter_id=None, occupancy_id=None, *,
                         actor=SYSTEM, department_code=None, ward_code=None):
    def _clean(value):
        return None if value is None or (isinstance(value, str) and not value.strip()) else value

    patient_id, bed_id = _clean(patient_id), _clean(bed_id)
    encounter_id, occupancy_id = _clean(encounter_id), _clean(occupancy_id)
    department_code, ward_code = _clean(department_code), _clean(ward_code)
    ctx = make_context(actor) if actor is not None and actor is not SYSTEM else None
    if department_code or ward_code or all(
        value is None for value in (patient_id, bed_id, encounter_id, occupancy_id)
    ):
        return list_active_occupancies(
            department_code=department_code, ward_code=ward_code, actor=actor,
        )

    def _check(pid):
        if ctx is not None and not ctx.system and pid is not None:
            from .empi import patient_scope
            patient = Patient.objects.filter(pk=uuid_value(pid)).first() or row(Patient, pid)
            patient_scope(ctx, patient)

    if occupancy_id is not None:
        obj = row(ActiveBedOccupancy, occupancy_id)
        _check(obj.patient_id)
        return occupancy_dto(obj)
    qs = ActiveBedOccupancy.objects.all()
    if patient_id is not None:
        qs = qs.filter(patient_id=uuid_value(patient_id))
    if bed_id is not None:
        qs = qs.filter(bed_id=uuid_value(bed_id))
    if encounter_id is not None:
        qs = qs.filter(encounter_id=uuid_value(encounter_id))
    obj = qs.first()
    if obj is not None:
        _check(obj.patient_id)
    elif patient_id is not None:
        _check(patient_id)
    return occupancy_dto(obj) if obj else None


def _write_history(ctx, occ, from_status, to_status, event_type, reason="", occurred_at=None):
    now = occurred_at or db_now()
    snapshot = {
        "occupancy_id": str(occ.pk), "patient_id": str(occ.patient_id),
        "encounter_id": str(occ.encounter_id), "bed_id": str(occ.bed_id),
        "status": occ.status, "reserved_by": str(occ.reserved_by) if occ.reserved_by else None,
        "reserved_at": occ.reserved_at.isoformat() if occ.reserved_at else None,
        "occupied_at": occ.occupied_at.isoformat() if occ.occupied_at else None,
        "expires_at": occ.expires_at.isoformat() if occ.expires_at else None,
        "admission_ref": occ.admission_ref, "version": occ.version,
        "from_status": from_status, "to_status": to_status, "event_type": event_type,
    }
    return BedOccupancyHistory.objects.create(
        occupancy_id=occ.pk, patient_id=occ.patient_id, encounter_id=occ.encounter_id, bed_id=occ.bed_id,
        from_status=from_status, to_status=to_status, event_type=event_type,
        actor_id=ctx.actor_id if not ctx.system else None, occurred_at=now,
        reason=text_value(reason, max_length=500, required=False),
        snapshot=snapshot, payload_hash=digest(snapshot, purpose="bed-history"),
    )


def _archive_delete(ctx, occ, to_status, event_type, reason="", occurred_at=None):
    history = _write_history(ctx, occ, occ.status, to_status, event_type, reason, occurred_at)
    deleted, _detail = ActiveBedOccupancy.objects.filter(pk=occ.pk).delete()
    if deleted != 1:
        error("OCCUPANCY_STALE_409", "活动占用已变化")
    return history


def _create_occupancy(ctx, patient, encounter, bed, status, admission_ref="", expires_at=None):
    now = db_now()
    try:
        with transaction.atomic():
            return ActiveBedOccupancy.objects.create(
                patient=patient, encounter=encounter, bed=bed, status=status,
                reserved_by=ctx.actor_id, reserved_at=now,
                occupied_at=now if status == "OCCUPIED" else None, expires_at=expires_at,
                admission_ref=admission_ref,
            )
    except IntegrityError as exc:
        _map_integrity(exc)


def _reserve_locked(ctx, patient, encounter, bed, admission_ref="", expires_at=None):
    assert_encounter_admittable(encounter)
    if bed.status in OUT_OF_SERVICE:
        error("BED_OUT_OF_SERVICE_409", "床位不可用")
    if bed.status != "AVAILABLE":
        error("BED_OCCUPIED_409", "床位已被占用或预留")
    assert_single_active(patient_id=patient.pk, bed_id=bed.pk, encounter_id=encounter.pk)
    now = db_now()
    if expires_at is None:
        ttl = int(getattr(settings, "PATIENT_BED_RESERVATION_SECONDS", DEFAULT_RESERVATION_SECONDS))
        expires_at = now + timedelta(seconds=ttl)
    else:
        expires_at = aware_datetime(expires_at) if isinstance(expires_at, str) else expires_at
        if expires_at <= now:
            error("INVALID_REQUEST_422", "预留时间无效")
    change(bed, guards={"status": "AVAILABLE"}, stale="BED_OCCUPIED_409", status="RESERVED")
    occ = _create_occupancy(ctx, patient, encounter, bed, "RESERVED", admission_ref, expires_at)
    history = _write_history(ctx, occ, "", "RESERVED", "RESERVED_CREATED", admission_ref)
    ctx.emit("bed", bed.pk, "BedReserved", occupancy_id=occ.pk, bed_id=bed.pk, patient_id=patient.pk,
             encounter_id=encounter.pk, status="RESERVED", expires_at=expires_at)
    ctx.emit("bed", bed.pk, "BedStatusChanged", bed_id=bed.pk, from_status="AVAILABLE",
             to_status="RESERVED")
    return occ, history


@command
def reserve_bed(ctx, bed_id, patient_id, encounter_id, admission_ref="", expires_at=None):
    patient, encounter, bed = _lock_patient_encounter_bed(patient_id, encounter_id, bed_id)
    _bed_auth(ctx, encounter, bed)
    ctx.set_before({"bed_id": bed.pk, "bed_status": bed.status, "bed_version": bed.version,
                    "encounter_id": encounter.pk, "occupancy": None})
    occ, history = _reserve_locked(ctx, patient, encounter, bed, admission_ref, expires_at)
    ctx.set_after({"bed_id": bed.pk, "bed_status": bed.status, "bed_version": bed.version,
                   "encounter_id": encounter.pk, "occupancy_id": occ.pk, "occupancy_status": occ.status,
                   "occupancy_version": occ.version})
    return occupancy_dto(occ) | {"history_id": str(history.pk)}


def _occupy_locked(ctx, occ, bed, encounter, admission_ref="", expected_version=None, *, internal=False):
    if not internal:
        expect(occ, expected_version, "OCCUPANCY_STALE_409")
    if occ.status != "RESERVED":
        error("OCCUPANCY_STALE_409", "占用状态不允许确认")
    now = db_now()
    if occ.expires_at is not None and occ.expires_at <= now:
        error("OCCUPANCY_STALE_409", "床位预留已过期")
    if encounter.patient_id != occ.patient_id:
        error("ENCOUNTER_PATIENT_MISMATCH_409", "就诊患者归属不一致")
    assert_encounter_admittable(encounter)
    if bed.status in OUT_OF_SERVICE:
        error("BED_OUT_OF_SERVICE_409", "床位不可用")
    if bed.status != "RESERVED":
        error("BED_STATE_CONFLICT_409", "床位状态与预留不一致")
    change(
        occ, guards={"status": "RESERVED"}, stale="OCCUPANCY_STALE_409", status="OCCUPIED",
        occupied_at=now, admission_ref=admission_ref or occ.admission_ref,
    )
    change(bed, guards={"status": "RESERVED"}, stale="BED_STATE_CONFLICT_409", status="OCCUPIED")
    history = _write_history(ctx, occ, "RESERVED", "OCCUPIED", "OCCUPIED", admission_ref)
    ctx.emit("bed", bed.pk, "BedOccupied", occupancy_id=occ.pk, bed_id=bed.pk,
             patient_id=occ.patient_id, encounter_id=occ.encounter_id, status="OCCUPIED")
    ctx.emit("bed", bed.pk, "BedStatusChanged", bed_id=bed.pk, from_status="RESERVED",
             to_status="OCCUPIED")
    return history


@command
def occupy_bed(ctx, occupancy_id, expected_version=None, admission_ref=""):
    loaded = row(ActiveBedOccupancy, occupancy_id)
    patient = lock(Patient, loaded.patient_id)
    encounter = lock(Encounter, loaded.encounter_id)
    bed = lock(Bed, loaded.bed_id)
    occ = lock(ActiveBedOccupancy, loaded.pk)
    _bed_auth(ctx, encounter, bed)
    ctx.set_before({"occupancy_id": occ.pk, "occupancy_status": occ.status, "occupancy_version": occ.version,
                    "bed_id": bed.pk, "bed_status": bed.status, "encounter_status": encounter.status})
    history = _occupy_locked(ctx, occ, bed, encounter, admission_ref, expected_version)
    ctx.set_after({"occupancy_id": occ.pk, "occupancy_status": occ.status, "occupancy_version": occ.version,
                   "bed_id": bed.pk, "bed_status": bed.status, "encounter_status": encounter.status})
    return occupancy_dto(occ) | {"history_id": str(history.pk)}


@command
def release_bed(ctx, occupancy_id, release_type="", reason="", expected_version=None, bed_status=None):
    loaded = row(ActiveBedOccupancy, occupancy_id)
    patient = lock(Patient, loaded.patient_id)
    encounter = lock(Encounter, loaded.encounter_id)
    bed = lock(Bed, loaded.bed_id)
    occ = lock(ActiveBedOccupancy, loaded.pk)
    _bed_auth(ctx, encounter, bed)
    expect(occ, expected_version, "OCCUPANCY_STALE_409")
    ctx.set_before({"occupancy_id": occ.pk, "occupancy_status": occ.status, "occupancy_version": occ.version,
                    "bed_id": bed.pk, "bed_status": bed.status, "encounter_status": encounter.status})
    ctx.set_reason(reason, release_type or "BED_RELEASED")
    old_status = occ.status
    if old_status not in ("RESERVED", "OCCUPIED"):
        error("OCCUPANCY_STALE_409", "占用状态无效")
    to_status = "CANCELLED" if old_status == "RESERVED" else "RELEASED"
    event_type = "RESERVED_CANCELLED" if old_status == "RESERVED" else "RELEASED"
    now = db_now()
    history = _archive_delete(ctx, occ, to_status, event_type, reason, now)
    new_bed_status = bed_status or ("AVAILABLE" if old_status == "RESERVED" else "CLEANING")
    if new_bed_status not in ("AVAILABLE", "CLEANING", "MAINTENANCE", "RETIRED"):
        error("INVALID_REQUEST_422", "床位目标状态无效")
    change(bed, guards={"status": old_status}, stale="BED_STATE_CONFLICT_409", status=new_bed_status)
    ctx.emit("bed", bed.pk, "BedReleased", occupancy_id=occ.pk, bed_id=bed.pk, patient_id=occ.patient_id,
             encounter_id=occ.encounter_id, status=to_status, history_id=history.pk)
    ctx.emit("bed", bed.pk, "BedStatusChanged", bed_id=bed.pk, from_status=old_status,
             to_status=new_bed_status)
    ctx.set_after({"occupancy_id": occ.pk, "occupancy_status": to_status,
                   "bed_id": bed.pk, "bed_status": bed.status, "bed_version": bed.version,
                   "encounter_id": encounter.pk, "encounter_status": encounter.status})
    return {
        "occupancy_id": str(occ.pk), "patient_id": str(occ.patient_id),
        "encounter_id": str(encounter.pk), "bed_id": str(bed.pk), "status": to_status,
        "history_id": str(history.pk), "bed_status": new_bed_status, "released_at": now,
    }
