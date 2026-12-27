"""排班、号源原子扣减、预占与挂号服务。"""

import hmac
import secrets
from datetime import date, datetime, timedelta

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.kernel import facade as kernel

from ..models import (
    DoctorSchedule, Encounter, Patient, QueueTicket, Registration, ScheduleSlot, SlotHold, TriageRecord,
)
from ..models.identity import ACTIVE_ENCOUNTERS
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, STAFF_REGISTRATION, assert_department, assert_relationship, aware_datetime,
    change, command, db_now, error, expect, lock, lock_batch_skip_locked, public, require_system, row,
    text_value, token_hash, uuid_value, validate_department,
)
from .empi import assert_self_patient
from .encounters import _create_encounter_record, _lock_encounter_by_id
from .queue import PRIORITY_BY_LEVEL
from .scheduling_payment import resolve_payment_state
from .scheduling_support import (
    DEFAULT_HOLD_SECONDS, MAX_HOLD_SECONDS, hold_dto, patient_for_ctx, publish_auth, registration_dto, slot_dto,
)




@command
def publish_schedule(ctx, doctor_id, department_code, start_at, end_at, slots=None, capacity=None,
                     room_code="", cancel_before_seconds=0, allow_deferred_payment=False,
                     expected_version=None):
    publish_auth(ctx, department_code)
    validate_department(department_code)
    doctor_snapshot = kernel.get_staff_identity_snapshot(doctor_id, include_department_code=True)
    if (not doctor_snapshot or not doctor_snapshot["is_active"]
            or doctor_snapshot["role"] not in {"outpatient_doc", "inpatient_doc"}
            or doctor_snapshot["department_code"] != department_code):
        error("SCHEDULE_DOCTOR_INVALID_422", "排班医生资格或科室无效")
    start_at = aware_datetime(start_at) if not isinstance(start_at, datetime) else start_at
    end_at = aware_datetime(end_at) if not isinstance(end_at, datetime) else end_at
    if timezone.is_naive(start_at) or timezone.is_naive(end_at) or end_at <= start_at:
        error("SCHEDULE_INVALID_RANGE_422", "排班时间区间无效")
    if DoctorSchedule.objects.filter(
        doctor_id=doctor_id, status__in=("PUBLISHED", "CLOSED"), start_at__lt=end_at, end_at__gt=start_at,
    ).exists():
        error("SCHEDULE_OVERLAP_409", "医生排班时间重叠")
    if slots is None:
        slots = [{"start_at": start_at, "end_at": end_at, "capacity": capacity}]
    if not isinstance(slots, list) or not slots:
        error("SCHEDULE_INVALID_RANGE_422", "排班时段不能为空")
    normalized = []
    seen_slots = set()
    total = 0
    for item in slots:
        if not isinstance(item, dict):
            error("INVALID_REQUEST_422", "时段格式无效")
        s_start = item.get("start_at")
        s_end = item.get("end_at")
        s_start = aware_datetime(s_start)
        s_end = aware_datetime(s_end)
        if s_end <= s_start:
            error("SCHEDULE_INVALID_RANGE_422", "时段区间无效")
        if s_start < start_at or s_end > end_at:
            error("SCHEDULE_INVALID_RANGE_422", "时段超出排班范围")
        cap = item.get("capacity")
        if type(cap) is not int or cap < 0:
            error("INVALID_REQUEST_422", "时段容量无效")
        slot_date = item.get("slot_date") or timezone.localtime(s_start).date()
        if isinstance(slot_date, str):
            try:
                slot_date = date.fromisoformat(slot_date)
            except ValueError:
                error("INVALID_REQUEST_422", "日期格式无效")
        if not isinstance(slot_date, date):
            error("INVALID_REQUEST_422", "日期格式无效")
        key = (s_start, slot_date)
        if key in seen_slots:
            error("SCHEDULE_SLOT_DUPLICATE_409", "时段重复")
        seen_slots.add(key)
        total += cap
        normalized.append({"slot_date": slot_date, "start_at": s_start, "end_at": s_end, "capacity": cap})
    if capacity is not None and type(capacity) is not int:
        error("INVALID_REQUEST_422", "容量无效")
    ctx.set_before({"schedule_id": None, "doctor_id": doctor_id, "department_code": department_code})
    schedule = DoctorSchedule.objects.create(
        doctor_id=doctor_id, department_code=department_code, start_at=start_at, end_at=end_at,
        capacity=total, status="PUBLISHED", room_id=room_code,
        cancel_before_seconds=cancel_before_seconds, allow_deferred_payment=bool(allow_deferred_payment),
    )
    for item in normalized:
        ScheduleSlot.objects.create(schedule=schedule, status="OPEN", **item)
    ctx.emit("schedule", schedule.pk, "SchedulePublished", schedule_id=schedule.pk, doctor_id=doctor_id,
             department_code=department_code, slot_count=len(normalized), capacity=total)
    ctx.set_after({"schedule_id": schedule.pk, "doctor_id": doctor_id, "department_code": department_code,
                   "status": schedule.status, "capacity": schedule.capacity, "version": schedule.version})
    result = public(schedule, "schedule_id", "doctor_id", "department_code", "start_at", "end_at",
                    "capacity", "status", "room_id", "version")
    result["slots"] = [slot_dto(s) for s in schedule.scheduleslot_set.order_by("start_at")]
    return result


@command
def adjust_slot_capacity(ctx, slot_id, capacity, expected_version=None):
    if type(capacity) is not int or capacity < 0:
        error("INVALID_REQUEST_422", "容量无效")
    slot = row(ScheduleSlot, slot_id)
    schedule = lock(DoctorSchedule, slot.schedule_id)
    publish_auth(ctx, schedule.department_code)
    if schedule.status not in ("PUBLISHED", "CLOSED"):
        error("SCHEDULE_NOT_ACTIVE_409", "排班未发布")
    slot = row(ScheduleSlot, slot_id)
    if capacity < slot.used:
        error("CAPACITY_BELOW_USED_409", "容量低于已占用数量")
    expect(slot, expected_version)
    ctx.set_before({"slot_id": slot.pk, "capacity": slot.capacity, "used": slot.used,
                    "version": slot.version, "schedule_id": schedule.pk})
    old_capacity = slot.capacity
    new_schedule_capacity = schedule.capacity - old_capacity + capacity

    def update_slot():
        updated = ScheduleSlot.objects.filter(pk=slot.pk, version=slot.version).update(
            capacity=capacity, version=F("version") + 1, updated_at=db_now(),
        )
        if updated != 1:
            error("VERSION_STALE_409", "时段版本已变化")

    if capacity >= old_capacity:
        change(schedule, capacity=new_schedule_capacity)
        update_slot()
    else:
        update_slot()
        change(schedule, capacity=new_schedule_capacity)
    slot.refresh_from_db()
    ctx.emit("schedule", schedule.pk, "SlotCapacityAdjusted", schedule_id=schedule.pk, slot_id=slot.pk,
             capacity=capacity, used=slot.used)
    ctx.set_after({"slot_id": slot.pk, "capacity": slot.capacity, "used": slot.used,
                   "version": slot.version, "schedule_id": schedule.pk})
    return slot_dto(slot, schedule)


@command
def hold_slot(ctx, slot_id, patient_id=None, channel=None, hold_ttl_seconds=DEFAULT_HOLD_SECONDS,
              device_hash=""):
    if ctx.identity:
        patient = patient_for_ctx(ctx, patient_id)
        ttl = DEFAULT_HOLD_SECONDS if not hold_ttl_seconds else int(hold_ttl_seconds)
    else:
        if not ctx.system and not (ctx.staff and ctx.role in STAFF_REGISTRATION | STAFF_CLINICAL | STAFF_ADMIN):
            error("FORBIDDEN_403", "无权预占号源")
        patient = patient_for_ctx(ctx, patient_id)
        ttl = DEFAULT_HOLD_SECONDS if not hold_ttl_seconds else int(hold_ttl_seconds)
    if ttl < 1 or ttl > MAX_HOLD_SECONDS:
        error("INVALID_REQUEST_422", "预占时长无效")
    slot = row(ScheduleSlot, slot_id)
    schedule_id = slot.schedule_id
    patient = lock(Patient, patient.pk)
    schedule = lock(DoctorSchedule, schedule_id)
    if not ctx.identity and not ctx.system:
        assert_department(
            ctx, schedule.department_code, STAFF_REGISTRATION | STAFF_CLINICAL | STAFF_ADMIN,
            global_roles=("sys_admin", "ops_director", "front_desk"),
        )
    if schedule.status != "PUBLISHED":
        error("SLOT_CLOSED_409", "排班未开放")
    slot = row(ScheduleSlot, slot_id)
    if slot.status != "OPEN":
        error("SLOT_CLOSED_409", "号源已关闭")
    now = db_now()
    if slot.end_at <= now or schedule.end_at <= now:
        error("SLOT_EXPIRED_409", "号源已过期")
    ctx.set_before({"slot_id": slot.pk, "used": slot.used, "capacity": slot.capacity,
                    "schedule_id": schedule.pk, "hold_id": None})
    duplicate = SlotHold.objects.filter(
        slot__schedule_id=schedule.pk, patient=patient, status="ACTIVE",
    ).exists() or Registration.objects.filter(
        slot__schedule_id=schedule.pk, patient=patient, status="BOOKED",
    ).exists()
    if duplicate:
        error("PATIENT_DUPLICATE_BOOKING_409", "同排班已存在有效挂号")
    raw_token = secrets.token_urlsafe(32)
    try:
        hold = SlotHold.objects.create(
            slot=slot, patient=patient, token_hash=token_hash(raw_token),
            expires_at=now + timedelta(seconds=ttl), status="ACTIVE", idempotency_key=ctx.key,
            device_hash=token_hash(str(device_hash)) if device_hash else (
                ctx.identity.device_hash if ctx.identity else ""
            ),
        )
    except IntegrityError:
        error("PATIENT_DUPLICATE_BOOKING_409", "同排班已存在有效挂号")
    if ScheduleSlot.objects.filter(pk=slot.pk, status="OPEN", used__lt=F("capacity")).update(
        used=F("used") + 1, version=F("version") + 1, updated_at=db_now(),
    ) != 1:
        error("QUOTA_EXHAUSTED_409", "号源已耗尽")
    slot.refresh_from_db()
    ctx.emit("slot", schedule.pk, "SlotHeld", hold_id=hold.pk, slot_id=slot.pk, schedule_id=schedule.pk,
             patient_id=patient.pk, expires_at=hold.expires_at)
    ctx.set_after({"slot_id": slot.pk, "used": slot.used, "capacity": slot.capacity,
                   "schedule_id": schedule.pk, "hold_id": hold.pk, "hold_status": hold.status,
                   "expires_at": hold.expires_at})
    result = hold_dto(hold, token=raw_token)
    result["schedule_id"] = str(schedule.pk)
    result["remaining"] = slot.capacity - slot.used
    return result


def _expire_hold_and_release(ctx, hold, slot, schedule):
    updated = SlotHold.objects.filter(pk=hold.pk, status="ACTIVE").update(
        status="EXPIRED", version=F("version") + 1, updated_at=db_now(),
    )
    if updated == 1:
        ScheduleSlot.objects.filter(pk=slot.pk, used__gt=0).update(
            used=F("used") - 1, version=F("version") + 1, updated_at=db_now(),
        )
        ctx.emit("slot", schedule.pk, "SlotHoldExpired", hold_id=hold.pk, slot_id=slot.pk,
                 schedule_id=schedule.pk)


@command
def book_registration(ctx, hold_id, hold_token=None, token=None, encounter_mode="OUTPATIENT",
                      payment_state=None, encounter_id=None, attending_id=None, department_code=None,
                      admission_ref="", payment_receipt_ref="", green_grant_id=None):
    if encounter_mode not in ("OUTPATIENT", "EMERGENCY", "OBSERVATION", "INPATIENT"):
        error("ENCOUNTER_MODE_INVALID_422", "就诊模式无效")
    hold = row(SlotHold, hold_id)
    if ctx.identity:
        patient = patient_for_ctx(ctx, hold.patient_id)
    else:
        if not ctx.system and not (ctx.staff and ctx.role in STAFF_REGISTRATION | STAFF_CLINICAL | STAFF_ADMIN):
            error("FORBIDDEN_403", "无权确认挂号")
        patient = patient_for_ctx(ctx, hold.patient_id)
    raw_token = hold_token if hold_token is not None else token
    if not raw_token or not hmac.compare_digest(hold.token_hash, token_hash(str(raw_token))):
        error("HOLD_TOKEN_INVALID_403", "占位令牌无效")
    if ctx.identity and hold.device_hash and hold.device_hash != ctx.identity.device_hash:
        error("HOLD_TOKEN_INVALID_403", "占位终端指纹不匹配")
    patient = lock(Patient, patient.pk)
    encounter = None
    if encounter_id is not None:
        _p, encounter = _lock_encounter_by_id(encounter_id)
        if encounter.patient_id != patient.pk:
            error("ENCOUNTER_PATIENT_MISMATCH_409", "就诊归属不一致")
        if encounter.status not in ACTIVE_ENCOUNTERS:
            error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    pre_schedule = row(DoctorSchedule, hold.slot.schedule_id)
    slot = row(ScheduleSlot, hold.slot_id)
    now = db_now()
    if slot.end_at <= now or pre_schedule.end_at <= now:
        error("SLOT_EXPIRED_409", "号源已过期")
    hold = row(SlotHold, hold.pk)
    ctx.set_before({"hold_id": hold.pk, "hold_status": hold.status, "slot_id": slot.pk,
                    "slot_used": slot.used, "schedule_next_ticket_no": pre_schedule.next_ticket_no,
                    "encounter_id": encounter.pk if encounter else None, "registration": None})
    if hold.status == "ACTIVE" and hold.expires_at > now and encounter is None:
        dept = department_code or pre_schedule.department_code
        encounter = _create_encounter_record(
            ctx, patient, dept, mode=encounter_mode, status="ACTIVE", attending_id=attending_id,
        )
        encounter = lock(Encounter, encounter.pk)
    schedule = lock(DoctorSchedule, hold.slot.schedule_id)
    if schedule.status != "PUBLISHED":
        error("SLOT_CLOSED_409", "排班未开放")
    slot = row(ScheduleSlot, hold.slot_id)
    now = db_now()
    if slot.end_at <= now or schedule.end_at <= now:
        error("SLOT_EXPIRED_409", "号源已过期")
    hold = row(SlotHold, hold.pk)
    if hold.status != "ACTIVE" or hold.expires_at <= now:
        if hold.status == "ACTIVE":
            if ctx.identity:
                assert_self_patient(ctx, patient)
            _expire_hold_and_release(ctx, hold, slot, schedule)
            ctx.failure = ("HOLD_EXPIRED_409", "挂号占位已过期")
            return {}
        if hold.status == "CONFIRMED":
            error("REG_IDEMPOTENCY_409", "该占位已确认挂号")
        error("HOLD_EXPIRED_409", "挂号占位已失效")
    if encounter is None:
        dept = department_code or schedule.department_code
        encounter = _create_encounter_record(
            ctx, patient, dept, mode=encounter_mode, status="ACTIVE", attending_id=attending_id,
        )
        encounter = lock(Encounter, encounter.pk)
    resolved_payment = resolve_payment_state(
        ctx, payment_state, schedule=schedule, patient=patient, encounter=encounter,
        payment_receipt_ref=payment_receipt_ref, green_grant_id=green_grant_id,
    )
    triage = TriageRecord.objects.filter(
        encounter=encounter, status__in=("TRIAGED", "RE_TRIAGED"),
    ).order_by("-created_at").first()
    pending_triage = bool((encounter.mode == "EMERGENCY" or encounter_mode == "EMERGENCY") and triage is None)
    priority = PRIORITY_BY_LEVEL.get(triage.level, 0) if triage else 0
    ticket_no = schedule.next_ticket_no
    change(schedule, next_ticket_no=ticket_no + 1)
    if Registration.objects.filter(hold=hold).exists():
        error("REG_IDEMPOTENCY_409", "该占位已确认挂号")
    updated = SlotHold.objects.filter(pk=hold.pk, status="ACTIVE", expires_at__gt=now).update(
        status="CONFIRMED", version=F("version") + 1, updated_at=now,
    )
    if updated != 1:
        hold.refresh_from_db()
        if hold.status == "CONFIRMED":
            error("REG_IDEMPOTENCY_409", "该占位已确认挂号")
        error("HOLD_EXPIRED_409", "挂号占位已失效")
    hold.refresh_from_db()
    cancel_until = slot.start_at - timedelta(seconds=schedule.cancel_before_seconds)
    ticket = None
    try:
        with transaction.atomic():
            reg = Registration.objects.create(
                slot=slot, patient=patient, encounter=encounter, hold=hold, ticket_no=ticket_no,
                idempotency_key=ctx.key, status="BOOKED", cancel_until=cancel_until,
                payment_state=resolved_payment,
            )
            if not pending_triage:
                checked_in = now if (
                    encounter.mode == "EMERGENCY"
                    or (slot.start_at <= now <= slot.end_at)
                ) else None
                try:
                    ticket = QueueTicket.objects.create(
                        schedule=schedule, encounter=encounter, patient=patient,
                        department_code=encounter.department_code, ticket_no=ticket_no, priority=priority,
                        enqueued_at=now, status="WAITING", room_id=schedule.room_id,
                        checked_in_at=checked_in,
                    )
                except IntegrityError:
                    error("QUEUE_DUPLICATE_ACTIVE_409", "该就诊已生成有效候诊票")
    except IntegrityError:
        if Registration.objects.filter(hold=hold).exists():
            error("REG_IDEMPOTENCY_409", "该占位已确认挂号")
        error("RESOURCE_CONFLICT_409", "挂号记录冲突")
    ctx.emit("registration", reg.pk, "RegistrationBooked", registration_id=reg.pk,
             encounter_id=encounter.pk, patient_id=patient.pk, slot_id=slot.pk,
             schedule_id=schedule.pk, ticket_id=ticket.pk if ticket else None, ticket_no=ticket_no,
             payment_state=resolved_payment, pending_triage=pending_triage)
    if ticket is not None:
        ctx.emit("registration", reg.pk, "QueueTicketCreated", ticket_id=ticket.pk, ticket_no=ticket_no,
                 encounter_id=encounter.pk, schedule_id=schedule.pk)
    ctx.set_after({"hold_id": hold.pk, "hold_status": hold.status, "registration_id": reg.pk,
                   "registration_status": reg.status, "payment_state": resolved_payment,
                   "slot_id": slot.pk, "slot_used": slot.used, "schedule_next_ticket_no": schedule.next_ticket_no,
                   "encounter_id": encounter.pk, "ticket_id": ticket.pk if ticket else None,
                   "pending_triage": pending_triage})
    result = registration_dto(reg)
    result.update({
        "hold_id": str(hold.pk), "ticket_id": str(ticket.pk) if ticket else None,
        "encounter_id": str(encounter.pk), "pending_triage": pending_triage,
    })
    return result


@command
def cancel_registration(ctx, registration_id, reason="", expected_version=None):
    reg = row(Registration, registration_id)
    patient = lock(Patient, reg.patient_id)
    _patient, encounter = _lock_encounter_by_id(reg.encounter_id)
    schedule = lock(DoctorSchedule, reg.slot.schedule_id)
    if not ctx.system and not ctx.identity:
        assert_relationship(ctx, encounter, STAFF_CLINICAL | STAFF_REGISTRATION | STAFF_ADMIN)
    elif ctx.identity:
        assert_self_patient(ctx, patient)
    reg = row(Registration, registration_id)
    if reg.status == "CANCELLED":
        return registration_dto(reg) | {"released": False, "already_cancelled": True}
    if reg.status != "BOOKED":
        error("REG_VERSION_STALE_409", "挂号状态不允许取消")
    expect(reg, expected_version, "REG_VERSION_STALE_409")
    ctx.set_before({"registration_id": reg.pk, "registration_status": reg.status,
                    "slot_id": reg.slot_id, "used": reg.slot.used})
    reason_code = ctx.set_reason(reason, "REGISTRATION_CANCELLED")
    now = db_now()
    if now > reg.cancel_until:
        error("CANCEL_WINDOW_CLOSED_409", "已超过退号窗口")
    tickets = QueueTicket.objects.filter(schedule=reg.slot.schedule, encounter=reg.encounter)
    if tickets.filter(status__in=("CALLED", "IN_CONSULTATION")).exists():
        error("QUEUE_ALREADY_ENGAGED_409", "候诊票已接诊")
    change(reg, guards={"status": "BOOKED"}, stale="REG_VERSION_STALE_409", status="CANCELLED")
    ScheduleSlot.objects.filter(pk=reg.slot_id, used__gt=0).update(
        used=F("used") - 1, version=F("version") + 1, updated_at=now,
    )
    for ticket in tickets.filter(status="WAITING"):
        change(ticket, status="CANCELLED")
    ctx.emit("registration", reg.pk, "RegistrationCancelled", registration_id=reg.pk,
             encounter_id=reg.encounter_id, patient_id=reg.patient_id, slot_id=reg.slot_id,
             reason_code=reason_code)
    ctx.set_after({"registration_id": reg.pk, "registration_status": reg.status,
                   "slot_id": reg.slot_id, "used": ScheduleSlot.objects.get(pk=reg.slot_id).used})
    return registration_dto(reg) | {"released": True}


@command
def expire_holds(ctx, limit=100):
    require_system(ctx)
    now = db_now()
    if type(limit) is not int or not 1 <= limit <= 200:
        error("INVALID_REQUEST_422", "批大小无效")
    with transaction.atomic():
        holds = lock_batch_skip_locked(SlotHold.objects.filter(status="ACTIVE", expires_at__lte=now), limit)
        if not holds:
            return {"expired": 0, "hold_ids": []}
        expired_ids = []
        for hold in holds:
            updated = SlotHold.objects.filter(pk=hold.pk, status="ACTIVE", expires_at__lte=now).update(
                status="EXPIRED", version=F("version") + 1, updated_at=now,
            )
            if updated != 1:
                continue
            ScheduleSlot.objects.filter(pk=hold.slot_id, used__gt=0).update(
                used=F("used") - 1, version=F("version") + 1, updated_at=now,
            )
            schedule_id = hold.slot.schedule_id
            ctx.emit("slot", schedule_id, "SlotHoldExpired", hold_id=hold.pk, slot_id=hold.slot_id,
                     schedule_id=schedule_id)
            expired_ids.append(str(hold.pk))
    ctx.set_before({"candidate_count": len(holds)})
    ctx.set_after({"expired_count": len(expired_ids), "hold_ids": expired_ids})
    return {"expired": len(expired_ids), "hold_ids": expired_ids}


# 排班查询与关闭命令拆分至独立文件，保持 scheduling.py 聚焦号源写入主流程。
from .scheduling_query import close_schedule, get_schedule, list_available_slots, list_schedules  # noqa: E402

