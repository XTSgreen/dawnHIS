"""入床、转床、离院与出院召回编排服务。"""

import time
from datetime import datetime, timedelta

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import F
from django.utils import timezone

from apps.kernel import facade as kernel

from ..models import (
    ActiveBedOccupancy, Bed, BedOccupancyHistory, BedTransfer, DischargeRecall, DischargeRecord, Encounter, Patient,
)
from ..models.identity import ACTIVE_ENCOUNTERS
from .beds import (
    OUT_OF_SERVICE, _archive_delete, _bed_auth, _create_occupancy, _map_integrity, _occupy_locked, _reserve_locked,
    _write_history, assert_single_active, discharge_auth, history_dto, occupancy_dto,
)
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, assert_department, assert_relationship, change, command, db_now, error, expect,
    lock, lock_many, public, row, text_value, uuid_value, validate_attending_id,
)
from .empi import assert_self_patient, canonical_patient, patient_scope
from .encounters import (
    _close_encounter_locked, _create_encounter_record, assert_encounter_admittable, encounter_dto,
    get_encounter_raw,
)

DEFAULT_RECALL_DAYS = 30
ACTIVE_OCCUPANCY = ("RESERVED", "OCCUPIED")
LIVE_RECALL = ("OPEN", "ACCEPTED")


def recall_dto(obj):
    data = public(
        obj, "recall_id", "source_encounter_id", "new_encounter_id", "patient_id", "department_code",
        "recall_type", "reason", "due_at", "status", "version",
    )
    return data


def discharge_dto(obj, **extra):
    data = public(
        obj, "discharge_id", "occupancy_id", "encounter_id", "disposition", "discharged_at", "operator_id",
        **extra,
    )
    data["discharge_record_id"] = data["discharge_id"]
    return data


def transfer_dto(obj, **extra):
    data = public(
        obj, "transfer_id", "source_occupancy_id", "target_occupancy_id", "patient_id", "encounter_id",
        "reason", "operator_id", "version", **extra,
    )
    return data


def _clamp_limit(limit):
    if type(limit) is not int or not 1 <= limit <= 200:
        error("INVALID_REQUEST_422", "批大小无效")
    return limit


def _parse_time(value, *, default=None):
    if value is None:
        return default or db_now()
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            error("INVALID_REQUEST_422", "时间格式无效")
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _recall_auth(ctx, encounter, roles=STAFF_CLINICAL | STAFF_ADMIN):
    if ctx.system:
        return
    if not ctx.staff:
        error("FORBIDDEN_403", "需要授权员工身份")
    assert_relationship(ctx, encounter, roles, allow_unassigned=True)


@command
def admit_to_bed(ctx, patient_id, bed_id, encounter_id=None, encounter_mode="INPATIENT", department_code=None,
                 attending_id=None, admission_ref="", admission_type=None, expires_at=None):
    loaded_patient = canonical_patient(row(Patient, patient_id))
    patient = lock(Patient, loaded_patient.pk)
    if patient.status != "ACTIVE":
        error("EMPI_ALIAS_BROKEN_409", "患者索引不可用")
    encounter = None
    if encounter_id is not None:
        pre_enc = row(Encounter, encounter_id)
        encounter = lock(Encounter, pre_enc.pk)
        if encounter.patient_id != patient.pk:
            error("ENCOUNTER_PATIENT_MISMATCH_409", "就诊患者归属不一致")
        if encounter.status not in ACTIVE_ENCOUNTERS:
            error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
        assert_encounter_admittable(encounter)
    else:
        dept = department_code or (ctx.staff or {}).get("department_code") or patient.department_code
        if not dept:
            error("DEPARTMENT_INVALID_422", "缺少入院科室")
        if not ctx.system:
            if ctx.identity:
                assert_self_patient(ctx, patient)
            else:
                patient_scope(ctx, patient)
                assert_department(ctx, dept, STAFF_CLINICAL | STAFF_ADMIN)
        if attending_id is not None:
            validate_attending_id(attending_id, dept)
        encounter = _create_encounter_record(
            ctx, patient, dept, mode=encounter_mode or "INPATIENT", status="ACTIVE",
            attending_id=attending_id, previous_encounter=None,
        )
        assert_encounter_admittable(encounter)
    pre_bed = row(Bed, bed_id)
    bed = lock(Bed, pre_bed.pk)
    _bed_auth(ctx, encounter, bed)
    if bed.status in OUT_OF_SERVICE:
        error("BED_OUT_OF_SERVICE_409", "床位不可用")
    if bed.status != "AVAILABLE":
        error("BED_OCCUPIED_409", "床位已被占用或预留")
    assert_single_active(patient_id=patient.pk, bed_id=bed.pk, encounter_id=encounter.pk)
    ctx.set_before({"patient_id": patient.pk, "encounter_id": encounter.pk,
                    "encounter_status": encounter.status, "bed_id": bed.pk, "bed_status": bed.status,
                    "occupancy": None})
    occ, reserved_history = _reserve_locked(ctx, patient, encounter, bed, admission_ref, expires_at)
    occupied_history = _occupy_locked(ctx, occ, bed, encounter, admission_ref, None, internal=True)
    ctx.set_after({"patient_id": patient.pk, "encounter_id": encounter.pk,
                   "encounter_status": encounter.status, "bed_id": bed.pk, "bed_status": bed.status,
                   "occupancy_id": occ.pk, "occupancy_status": occ.status, "occupancy_version": occ.version})
    result = occupancy_dto(occ)
    result.update({
        "history_id": str(occupied_history.pk),
        "reserved_history_id": str(reserved_history.pk),
        "bed_status": bed.status,
        "encounter_id": str(encounter.pk),
        "encounter": encounter_dto(encounter),
    })
    return result


def _load_active_occupancy(occupancy_id):
    occ_id = uuid_value(occupancy_id)
    loaded = ActiveBedOccupancy.objects.filter(pk=occ_id).first()
    if loaded is not None:
        return loaded
    archived = (
        DischargeRecord.objects.filter(occupancy_id=occ_id).exists()
        or BedTransfer.objects.filter(source_occupancy_id=occ_id).exists()
    )
    error("OCCUPANCY_STALE_409" if archived else "NOT_FOUND_404",
          "活动占用已归档" if archived else "资源不存在")


def _lock_active_occupancy(loaded):
    try:
        return lock(ActiveBedOccupancy, loaded.pk)
    except kernel.DomainError as exc:
        if exc.code == "lock_row_not_found":
            error("OCCUPANCY_STALE_409", "活动占用已归档")
        raise


@command
def transfer_bed(ctx, occupancy_id, target_bed_id, reason="", expected_version=None, bed_status=None):
    loaded = _load_active_occupancy(occupancy_id)
    target_loaded = row(Bed, target_bed_id)
    old_bed_loaded = row(Bed, loaded.bed_id)
    if target_loaded.pk == old_bed_loaded.pk:
        error("TRANSFER_SAME_BED_422", "目标床位与原床位相同")
    patient = lock(Patient, loaded.patient_id)
    encounter = lock(Encounter, loaded.encounter_id)
    beds = {b.pk: b for b in lock_many(Bed, [old_bed_loaded.pk, target_loaded.pk])}
    old_bed, target_bed = beds[old_bed_loaded.pk], beds[target_loaded.pk]
    occ = _lock_active_occupancy(loaded)
    _bed_auth(ctx, encounter, old_bed)
    if target_bed.department_code != encounter.department_code:
        if not ctx.system and ctx.role not in STAFF_ADMIN:
            error("FORBIDDEN_403", "跨病区转床未授权")
    if occ.status != "OCCUPIED":
        error("OCCUPANCY_STALE_409", "仅已占用的床位可转床")
    expect(occ, expected_version, "OCCUPANCY_STALE_409")
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    assert_encounter_admittable(encounter)
    assert_single_active(bed_id=target_bed.pk, exclude_occupancy_id=occ.pk)
    if target_bed.status in OUT_OF_SERVICE:
        error("TARGET_BED_UNAVAILABLE_409", "目标床位不可用")
    if target_bed.status != "AVAILABLE":
        error("TARGET_BED_UNAVAILABLE_409", "目标床位不可用")
    if old_bed.status != "OCCUPIED":
        error("BED_STATE_CONFLICT_409", "原床位状态冲突")
    reason_text = text_value(reason, max_length=500, required=False) if reason is not None else ""
    ctx.set_before({"occupancy_id": occ.pk, "occupancy_status": occ.status,
                    "source_bed_id": old_bed.pk, "source_bed_status": old_bed.status,
                    "target_bed_id": target_bed.pk, "target_bed_status": target_bed.status,
                    "encounter_id": encounter.pk, "encounter_status": encounter.status})
    ctx.set_reason(reason_text, "TRANSFER_BED")
    now = db_now()
    old_history = _archive_delete(ctx, occ, "RELEASED", "TRANSFER_OUT", reason_text, now)
    old_target_status = bed_status or "CLEANING"
    if old_target_status not in ("CLEANING", "AVAILABLE", "MAINTENANCE"):
        error("INVALID_REQUEST_422", "原床位目标状态无效")
    change(old_bed, guards={"status": "OCCUPIED"}, stale="BED_STATE_CONFLICT_409", status=old_target_status)
    change(target_bed, guards={"status": "AVAILABLE"}, stale="TARGET_BED_UNAVAILABLE_409", status="OCCUPIED")
    new_occ = _create_occupancy(
        ctx, patient, encounter, target_bed, "OCCUPIED", admission_ref=occ.admission_ref, expires_at=None,
    )
    new_history = _write_history(ctx, new_occ, "", "OCCUPIED", "TRANSFER_IN", reason_text, now)
    try:
        with transaction.atomic():
            transfer = BedTransfer.objects.create(
                source_occupancy_id=occ.pk, target_occupancy_id=new_occ.pk, patient=patient,
                encounter=encounter, reason=reason_text, operator_id=ctx.actor_id,
                idempotency_key=ctx.key,
            )
    except IntegrityError as exc:
        _map_integrity(exc)
        error("RESOURCE_CONFLICT_409", "转床记录冲突")
    ctx.emit("bed", target_bed.pk, "BedTransferred", transfer_id=transfer.pk, patient_id=patient.pk,
             encounter_id=encounter.pk, source_occupancy_id=occ.pk, target_occupancy_id=new_occ.pk,
             from_bed_id=old_bed.pk, to_bed_id=target_bed.pk, old_history_id=old_history.pk)
    ctx.emit("bed", target_bed.pk, "BedStatusChanged", bed_id=old_bed.pk, from_status="OCCUPIED",
             to_status=old_target_status)
    ctx.emit("bed", target_bed.pk, "BedStatusChanged", bed_id=target_bed.pk, from_status="AVAILABLE",
             to_status="OCCUPIED")
    ctx.set_after({"occupancy_id": new_occ.pk, "occupancy_status": new_occ.status,
                   "source_bed_id": old_bed.pk, "source_bed_status": old_bed.status,
                   "target_bed_id": target_bed.pk, "target_bed_status": target_bed.status,
                   "encounter_id": encounter.pk, "encounter_status": encounter.status})
    result = occupancy_dto(new_occ)
    result.update({
        "transfer_id": str(transfer.pk),
        "old_occupancy_id": str(occ.pk),
        "old_history_id": str(old_history.pk),
        "history_id": str(old_history.pk),
        "new_history_id": str(new_history.pk),
        "old_bed_id": str(old_bed.pk),
        "target_bed_id": str(target_bed.pk),
        "old_bed_status": old_target_status,
        "bed_status": target_bed.status,
        "version": transfer.version,
    })
    return result


@command
def discharge_patient(ctx, occupancy_id, disposition="HOME", discharged_at=None, expected_version=None,
                      reason="", discharge_time=None):
    loaded = _load_active_occupancy(occupancy_id)
    patient = lock(Patient, loaded.patient_id)
    encounter = lock(Encounter, loaded.encounter_id)
    bed = lock(Bed, loaded.bed_id)
    occ = _lock_active_occupancy(loaded)
    discharge_auth(ctx, encounter)
    if not ctx.system and bed.department_code != encounter.department_code:
        error("FORBIDDEN_403", "跨病区离院未授权")
    if occ.status != "OCCUPIED":
        error("OCCUPANCY_NOT_OCCUPIED_409", "仅已占用床位可办理离院")
    expect(occ, expected_version, "OCCUPANCY_STALE_409")
    if encounter.patient_id != patient.pk:
        error("ENCOUNTER_PATIENT_MISMATCH_409", "就诊患者归属不一致")
    if encounter.discharge_blocked:
        error("DISCHARGE_BLOCKED_409", "离院待办未完成")
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    if bed.status != "OCCUPIED":
        error("BED_STATE_CONFLICT_409", "床位状态与占用不一致")
    now = db_now()
    requested = discharge_time if discharge_time is not None else discharged_at
    discharge_at = _parse_time(requested, default=now)
    if discharge_at > now:
        error("DISCHARGE_TIME_INVALID_422", "离院时间不得晚于当前时间")
    if connection.vendor == "sqlite":
        occ_start = occ.occupied_at or occ.reserved_at
        safe = now.replace(microsecond=(now.microsecond // 1000) * 1000) - timedelta(milliseconds=1)
        if requested is None and (safe < encounter.created_at or (occ_start is not None and safe < occ_start)):
            time.sleep(0.01)
            now = db_now()
            safe = now.replace(microsecond=(now.microsecond // 1000) * 1000) - timedelta(milliseconds=1)
        if discharge_at > safe:
            discharge_at = safe
    occ_start = occ.occupied_at or occ.reserved_at
    if occ_start is not None and discharge_at < occ_start:
        error("DISCHARGE_TIME_INVALID_422", "离院时间早于占用开始时间")
    disposition_text = text_value(disposition or "HOME", max_length=32)
    reason_text = text_value(reason, max_length=500, required=False) if reason is not None else ""
    ctx.set_before({"occupancy_id": occ.pk, "occupancy_status": occ.status,
                    "encounter_id": encounter.pk, "encounter_status": encounter.status,
                    "encounter_version": encounter.version, "bed_id": bed.pk, "bed_status": bed.status})
    ctx.set_reason(reason_text or disposition_text, "PATIENT_DISCHARGED")
    try:
        record = DischargeRecord.objects.create(
            occupancy_id=occ.pk, encounter=encounter, disposition=disposition_text,
            discharged_at=discharge_at, operator_id=ctx.actor_id,
        )
    except IntegrityError as exc:
        _map_integrity(exc)
        error("RESOURCE_CONFLICT_409", "离院记录冲突")
    history = _archive_delete(ctx, occ, "RELEASED", "DISCHARGE", reason_text or disposition_text, now)
    _close_encounter_locked(
        ctx, patient, encounter, status="DISCHARGED", ended_at=discharge_at, reason=reason_text,
        allow_discharge=True,
    )
    change(bed, guards={"status": "OCCUPIED"}, stale="BED_STATE_CONFLICT_409", status="CLEANING")
    ctx.emit("bed", bed.pk, "PatientDischarged", discharge_id=record.pk, occupancy_id=occ.pk,
             encounter_id=encounter.pk, patient_id=patient.pk, bed_id=bed.pk,
             disposition=disposition_text, discharged_at=discharge_at)
    ctx.emit("bed", bed.pk, "EncounterContextCleared", encounter_id=encounter.pk, patient_id=patient.pk,
             occupancy_id=occ.pk, bed_id=bed.pk, discharge_id=record.pk)
    ctx.emit("bed", bed.pk, "BedReleased", occupancy_id=occ.pk, bed_id=bed.pk, patient_id=patient.pk,
             encounter_id=encounter.pk, status="RELEASED", history_id=history.pk)
    ctx.set_after({"occupancy_id": occ.pk, "occupancy_status": "RELEASED",
                   "encounter_id": encounter.pk, "encounter_status": encounter.status,
                   "encounter_version": encounter.version, "bed_id": bed.pk, "bed_status": bed.status,
                   "discharge_id": record.pk, "disposition": disposition_text})
    result = discharge_dto(record)
    result.update({
        "occupancy_id": str(occ.pk),
        "encounter_id": str(encounter.pk),
        "patient_id": str(patient.pk),
        "bed_id": str(bed.pk),
        "bed_status": bed.status,
        "history_id": str(history.pk),
        "status": "RELEASED",
        "encounter_status": encounter.status,
    })
    return result


# 出院召回子域按需懒加载导出，保持 bed_lifecycle.py 作为统一入口且避免循环导入。
_BED_RECALL_EXPORTS = frozenset({
    "cancel_recall", "create_discharge_recall", "expire_bed_reservations", "expire_recalls",
    "list_occupancy_history", "list_recalls", "recall_admit",
})


def __getattr__(name):
    if name in _BED_RECALL_EXPORTS:
        from . import bed_recall
        return getattr(bed_recall, name)
    raise AttributeError(name)

