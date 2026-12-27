"""出院召回与床位保留超时回收服务。"""

from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F

from apps.kernel import facade as kernel

from ..models import ActiveBedOccupancy, Bed, BedOccupancyHistory, DischargeRecall, Encounter, Patient
from .beds import (
    OUT_OF_SERVICE, _archive_delete, _bed_auth, _occupy_locked, _reserve_locked, assert_single_active,
    occupancy_dto, resolve_department_scope,
)
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, SYSTEM, assert_relationship, aware_datetime, change, command, db_now, error, expect,
    lock, lock_batch_skip_locked, make_context, public, require_system, row, text_value, uuid_value,
    validate_department,
)
from .empi import canonical_patient, patient_scope
from .encounters import _create_encounter_record, assert_encounter_admittable
from .bed_lifecycle import (
    DEFAULT_RECALL_DAYS, LIVE_RECALL, _clamp_limit, _parse_time, _recall_auth, recall_dto,
)


def history_dto_brief(obj):
    return public(obj, "history_id", "occupancy_id", "patient_id", "encounter_id", "bed_id",
                  "from_status", "to_status", "event_type", "actor_id", "occurred_at", "reason")


@command
def create_discharge_recall(ctx, source_encounter_id, reason, recall_type="FOLLOW_UP", department_code=None,
                            due_at=None, window_days=None):
    source = row(Encounter, source_encounter_id)
    _recall_auth(ctx, source)
    patient = lock(Patient, source.patient_id)
    source = lock(Encounter, source.pk)
    if source.patient_id != patient.pk:
        error("ENCOUNTER_PATIENT_MISMATCH_409", "就诊患者归属不一致")
    if source.status != "DISCHARGED":
        error("ENCOUNTER_NOT_DISCHARGED_409", "仅已离院就诊可创建召回单")
    if ActiveBedOccupancy.objects.filter(patient=patient).exists():
        error("RECALL_PATIENT_OCCUPIED_409", "患者仍在院，不能创建出院召回")
    live = DischargeRecall.objects.filter(
        patient=patient, source_encounter=source, status__in=LIVE_RECALL,
    ).exists()
    if live:
        error("RECALL_DUPLICATE_OPEN_409", "该就诊已存在活动召回单")
    now = db_now()
    if due_at is not None:
        due = _parse_time(due_at)
        if due <= now:
            error("RECALL_WINDOW_INVALID_422", "召回窗口必须晚于当前时间")
    else:
        days = window_days if window_days is not None else int(
            getattr(settings, "PATIENT_RECALL_WINDOW_DAYS", DEFAULT_RECALL_DAYS)
        )
        if type(days) is not int or not 1 <= days <= 365:
            error("RECALL_WINDOW_INVALID_422", "召回窗口无效")
        due = now + timedelta(days=days)
    recall_type_text = text_value(recall_type or "FOLLOW_UP", max_length=32)
    dept = department_code or source.department_code
    validate_department(dept)
    ctx.set_before({"source_encounter_id": source.pk, "source_status": source.status, "recall": None})
    ctx.set_reason(reason, "RECALL_CREATED")
    try:
        with transaction.atomic():
            recall = DischargeRecall.objects.create(
                source_encounter=source, new_encounter=None, patient=patient, department_code=dept,
                recall_type=recall_type_text, reason=text_value(reason, max_length=500), due_at=due,
                status="OPEN",
            )
    except IntegrityError:
        error("RECALL_DUPLICATE_OPEN_409", "该就诊已存在活动召回单")
    ctx.emit("encounter", source.pk, "DischargeRecallCreated", recall_id=recall.pk,
             source_encounter_id=source.pk, patient_id=patient.pk, department_code=dept,
             recall_type=recall_type_text, due_at=due)
    ctx.set_after({"source_encounter_id": source.pk, "recall_id": recall.pk, "recall_status": recall.status,
                   "patient_id": patient.pk, "department_code": dept, "version": recall.version})
    return recall_dto(recall)


def _check_recall_admit_state(recall, now):
    if recall.status == "EXPIRED" or (recall.status in LIVE_RECALL and recall.due_at <= now):
        error("RECALL_EXPIRED_409", "召回单已过期")
    if recall.status not in LIVE_RECALL:
        error("RECALL_ALREADY_CLOSED_409", "召回单已关闭")
    if recall.due_at <= now:
        error("RECALL_EXPIRED_409", "召回单已过期")


@command
def recall_admit(ctx, recall_id, bed_id, new_encounter_id=None, encounter_id=None, admission_ref="",
                 encounter_mode="INPATIENT", department_code=None, attending_id=None):
    if new_encounter_id is not None or encounter_id is not None:
        error("RECALL_ENCOUNTER_INVALID_422", "召回入床必须由系统新建专用就诊，禁止绑定既有就诊")
    loaded_recall = row(DischargeRecall, recall_id)
    pre_patient = canonical_patient(row(Patient, loaded_recall.patient_id))
    patient = lock(Patient, pre_patient.pk)
    now = db_now()
    _check_recall_admit_state(loaded_recall, now)
    if loaded_recall.new_encounter_id is not None:
        error("RECALL_ENCOUNTER_MISMATCH_409", "召回单已绑定就诊")
    pre_source = row(Encounter, loaded_recall.source_encounter_id)
    source = lock(Encounter, pre_source.pk)
    if source.status != "DISCHARGED":
        error("ENCOUNTER_NOT_DISCHARGED_409", "原就诊未离院")
    if source.patient_id != patient.pk:
        error("ENCOUNTER_PATIENT_MISMATCH_409", "召回患者归属不一致")
    try:
        assert_single_active(patient_id=patient.pk)
    except kernel.DomainError as exc:
        if exc.code == "PATIENT_ALREADY_ADMITTED_409":
            error("RECALL_PATIENT_OCCUPIED_409", "患者仍有活动床位占用")
        raise
    dept = department_code or loaded_recall.department_code or source.department_code
    mode = encounter_mode or "INPATIENT"
    if mode not in ("INPATIENT", "OBSERVATION", "EMERGENCY"):
        error("ENCOUNTER_MODE_INVALID_422", "召回就诊模式不可占用床位")
    attend = attending_id
    if attend is None and ctx.staff and ctx.role in ("outpatient_doc", "inpatient_doc"):
        attend = ctx.actor_id
    if attend is None:
        attend = source.attending_id
    ctx.set_before({"recall_id": loaded_recall.pk, "recall_status": loaded_recall.status,
                    "source_encounter_id": source.pk, "patient_id": patient.pk})
    ctx.set_reason("", "RECALL_ADMITTED")
    new_encounter = _create_encounter_record(
        ctx, patient, dept, mode=mode, status="ACTIVE", attending_id=attend,
        previous_encounter=source,
    )
    assert_encounter_admittable(new_encounter)
    pre_bed = row(Bed, bed_id)
    bed = lock(Bed, pre_bed.pk)
    _bed_auth(ctx, new_encounter, bed)
    if bed.status in OUT_OF_SERVICE:
        error("BED_OUT_OF_SERVICE_409", "床位不可用")
    if bed.status != "AVAILABLE":
        error("BED_OCCUPIED_409", "床位已被占用或预留")
    assert_single_active(patient_id=patient.pk, bed_id=bed.pk, encounter_id=new_encounter.pk)
    recall = row(DischargeRecall, recall_id)
    _check_recall_admit_state(recall, now)
    change(
        recall, guards={"status": recall.status}, stale="RECALL_ALREADY_CLOSED_409",
        status="ACCEPTED", new_encounter=new_encounter,
    )
    try:
        occ, reserved_history = _reserve_locked(ctx, patient, new_encounter, bed, admission_ref, None)
    except kernel.DomainError as exc:
        if exc.code == "PATIENT_ALREADY_ADMITTED_409":
            error("RECALL_PATIENT_OCCUPIED_409", "患者仍有活动床位占用")
        raise
    occupied_history = _occupy_locked(ctx, occ, bed, new_encounter, admission_ref, None, internal=True)
    change(recall, guards={"status": "ACCEPTED"}, stale="RECALL_ALREADY_CLOSED_409", status="ADMITTED")
    change(recall, guards={"status": "ADMITTED"}, stale="RECALL_ALREADY_CLOSED_409", status="CLOSED")
    ctx.emit("encounter", new_encounter.pk, "RecallAdmitted", recall_id=recall.pk,
             source_encounter_id=source.pk, new_encounter_id=new_encounter.pk, occupancy_id=occ.pk,
             patient_id=patient.pk, bed_id=bed.pk)
    ctx.set_after({"recall_id": recall.pk, "recall_status": recall.status,
                   "source_encounter_id": source.pk, "new_encounter_id": new_encounter.pk,
                   "new_encounter_status": new_encounter.status, "previous_encounter_id": source.pk,
                   "patient_id": patient.pk, "occupancy_id": occ.pk, "occupancy_status": occ.status,
                   "bed_id": bed.pk, "bed_status": bed.status})
    result = occupancy_dto(occ)
    result.update({
        "history_id": str(occupied_history.pk),
        "reserved_history_id": str(reserved_history.pk),
        "recall_id": str(recall.pk),
        "recall_status": recall.status,
        "source_encounter_id": str(source.pk),
        "new_encounter_id": str(new_encounter.pk),
        "bed_status": bed.status,
    })
    return result


@command
def cancel_recall(ctx, recall_id, reason="", expected_version=None):
    loaded = row(DischargeRecall, recall_id)
    source = row(Encounter, loaded.source_encounter_id)
    _recall_auth(ctx, source)
    patient = lock(Patient, loaded.patient_id)
    source = lock(Encounter, source.pk)
    recall = row(DischargeRecall, recall_id)
    if recall.status not in LIVE_RECALL:
        error("RECALL_ALREADY_CLOSED_409", "召回单已处于终态")
    expect(recall, expected_version, "RECALL_VERSION_STALE_409")
    reason_text = text_value(reason, max_length=500, required=False) if reason is not None else ""
    reason_code = ctx.set_reason(reason_text, "RECALL_CANCELLED")
    ctx.set_before({"recall_id": recall.pk, "status": recall.status, "version": recall.version,
                    "source_encounter_id": source.pk})
    change(
        recall, guards={"status": recall.status}, stale="RECALL_ALREADY_CLOSED_409",
        status="CANCELLED",
    )
    ctx.emit("encounter", source.pk, "DischargeRecallCancelled", recall_id=recall.pk,
             source_encounter_id=source.pk, patient_id=patient.pk, reason_code=reason_code)
    ctx.set_after({"recall_id": recall.pk, "status": recall.status, "version": recall.version,
                   "source_encounter_id": source.pk})
    return recall_dto(recall)


@command
def expire_recalls(ctx, limit=100):
    require_system(ctx)
    now = db_now()
    limit = _clamp_limit(limit)
    with transaction.atomic():
        recalls = lock_batch_skip_locked(DischargeRecall.objects.filter(
            status__in=LIVE_RECALL, due_at__lte=now,
        ), limit)
        if not recalls:
            return {"expired": 0, "recall_ids": []}
        expired = []
        for recall in recalls:
            updated = DischargeRecall.objects.filter(
                pk=recall.pk, status__in=LIVE_RECALL, due_at__lte=now,
            ).update(status="EXPIRED", version=F("version") + 1, updated_at=now)
            if updated != 1:
                continue
            ctx.emit("encounter", recall.source_encounter_id, "DischargeRecallExpired",
                     recall_id=recall.pk, source_encounter_id=recall.source_encounter_id,
                     patient_id=recall.patient_id)
            expired.append(str(recall.pk))
    ctx.set_before({"candidate_count": len(recalls)})
    ctx.set_after({"expired_count": len(expired), "recall_ids": expired})
    return {"expired": len(expired), "recall_ids": expired}


@command
def expire_bed_reservations(ctx, limit=100):
    require_system(ctx)
    now = db_now()
    limit = _clamp_limit(limit)
    expired = []
    with transaction.atomic():
        rows = lock_batch_skip_locked(ActiveBedOccupancy.objects.filter(
            status="RESERVED", expires_at__lte=now,
        ), limit)
        for occ in rows:
            if occ.status != "RESERVED" or occ.expires_at is None or occ.expires_at > now:
                continue
            bed = Bed.objects.filter(pk=occ.bed_id).first()
            if bed is None:
                continue
            history = _archive_delete(ctx, occ, "CANCELLED", "RESERVED_EXPIRED", "预留超时", now)
            if bed.status != "RESERVED":
                error("BED_STATE_CONFLICT_409", "床位状态与预留不一致")
            change(bed, guards={"status": "RESERVED"}, stale="BED_STATE_CONFLICT_409", status="AVAILABLE")
            ctx.emit("bed", bed.pk, "BedReservationExpired", occupancy_id=occ.pk, bed_id=bed.pk,
                     patient_id=occ.patient_id, encounter_id=occ.encounter_id, history_id=history.pk)
            ctx.emit("bed", bed.pk, "BedStatusChanged", bed_id=bed.pk, from_status="RESERVED",
                     to_status="AVAILABLE")
            expired.append(str(occ.pk))
    ctx.set_before({"candidate_count": len(rows)})
    ctx.set_after({"expired_count": len(expired), "occupancy_ids": expired})
    return {"expired": len(expired), "occupancy_ids": expired}


def _read_scope_check(ctx, *, patient_id=None, encounter_id=None, occupancy_id=None):
    if ctx.system:
        return
    if patient_id is not None:
        patient_scope(ctx, Patient.objects.filter(pk=uuid_value(patient_id)).first() or row(Patient, patient_id))
        return
    if encounter_id is not None:
        from .encounters import get_encounter_raw
        obj = get_encounter_raw(encounter_id)
        patient_scope(ctx, obj.patient)
        return
    if occupancy_id is not None:
        occ = ActiveBedOccupancy.objects.filter(pk=uuid_value(occupancy_id)).first()
        if occ is not None:
            patient_scope(ctx, occ.patient)
            return
        hist = BedOccupancyHistory.objects.filter(occupancy_id=uuid_value(occupancy_id)).first()
        if hist is not None:
            patient_scope(ctx, hist.patient)
            return
    if ctx.staff and ctx.role in STAFF_ADMIN:
        return
    error("FORBIDDEN_403", "缺少查询范围")


def _read_ctx(actor):
    if actor is None or actor is SYSTEM:
        return make_context(SYSTEM)
    return make_context(actor)


def list_occupancy_history(*, patient_id=None, encounter_id=None, occupancy_id=None, limit=100, actor=None):
    ctx = _read_ctx(actor)
    _read_scope_check(ctx, patient_id=patient_id, encounter_id=encounter_id, occupancy_id=occupancy_id)
    qs = BedOccupancyHistory.objects.all()
    if patient_id is not None:
        qs = qs.filter(patient_id=uuid_value(patient_id))
    if encounter_id is not None:
        qs = qs.filter(encounter_id=uuid_value(encounter_id))
    if occupancy_id is not None:
        qs = qs.filter(occupancy_id=uuid_value(occupancy_id))
    return [history_dto_brief(obj) for obj in qs.order_by("-occurred_at", "-pk")[:min(int(limit), 500)]]


def list_recalls(*, patient_id=None, source_encounter_id=None, status=None, limit=100, actor=None,
                 department_code=None, ward_code=None):
    ctx = _read_ctx(actor)
    exact = patient_id not in (None, "") or source_encounter_id not in (None, "")
    depts = None
    if exact:
        _read_scope_check(ctx, patient_id=patient_id, encounter_id=source_encounter_id)
        role = (ctx.staff or {}).get("role") if not ctx.system else ""
        if department_code or ward_code or role in {"outpatient_doc", "inpatient_doc", "nurse"}:
            depts = resolve_department_scope(ctx, department_code, ward_code)
    else:
        depts = resolve_department_scope(ctx, department_code, ward_code)
    qs = DischargeRecall.objects.all()
    if depts is not None:
        qs = qs.filter(source_encounter__department_code__in=depts)
    if patient_id not in (None, ""):
        qs = qs.filter(patient_id=uuid_value(patient_id))
    if source_encounter_id not in (None, ""):
        qs = qs.filter(source_encounter_id=uuid_value(source_encounter_id))
    if status is not None:
        qs = qs.filter(status=str(status))
    return [recall_dto(obj) for obj in qs.order_by("-created_at", "-pk")[:min(int(limit), 500)]]

