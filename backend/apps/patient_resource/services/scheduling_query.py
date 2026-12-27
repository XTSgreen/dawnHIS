"""排班关闭与号源查询服务。"""

from datetime import date

from django.db.models import F

from ..models import DoctorSchedule, ScheduleSlot
from .common import SYSTEM, change, command, db_now, error, expect, lock, make_context, public, row, uuid_value
from .scheduling_support import (
    public_slot_dto, publish_auth, schedule_read_scope, slot_dto,
)


def _schedule_dto(obj):
    result = public(obj, "schedule_id", "doctor_id", "department_code", "start_at", "end_at",
                    "capacity", "status", "room_id", "version")
    result["slots"] = [slot_dto(s) for s in obj.scheduleslot_set.order_by("start_at")]
    return result


def _parse_date(value, field="日期"):
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        error("INVALID_REQUEST_422", f"{field}格式无效")


def _limit(value):
    if value is None:
        return 100
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        error("INVALID_REQUEST_422", "查询上限无效")
    if parsed < 1:
        error("INVALID_REQUEST_422", "查询上限无效")
    return min(parsed, 500)


def list_available_slots(*, department_code=None, doctor_id=None, schedule_id=None, slot_date=None,
                         date_from=None, date_to=None, limit=100, actor=None):
    identity_mode = False
    if actor is not None and actor is not SYSTEM:
        ctx = make_context(actor)
        if ctx.system:
            pass
        elif ctx.identity:
            identity_mode = True
        else:
            department_code, _ = schedule_read_scope(ctx, department_code)
    now = db_now()
    qs = ScheduleSlot.objects.select_related("schedule").filter(
        status="OPEN", used__lt=F("capacity"), schedule__status="PUBLISHED",
        end_at__gt=now, schedule__end_at__gt=now,
    )
    if department_code:
        qs = qs.filter(schedule__department_code=department_code)
    if doctor_id:
        qs = qs.filter(schedule__doctor_id=uuid_value(doctor_id))
    if schedule_id:
        qs = qs.filter(schedule_id=uuid_value(schedule_id))
    if slot_date:
        qs = qs.filter(slot_date=_parse_date(slot_date, "时段日期"))
    if date_from:
        qs = qs.filter(slot_date__gte=_parse_date(date_from, "开始日期"))
    if date_to:
        qs = qs.filter(slot_date__lte=_parse_date(date_to, "结束日期"))
    rows = qs.order_by("start_at", "pk")[:_limit(limit)]
    if identity_mode:
        return [public_slot_dto(slot, slot.schedule) for slot in rows]
    return [slot_dto(slot, slot.schedule) for slot in rows]


@command
def close_schedule(ctx, schedule_id, expected_version=None):
    schedule = row(DoctorSchedule, schedule_id)
    publish_auth(ctx, schedule.department_code)
    schedule = lock(DoctorSchedule, schedule.pk)
    if schedule.status != "PUBLISHED":
        error("SCHEDULE_NOT_ACTIVE_409", "仅已发布排班可关闭")
    expect(schedule, expected_version, "SCHEDULE_VERSION_STALE_409")
    ctx.set_before({"schedule_id": schedule.pk, "status": schedule.status, "version": schedule.version,
                    "department_code": schedule.department_code})
    change(schedule, guards={"status": "PUBLISHED"}, stale="SCHEDULE_VERSION_STALE_409", status="CLOSED")
    ctx.emit("schedule", schedule.pk, "ScheduleClosed", schedule_id=schedule.pk,
             department_code=schedule.department_code)
    ctx.set_after({"schedule_id": schedule.pk, "status": schedule.status, "version": schedule.version,
                   "department_code": schedule.department_code})
    return _schedule_dto(schedule)


def get_schedule(schedule_id, *, actor=None):
    obj = row(DoctorSchedule, schedule_id)
    if actor is not None and actor is not SYSTEM:
        ctx = make_context(actor)
        if not ctx.system:
            if ctx.identity:
                error("FORBIDDEN_403", "排班详情仅限员工查询")
            schedule_read_scope(ctx, obj.department_code)
    return _schedule_dto(obj)


def list_schedules(*, department_code=None, doctor_id=None, status=None, limit=100, actor=None):
    if actor is not None and actor is not SYSTEM:
        ctx = make_context(actor)
        if not ctx.system:
            if ctx.identity:
                error("FORBIDDEN_403", "排班列表仅限员工查询")
            department_code, _ = schedule_read_scope(ctx, department_code)
    qs = DoctorSchedule.objects.all()
    if department_code:
        qs = qs.filter(department_code=department_code)
    if doctor_id:
        qs = qs.filter(doctor_id=uuid_value(doctor_id))
    if status:
        qs = qs.filter(status=str(status))
    return [_schedule_dto(obj) for obj in qs.order_by("start_at", "pk")[:_limit(limit)]]
