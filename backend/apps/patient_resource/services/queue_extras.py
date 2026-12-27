"""候诊队列兼容门面：分诊优先级读取、人工提权与受控更新路由。"""

from ..models import Encounter, QueueTicket, TriageRecord
from ..models.identity import ACTIVE_ENCOUNTERS
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, SYSTEM, change, command, db_now, error, make_context, row,
    uuid_value,
)
from .queue import (
    PRIORITY_BY_LEVEL, _call_auth, _lock_ticket, _queue_auth, _ticket_slot, complete_ticket,
    enqueue_ticket, requeue_no_show, skip_ticket, ticket_dto,
)


@command
def check_in_ticket(ctx, ticket_id):
    _patient, encounter, ticket = _lock_ticket(ticket_id)
    _queue_auth(ctx, encounter, allow_identity=True)
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    if ticket.status != "WAITING":
        error("QUEUE_NOT_WAITING_409", "仅待诊号票可到诊签到")
    if ticket.checked_in_at is not None:
        return ticket_dto(ticket, already_checked_in=True)
    now = db_now()
    if ticket.schedule_id:
        slot = _ticket_slot(ticket)
        start = slot.start_at if slot is not None else ticket.schedule.start_at
        end = slot.end_at if slot is not None else ticket.schedule.end_at
        if not (start <= now <= end):
            error("QUEUE_CHECKIN_WINDOW_CLOSED_409", "当前不在预约接诊时窗")
    ctx.set_before({"ticket_id": ticket.pk, "ticket_status": ticket.status,
                    "checked_in_at": ticket.checked_in_at, "version": ticket.version})
    change(ticket, checked_in_at=now)
    ctx.emit("queue", ticket.pk, "QueueCheckedIn", ticket_id=ticket.pk, ticket_no=ticket.ticket_no,
             encounter_id=ticket.encounter_id, checked_in_at=now)
    ctx.set_after({"ticket_id": ticket.pk, "ticket_status": ticket.status,
                   "checked_in_at": ticket.checked_in_at, "version": ticket.version})
    return ticket_dto(ticket)


def get_triage_priority(encounter_id, *, actor=SYSTEM):
    """读取当前分诊等级映射的排队优先级（只读）。"""
    from .encounters import get_encounter_raw

    encounter = get_encounter_raw(encounter_id, actor=actor)
    triage = TriageRecord.objects.filter(
        encounter=encounter, status__in=("TRIAGED", "RE_TRIAGED"),
    ).order_by("-created_at", "-pk").first()
    level = triage.level if triage else None
    return {
        "encounter_id": str(encounter.pk),
        "triage_id": str(triage.pk) if triage else None,
        "level": level,
        "priority": PRIORITY_BY_LEVEL.get(level, 0) if level else 0,
    }


@command
def raise_priority(ctx, ticket_id=None, encounter_id=None, priority=9, reason=""):
    """人工提升候诊票优先级（受控、留痕，不改变临床分诊分级）。"""
    if ticket_id is not None:
        loaded = row(QueueTicket, ticket_id)
    elif encounter_id is not None:
        loaded = QueueTicket.objects.filter(
            encounter_id=uuid_value(encounter_id), status="WAITING",
        ).order_by("pk").first()
        if loaded is None:
            error("NOT_FOUND_404", "资源不存在")
    else:
        error("INVALID_REQUEST_422", "缺少候诊票标识")
    _call_auth(ctx, loaded, row(Encounter, loaded.encounter_id))
    if type(priority) is not int or not 0 <= priority <= 9:
        error("INVALID_REQUEST_422", "优先级无效")
    patient, encounter, ticket = _lock_ticket(loaded.pk)
    if ticket.status not in ("WAITING", "SKIPPED", "NO_SHOW"):
        error("QUEUE_TERMINAL_409", "当前状态不允许调整优先级")
    ctx.set_before({"ticket_id": ticket.pk, "priority": ticket.priority, "status": ticket.status,
                    "version": ticket.version})
    reason_code = ctx.set_reason(reason, "QUEUE_PRIORITY_RAISED")
    if priority != ticket.priority:
        change(ticket, priority=priority)
    ctx.emit("queue", ticket.pk, "QueuePriorityRaised", ticket_id=ticket.pk, ticket_no=ticket.ticket_no,
             encounter_id=ticket.encounter_id, priority=ticket.priority, reason_code=reason_code)
    ctx.set_after({"ticket_id": ticket.pk, "priority": ticket.priority, "status": ticket.status,
                   "version": ticket.version})
    return ticket_dto(ticket)


def _queue_ticket_item(ticket):
    return {
        "ticket_id": str(ticket.pk),
        "ticket_no": int(ticket.ticket_no),
        "department_code": ticket.department_code,
        "status": ticket.status,
        "priority": int(ticket.priority or 0),
        "checked_in_at": ticket.checked_in_at.isoformat() if ticket.checked_in_at else None,
        "enqueued_at": ticket.enqueued_at.isoformat() if ticket.enqueued_at else None,
        "encounter_id": str(ticket.encounter_id),
        "patient_id": str(ticket.patient_id),
        "schedule_id": str(ticket.schedule_id) if ticket.schedule_id else None,
    }


def list_queue_tickets(*, department_code=None, status=None, ticket_no=None, limit=50, offset=0, actor=None):
    """只读查询待签到/候诊号票：前台可跨科，临床医护仅限本科室；支持按候诊号筛选。"""
    ctx = make_context(actor)
    dept = str(department_code or "").strip()
    if not ctx.system:
        if not ctx.staff:
            error("FORBIDDEN_403", "需要有效员工身份")
        role = ctx.staff["role"]
        if role in STAFF_ADMIN or role == "front_desk":
            pass
        elif role in STAFF_CLINICAL:
            own = str(ctx.staff.get("department_code") or "")
            if not own or (dept and dept != own):
                error("FORBIDDEN_403", "科室范围不匹配")
            dept = own
        else:
            error("FORBIDDEN_403", "角色无权查询候诊号票")
    qs = QueueTicket.objects.all()
    if dept:
        qs = qs.filter(department_code=dept)
    if ticket_no not in (None, ""):
        try:
            qs = qs.filter(ticket_no=int(ticket_no))
        except (TypeError, ValueError):
            error("INVALID_REQUEST_422", "候诊号格式无效")
    status_text = str(status or "WAITING").strip().upper()
    if status_text and status_text != "ALL":
        values = [item.strip() for item in status_text.split(",") if item.strip()]
        if values:
            qs = qs.filter(status__in=values)
    total = qs.count()
    off = max(0, int(offset or 0))
    lim = max(1, min(int(limit or 50), 200))
    rows = qs.order_by("enqueued_at", "pk")[off:off + lim]
    items = [_queue_ticket_item(item) for item in rows]
    return {"count": total, "items": items, "tickets": items}


def create_or_enqueue_ticket(encounter_id, schedule_id=None, department_code=None, priority=None,
                             room_id="", ticket_no=None, *, actor=None, idempotency_key=""):
    return enqueue_ticket(encounter_id, schedule_id, department_code, priority, room_id, ticket_no,
                          actor=actor, idempotency_key=idempotency_key)


def update_queue_ticket(ticket_id, *, action="priority", actor=None, idempotency_key="", **kwargs):
    """候诊票受控更新门面：按 action 路由到已审计的原子命令。"""
    action = str(action or "").lower()
    if action == "priority":
        return raise_priority(kwargs.get("ticket_id") or ticket_id, None, kwargs.get("priority", 9),
                              kwargs.get("reason", ""), actor=actor, idempotency_key=idempotency_key)
    if action == "skip":
        return skip_ticket(ticket_id, kwargs.get("reason", ""), kwargs.get("lease_token", ""),
                           kwargs.get("expected_version"), actor=actor, idempotency_key=idempotency_key)
    if action in {"requeue", "no_show"}:
        return requeue_no_show(ticket_id, kwargs.get("reason", ""), kwargs.get("expected_version"),
                               actor=actor, idempotency_key=idempotency_key)
    if action == "complete":
        return complete_ticket(ticket_id, kwargs.get("expected_version"), kwargs.get("reason", ""),
                               actor=actor, idempotency_key=idempotency_key)
    error("INVALID_REQUEST_422", "不支持的候诊票更新动作")
