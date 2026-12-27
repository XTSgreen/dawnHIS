"""候诊队列、优先排序与叫号租约防双接诊服务。"""

import hmac
import secrets
from datetime import datetime, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Case, Exists, F, IntegerField, Max, OuterRef, Q, Value, When
from django.utils import timezone

from ..models import (
    DoctorSchedule, Encounter, Patient, QueueCallLog, QueueTicket, Registration, TriageRecord,
)
from ..models.identity import ACTIVE_ENCOUNTERS
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, STAFF_REGISTRATION, SYSTEM, assert_department, change,
    command, db_now, error, expect, lock, lock_batch_skip_locked, make_context, public, require_system,
    row, same_id, text_value, token_hash, uuid_value,
)
from .empi import assert_self_patient, canonical_patient, patient_scope
from .encounters import _lock_encounter_by_id, _start_encounter_locked

PRIORITY_BY_LEVEL = {1: 9, 2: 8, 3: 7, 4: 6, 5: 5}
MAX_REQUEUES = 2
STARVATION_SECONDS = 1800


def ticket_dto(ticket, **extra):
    data = public(
        ticket, "ticket_id", "schedule_id", "encounter_id", "patient_id", "department_code", "ticket_no",
        "priority", "enqueued_at", "status", "called_by", "doctor_id", "room_id", "session_id",
        "lease_expires_at", "call_seq", "requeue_count", "checked_in_at", "version",
    )
    data.update(extra)
    return data


def _device_digest(value):
    return token_hash(str(value)) if value else ""


def _queue_auth(ctx, encounter, *, allow_identity=False):
    if ctx.system:
        return
    if ctx.identity:
        if not allow_identity:
            error("FORBIDDEN_403")
        assert_self_patient(ctx, encounter.patient)
        return
    assert_department(
        ctx, encounter.department_code, STAFF_CLINICAL | STAFF_REGISTRATION | STAFF_ADMIN,
        global_roles=("sys_admin", "ops_director", "front_desk"),
    )


def _call_auth(ctx, ticket, encounter):
    if not ctx.staff or ctx.role not in STAFF_CLINICAL | STAFF_ADMIN:
        error("FORBIDDEN_403", "仅当班医护可操作叫号")
    assert_department(ctx, encounter.department_code, STAFF_CLINICAL | STAFF_ADMIN)
    if ctx.role == "nurse":
        return
    if ctx.role != "sys_admin" and ctx.role != "ops_director":
        if ticket.doctor_id and not same_id(ticket.doctor_id, ctx.actor_id):
            error("FORBIDDEN_403", "号票不属于当前医生会话")


def _lock_ticket(ticket_id):
    ticket = row(QueueTicket, ticket_id)
    patient, encounter = _lock_encounter_by_id(ticket.encounter_id)
    ticket = lock(QueueTicket, ticket.pk)
    return patient, encounter, ticket


def _active_triage(encounter):
    return TriageRecord.objects.filter(
        encounter=encounter, status__in=("TRIAGED", "RE_TRIAGED"),
    ).order_by("-created_at", "-pk").first()


def _triage_priority(triage):
    return PRIORITY_BY_LEVEL.get(triage.level, 0) if triage else 0


def _ticket_slot(ticket):
    if not ticket.schedule_id:
        return None
    reg = Registration.objects.filter(
        encounter_id=ticket.encounter_id, slot__schedule_id=ticket.schedule_id,
    ).select_related("slot").first()
    return reg.slot if reg else None


@command
def enqueue_ticket(ctx, encounter_id, schedule_id=None, department_code=None, priority=None,
                   room_code="", ticket_no=None):
    if priority is not None:
        error("PRIORITY_CLIENT_FORBIDDEN_422", "临床优先级由服务端分诊规则确定")
    encounter = row(Encounter, encounter_id)
    _queue_auth(ctx, encounter, allow_identity=True)
    patient, encounter = _lock_encounter_by_id(encounter_id)
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    schedule = None
    if schedule_id is not None:
        schedule = lock(DoctorSchedule, schedule_id)
        if schedule.status != "PUBLISHED":
            error("SCHEDULE_NOT_ACTIVE_409", "排班未开放")
    if QueueTicket.objects.filter(encounter=encounter, status__in=("WAITING", "CALLED", "IN_CONSULTATION")).exists():
        error("QUEUE_DUPLICATE_ACTIVE_409", "该就诊已有活动候诊票")
    if schedule is not None:
        if QueueTicket.objects.filter(schedule=schedule, encounter=encounter).exists():
            error("QUEUE_DUPLICATE_ACTIVE_409", "该排班已生成候诊票")
        if ticket_no is not None:
            if type(ticket_no) is not int or ticket_no < 1:
                error("INVALID_REQUEST_422", "票据号无效")
            number = ticket_no
        else:
            number = schedule.next_ticket_no
        next_no = max(schedule.next_ticket_no, number + 1)
        change(schedule, next_ticket_no=next_no)
        dept = department_code or schedule.department_code
        room = room_code or schedule.room_id
    else:
        if QueueTicket.objects.filter(schedule__isnull=True, encounter=encounter).exists():
            error("QUEUE_DUPLICATE_ACTIVE_409", "该就诊已有候诊票")
        dept = department_code or encounter.department_code
        max_no = QueueTicket.objects.filter(schedule__isnull=True, department_code=dept).aggregate(
            m=Max("ticket_no"))["m"] or 0
        if ticket_no is not None:
            if type(ticket_no) is not int or ticket_no < 1:
                error("INVALID_REQUEST_422", "票据号无效")
            number = ticket_no
        else:
            number = max_no + 1
        room = room_code
    if type(number) is not int or number < 1:
        error("INVALID_REQUEST_422", "票据号无效")
    triage = _active_triage(encounter)
    if encounter.mode == "EMERGENCY" and triage is None:
        error("TRIAGE_REQUIRED_409", "急诊就诊入队前必须完成有效分诊")
    computed_priority = _triage_priority(triage)
    now = db_now()
    checked_in_at = None
    if schedule is None or encounter.mode == "EMERGENCY":
        checked_in_at = now
    elif schedule.start_at <= now <= schedule.end_at:
        checked_in_at = now
    ctx.set_before({"encounter_id": encounter.pk, "encounter_status": encounter.status,
                    "schedule_id": schedule.pk if schedule else None, "ticket": None})
    try:
        with transaction.atomic():
            ticket = QueueTicket.objects.create(
                schedule=schedule, encounter=encounter, patient=patient, department_code=dept,
                ticket_no=number, priority=computed_priority, enqueued_at=now, status="WAITING", room_id=room,
                checked_in_at=checked_in_at,
            )
    except IntegrityError:
        error("QUEUE_DUPLICATE_ACTIVE_409", "候诊票唯一约束冲突")
    ctx.emit("queue", ticket.pk, "QueueTicketCreated", ticket_id=ticket.pk, ticket_no=number,
             encounter_id=encounter.pk, patient_id=patient.pk, schedule_id=schedule.pk if schedule else None,
             department_code=dept, priority=computed_priority)
    ctx.set_after({"encounter_id": encounter.pk, "encounter_status": encounter.status,
                   "ticket_id": ticket.pk, "ticket_status": ticket.status,
                   "priority": ticket.priority, "version": ticket.version})
    return ticket_dto(ticket)


def _bump_ticket(ctx, encounter_id, priority=9):
    """提升候诊票优先级（仅待诊票，不改变临床分诊记录）。"""
    ticket = QueueTicket.objects.filter(
        encounter_id=encounter_id, status="WAITING",
    ).order_by("pk").first()
    if ticket is None:
        return None
    ticket = lock(QueueTicket, ticket.pk)
    if ticket.status != "WAITING":
        return None
    if ticket.priority < priority:
        change(ticket, priority=min(priority, 9))
    return ticket


def _waiting_qs(doctor_id, department_code):
    qs = QueueTicket.objects.filter(status="WAITING")
    if department_code:
        qs = qs.filter(department_code=department_code)
    if doctor_id:
        qs = qs.filter(Q(schedule__isnull=True) | Q(schedule__doctor_id=doctor_id))
    return qs


def _pick_candidate(doctor_id, department_code, now):
    cutoff = now - timedelta(seconds=STARVATION_SECONDS)
    reg_qs = Registration.objects.filter(
        encounter_id=OuterRef("encounter_id"), slot__schedule_id=OuterRef("schedule_id"),
    )
    reg_in_window = reg_qs.filter(slot__start_at__lte=now, slot__end_at__gte=now)
    qs = _waiting_qs(doctor_id, department_code).annotate(
        _has_reg=Exists(reg_qs), _reg_in_window=Exists(reg_in_window),
    ).filter(
        Q(schedule__isnull=True) | Q(encounter__mode="EMERGENCY") | (
            Q(checked_in_at__isnull=False, schedule__start_at__lte=now, schedule__end_at__gte=now)
            & (Q(_has_reg=False) | Q(_reg_in_window=True))
        )
    ).annotate(
        effective_priority=Case(
            When(Q(enqueued_at__lte=cutoff, priority__lt=9), then=Value(9)),
            default=F("priority"), output_field=IntegerField(),
        ),
    )
    return qs.order_by("-effective_priority", "enqueued_at", "ticket_no", "pk").first()


@command
def call_next(ctx, doctor_id=None, room_code="", session_code="", department_code=None, device_hash="",
              lease_seconds=120):
    if ctx.system:
        error("FORBIDDEN_403", "叫号需要工作会话")
    if ctx.role not in STAFF_CLINICAL | STAFF_ADMIN:
        error("FORBIDDEN_403", "仅当班医护可叫号")
    session_id = str(session_code or "").strip()
    fingerprint = str(device_hash or "").strip()
    if not session_id or not fingerprint:
        error("INVALID_REQUEST_422", "叫号需要非空会话与设备指纹")
    doctor = doctor_id or ctx.actor_id
    if ctx.role not in STAFF_ADMIN and not same_id(doctor, ctx.actor_id):
        error("FORBIDDEN_403", "不得代其他医生叫号")
    if ctx.role not in STAFF_ADMIN and department_code and ctx.staff["department_code"] != department_code:
        error("FORBIDDEN_403", "科室范围不匹配")
    dept = department_code or (None if ctx.role in STAFF_ADMIN else ctx.staff["department_code"])
    if type(lease_seconds) is not int or not 5 <= lease_seconds <= 3600:
        error("INVALID_REQUEST_422", "租约时长无效")
    now = db_now()
    candidate = _pick_candidate(doctor, dept, now)
    if candidate is None:
        if _waiting_qs(doctor, dept).exists():
            error("QUEUE_NOT_READY_409", "候诊票尚未到诊签到或未进入接诊时窗")
        error("QUEUE_EMPTY_404", "当前没有候诊患者")
    patient, encounter = _lock_encounter_by_id(candidate.encounter_id)
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    ticket = lock(QueueTicket, candidate.pk)
    if ticket.status != "WAITING":
        error("QUEUE_ALREADY_CALLED_409", "号票已被其他终端叫号")
    if QueueTicket.objects.filter(status__in=("CALLED", "IN_CONSULTATION"), doctor_id=doctor).exists():
        error("DOCTOR_ALREADY_ENGAGED_409", "医生当前已有接诊票据")
    target_room = room_code or ticket.room_id or (ticket.schedule.room_id if ticket.schedule_id else "")
    if target_room and QueueTicket.objects.filter(
        status__in=("CALLED", "IN_CONSULTATION"), room_id=target_room,
    ).exists():
        error("ROOM_ALREADY_ENGAGED_409", "诊室当前已有活动叫号")
    raw_token = secrets.token_urlsafe(32)
    lease_expires_at = now + timedelta(seconds=lease_seconds)
    call_seq = ticket.call_seq + 1
    ctx.set_before({"ticket_id": ticket.pk, "ticket_status": ticket.status,
                    "priority": ticket.priority, "version": ticket.version,
                    "encounter_status": encounter.status})
    try:
        with transaction.atomic():
            change(
                ticket, guards={"status": "WAITING"}, stale="QUEUE_ALREADY_CALLED_409",
                status="CALLED", called_by=ctx.actor_id, doctor_id=doctor, room_id=target_room,
                session_id=session_id, device_hash=_device_digest(fingerprint),
                lease_token_hash=token_hash(raw_token), lease_expires_at=lease_expires_at, call_seq=call_seq,
            )
    except IntegrityError:
        error("DOCTOR_ALREADY_ENGAGED_409", "医生或诊室已被占用")
    QueueCallLog.objects.create(
        ticket=ticket, call_seq=call_seq, actor_id=ctx.actor_id, room_id=target_room,
        called_at=now, outcome="CALLED", lease_expires_at=lease_expires_at,
    )
    ctx.emit("queue", ticket.pk, "QueueCalled", ticket_id=ticket.pk, ticket_no=ticket.ticket_no,
             encounter_id=ticket.encounter_id, room_id=target_room, doctor_id=doctor,
             department_code=ticket.department_code, call_seq=call_seq)
    ctx.set_after({"ticket_id": ticket.pk, "ticket_status": ticket.status, "priority": ticket.priority,
                   "version": ticket.version, "call_seq": ticket.call_seq,
                   "lease_expires_at": ticket.lease_expires_at, "encounter_status": encounter.status})
    return ticket_dto(ticket, lease_token=raw_token, lease_expires_at=lease_expires_at)


@command
def accept_ticket(ctx, ticket_id, lease_token, expected_version=None, doctor_id=None, session_code="",
                  device_hash=""):
    patient, encounter, ticket = _lock_ticket(ticket_id)
    _call_auth(ctx, ticket, encounter)
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    session_id = str(session_code or "").strip()
    fingerprint = str(device_hash or "").strip()
    if not session_id or not fingerprint:
        error("INVALID_REQUEST_422", "接诊需要非空会话与设备指纹")
    now = db_now()
    if ticket.status != "CALLED":
        error("QUEUE_LEASE_LOST_409", "叫号租约已失效")
    if not lease_token or not ticket.lease_token_hash or not hmac.compare_digest(
        ticket.lease_token_hash, token_hash(str(lease_token)),
    ):
        error("QUEUE_TOKEN_INVALID_403", "接诊令牌无效")
    if ticket.lease_expires_at is None or ticket.lease_expires_at <= now:
        error("QUEUE_LEASE_LOST_409", "叫号租约已过期")
    doctor = doctor_id or ctx.actor_id
    if ticket.doctor_id and not same_id(ticket.doctor_id, doctor):
        error("QUEUE_LEASE_LOST_409", "医生会话不匹配")
    if not ticket.session_id or ticket.session_id != session_id:
        error("QUEUE_LEASE_LOST_409", "会话不匹配")
    if not ticket.device_hash or ticket.device_hash != _device_digest(fingerprint):
        error("QUEUE_LEASE_LOST_409", "终端指纹不匹配")
    expect(ticket, expected_version, "QUEUE_STALE_409")
    version = ticket.version
    ctx.set_before({"ticket_id": ticket.pk, "ticket_status": ticket.status,
                    "version": version, "encounter_status": encounter.status,
                    "call_seq": ticket.call_seq})
    updated = QueueTicket.objects.filter(
        pk=ticket.pk, status="CALLED", lease_token_hash=ticket.lease_token_hash,
        called_by=ctx.actor_id, session_id=session_id, device_hash=_device_digest(fingerprint),
        doctor_id=ticket.doctor_id, version=version, lease_expires_at__gt=now,
    ).update(status="IN_CONSULTATION", version=version + 1, updated_at=now,
             lease_token_hash="", lease_expires_at=None)
    if updated != 1:
        error("QUEUE_LEASE_LOST_409", "叫号租约已失效")
    ticket.refresh_from_db()
    ctx.emit("queue", ticket.pk, "QueueAccepted", ticket_id=ticket.pk, ticket_no=ticket.ticket_no,
             encounter_id=ticket.encounter_id, doctor_id=ticket.doctor_id, call_seq=ticket.call_seq,
             status="IN_CONSULTATION")
    _start_encounter_locked(ctx, patient, encounter)
    ctx.set_after({"ticket_id": ticket.pk, "ticket_status": ticket.status,
                   "version": ticket.version, "encounter_status": encounter.status,
                   "call_seq": ticket.call_seq})
    return ticket_dto(ticket, encounter_status=encounter.status, encounter_version=encounter.version)


@command
def skip_ticket(ctx, ticket_id, reason="", lease_token="", expected_version=None):
    patient, encounter, ticket = _lock_ticket(ticket_id)
    _call_auth(ctx, ticket, encounter)
    if ticket.status != "CALLED":
        error("QUEUE_NOT_CALLED_409", "号票不在已呼叫状态")
    now = db_now()
    if (ticket.lease_expires_at is None or ticket.lease_expires_at <= now
            or not lease_token
            or not hmac.compare_digest(ticket.lease_token_hash, token_hash(str(lease_token)))):
        error("QUEUE_LEASE_LOST_409", "叫号租约已失效")
    expect(ticket, expected_version, "QUEUE_STALE_409")
    ctx.set_before({"ticket_id": ticket.pk, "ticket_status": ticket.status, "version": ticket.version})
    reason_code = ctx.set_reason(reason, "QUEUE_SKIPPED")
    change(ticket, guards={"status": "CALLED"}, stale="QUEUE_LEASE_LOST_409", status="SKIPPED",
           lease_token_hash="", lease_expires_at=None)
    ctx.emit("queue", ticket.pk, "QueueSkipped", ticket_id=ticket.pk, ticket_no=ticket.ticket_no,
             encounter_id=ticket.encounter_id, reason_code=reason_code)
    ctx.set_after({"ticket_id": ticket.pk, "ticket_status": ticket.status, "version": ticket.version})
    return ticket_dto(ticket)


@command
def requeue_no_show(ctx, ticket_id, reason="", expected_version=None):
    patient, encounter, ticket = _lock_ticket(ticket_id)
    _queue_auth(ctx, encounter)
    if ticket.status not in ("SKIPPED", "NO_SHOW"):
        error("QUEUE_TERMINAL_409", "号票状态不允许回流")
    if ticket.requeue_count >= MAX_REQUEUES:
        error("QUEUE_TERMINAL_409", "超过最大回流次数")
    expect(ticket, expected_version, "QUEUE_STALE_409")
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    now = db_now()
    triage = TriageRecord.objects.filter(
        encounter=encounter, status__in=("TRIAGED", "RE_TRIAGED"),
    ).order_by("-created_at", "-pk").first()
    if encounter.mode == "EMERGENCY" and triage is None:
        error("TRIAGE_REQUIRED_409", "急诊就诊回流候诊前必须完成有效分诊")
    priority = PRIORITY_BY_LEVEL.get(triage.level, 0) if triage else 0
    ctx.set_before({"ticket_id": ticket.pk, "ticket_status": ticket.status, "version": ticket.version,
                    "priority": ticket.priority})
    reason_code = ctx.set_reason(reason, "QUEUE_REQUEUED")
    change(
        ticket, guards={"status": ticket.status}, stale="QUEUE_TERMINAL_409",
        status="WAITING", enqueued_at=now, requeue_count=ticket.requeue_count + 1,
        priority=priority, lease_token_hash="", lease_expires_at=None, doctor_id=None, room_id="",
        session_id="", device_hash="", called_by=None,
    )
    ctx.emit("queue", ticket.pk, "QueueRequeued", ticket_id=ticket.pk, ticket_no=ticket.ticket_no,
             encounter_id=ticket.encounter_id, requeue_count=ticket.requeue_count,
             reason_code=reason_code)
    ctx.set_after({"ticket_id": ticket.pk, "ticket_status": ticket.status, "version": ticket.version,
                   "priority": ticket.priority, "requeue_count": ticket.requeue_count})
    return ticket_dto(ticket)


@command
def complete_ticket(ctx, ticket_id, expected_version=None, reason=""):
    patient, encounter, ticket = _lock_ticket(ticket_id)
    _call_auth(ctx, ticket, encounter)
    if ticket.status != "IN_CONSULTATION":
        error("QUEUE_NOT_IN_CONSULTATION_409", "号票不在接诊中")
    expect(ticket, expected_version, "QUEUE_STALE_409")
    ctx.set_before({"ticket_id": ticket.pk, "ticket_status": ticket.status, "version": ticket.version,
                    "encounter_status": encounter.status})
    ctx.set_reason(reason, "QUEUE_COMPLETED")
    change(ticket, guards={"status": "IN_CONSULTATION"}, stale="QUEUE_STALE_409",
           status="COMPLETED", lease_token_hash="", lease_expires_at=None)
    ctx.emit("queue", ticket.pk, "QueueCompleted", ticket_id=ticket.pk, ticket_no=ticket.ticket_no,
             encounter_id=ticket.encounter_id, doctor_id=ticket.doctor_id)
    ctx.set_after({"ticket_id": ticket.pk, "ticket_status": ticket.status, "version": ticket.version,
                   "encounter_status": encounter.status})
    return ticket_dto(ticket)


@command
def expire_queue_leases(ctx, limit=100):
    require_system(ctx)
    now = db_now()
    if type(limit) is not int or not 1 <= limit <= 200:
        error("INVALID_REQUEST_422", "批大小无效")
    with transaction.atomic():
        tickets = lock_batch_skip_locked(QueueTicket.objects.filter(
            status="CALLED", lease_expires_at__lte=now,
        ), limit)
        if not tickets:
            return {"expired": 0, "ticket_ids": []}
        expired = []
        for ticket in tickets:
            updated = QueueTicket.objects.filter(
                pk=ticket.pk, status="CALLED", lease_expires_at__lte=now,
            ).update(status="NO_SHOW", lease_token_hash="", lease_expires_at=None,
                     version=F("version") + 1, updated_at=now)
            if updated != 1:
                continue
            ctx.emit("queue", ticket.pk, "QueueLeaseExpired", ticket_id=ticket.pk, ticket_no=ticket.ticket_no,
                     encounter_id=ticket.encounter_id, room_id=ticket.room_id)
            expired.append(str(ticket.pk))
    ctx.set_before({"candidate_count": len(tickets)})
    ctx.set_after({"expired_count": len(expired), "ticket_ids": expired})
    return {"expired": len(expired), "ticket_ids": expired}

