"""急诊预检分诊与受控绿通授权服务。"""

from datetime import datetime, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F

from apps.kernel import facade as kernel

from ..models import (
    Encounter, GreenChannelApproval, GreenChannelGrant, GreenChannelUsage, QueueTicket, Registration,
    TriageRecord,
)
from ..models.emergency import GREEN_LIVE, GREEN_SCOPES
from ..models.identity import ACTIVE_ENCOUNTERS
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, STAFF_PHYSICIANS, assert_department, assert_relationship, aware_datetime,
    change, command, db_now, error, expect, lock, lock_many, make_context, public, row, same_id, text_value,
    uuid_value,
)
from .queue import PRIORITY_BY_LEVEL, _active_triage, _bump_ticket

RULE_VERSION = "RULE_ONLY:v1"
MAX_GREEN_WINDOW = timedelta(hours=4)


def _triage_dto(obj):
    return public(
        obj, "triage_id", "encounter_id", "patient_id", "level", "vitals", "chief_complaint", "reason",
        "created_by", "reviewed_by", "rule_version", "status", "version",
        previous_triage_id=obj.previous_id,
    )


def _approval_dto(obj):
    return public(
        obj, "approval_id", "encounter_id", "patient_id", "requested_by", "approved_by", "approver_role",
        "scope", "reason", "decision_reason", "valid_until", "status", "version",
    )


def _grant_dto(obj):
    return public(
        obj, "grant_id", "approval_id", "encounter_id", "scope", "granted_at", "expires_at", "status",
        "version",
    )


def _usage_dto(obj, **extra):
    return public(
        obj, "usage_id", "grant_id", "target_type", "target_id", "consumed_by", "consumed_at",
        **extra,
    )


ALIASES = {
    "gcs": ("gcs",),
    "spo2": ("spo2", "oxygen_saturation"),
    "sbp": ("sbp", "systolic_bp", "bp_sys"),
    "dbp": ("dbp", "diastolic_bp", "bp_dia"),
    "hr": ("hr", "heart_rate", "pulse"),
    "rr": ("rr", "resp_rate", "respiratory_rate"),
    "temp": ("temp", "temperature"),
    "pain": ("pain", "pain_score"),
}


def _raw(vitals, name):
    for key in ALIASES.get(name, (name,)):
        if key in vitals and vitals[key] is not None:
            return vitals[key]
    return None


def _number(vitals, name, low, high, code="TRIAGE_FIELDS_INCOMPLETE_422"):
    value = _raw(vitals, name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        error(code, f"生命体征 {name} 无效")
    if not low <= value <= high:
        error(code, f"生命体征 {name} 超出范围")
    return float(value)


def _validate_vitals(vitals, *, allow_empty=False):
    if not isinstance(vitals, dict) or (not vitals and not allow_empty):
        error("TRIAGE_FIELDS_INCOMPLETE_422", "缺少生命体征")
    _number(vitals, "gcs", 3, 15)
    _number(vitals, "spo2", 0, 100)
    _number(vitals, "sbp", 0, 300)
    _number(vitals, "dbp", 0, 200)
    _number(vitals, "hr", 0, 300)
    _number(vitals, "rr", 0, 80)
    _number(vitals, "temp", 25, 46)
    _number(vitals, "pain", 0, 10)
    return dict(vitals)


def _vitals_complete(vitals):
    consciousness = vitals.get("consciousness", vitals.get("mental_status"))
    has_consciousness = _raw(vitals, "gcs") is not None or (
        isinstance(consciousness, str) and bool(consciousness.strip())
    )
    return bool(
        has_consciousness
        and _raw(vitals, "spo2") is not None
        and _raw(vitals, "sbp") is not None
        and _raw(vitals, "hr") is not None
        and _raw(vitals, "rr") is not None
        and _raw(vitals, "temp") is not None
    )


def _rule_level(vitals, chief_complaint=""):
    gcs = _number(vitals, "gcs", 3, 15)
    spo2 = _number(vitals, "spo2", 0, 100)
    sbp = _number(vitals, "sbp", 0, 300)
    hr = _number(vitals, "hr", 0, 300)
    rr = _number(vitals, "rr", 0, 80)
    temp = _number(vitals, "temp", 25, 46)
    pain = _number(vitals, "pain", 0, 10)
    consciousness = str(vitals.get("consciousness", vitals.get("mental_status", ""))).strip().lower()
    text = str(chief_complaint or "")
    red1 = [
        gcs is not None and gcs <= 8,
        spo2 is not None and spo2 < 90,
        sbp is not None and sbp < 70,
        rr is not None and (rr <= 8 or rr >= 32),
        hr is not None and (hr <= 30 or hr >= 190),
        consciousness in {"unconscious", "coma", "无意识", "昏迷"},
        any(word in text for word in ("心跳骤停", "无呼吸", "气道梗阻", "休克", "窒息")),
    ]
    red2 = [
        gcs is not None and gcs <= 12,
        spo2 is not None and spo2 < 94,
        sbp is not None and (sbp < 90 or sbp >= 200),
        hr is not None and (hr <= 40 or hr >= 140),
        rr is not None and rr >= 24,
        temp is not None and (temp <= 34.5 or temp >= 40.0),
        pain is not None and pain >= 8,
        any(word in text for word in ("胸痛", "呼吸困难", "意识障碍", "大出血", "抽搐")),
    ]
    if any(red1):
        return 1
    if any(red2):
        return 2
    return None


def _validate_level(level):
    if type(level) is not int or not 1 <= level <= 5:
        error("TRIAGE_LEVEL_INVALID_422", "分诊分级必须为 1-5 级")
    return level


def _triage_auth(ctx, encounter):
    if ctx.system:
        return
    if not ctx.staff:
        error("FORBIDDEN_403", "需要急诊医护身份")
    if ctx.role not in STAFF_CLINICAL:
        error("FORBIDDEN_403", "无权分诊")
    assert_department(ctx, encounter.department_code, STAFF_CLINICAL)



@command
def triage_patient(ctx, encounter_id, level, vitals, chief_complaint="", reason=""):
    encounter = lock(Encounter, encounter_id)
    _triage_auth(ctx, encounter)
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    requested = _validate_level(level)
    vitals = _validate_vitals(vitals, allow_empty=True)
    chief_complaint = text_value(chief_complaint, max_length=500, required=False)
    rule = _rule_level(vitals, chief_complaint)
    if rule is None and (not vitals or not _vitals_complete(vitals)):
        error("TRIAGE_FIELDS_INCOMPLETE_422", "生命体征不完整，须录入实测值后再分诊")
    final_level = min(requested, rule) if rule else requested
    if TriageRecord.objects.filter(encounter=encounter, status="TRIAGED").exists():
        error("TRIAGE_ACTIVE_EXISTS_409", "该就诊已有活动分诊")
    created_by = ctx.actor_id
    if created_by is None:
        error("FORBIDDEN_403", "分诊需要操作者")
    ctx.set_before({"encounter_id": encounter.pk, "encounter_status": encounter.status, "triage": None,
                    "queue_ticket": None})
    reason_code = ctx.set_reason(reason, "TRIAGE_COMPLETED")
    try:
        with transaction.atomic():
            record = TriageRecord.objects.create(
                encounter=encounter, patient=encounter.patient, level=final_level, vitals=vitals,
                chief_complaint=chief_complaint, reason=text_value(reason, max_length=500, required=False),
                created_by=created_by, rule_version=RULE_VERSION, status="TRIAGED",
            )
    except IntegrityError:
        error("TRIAGE_ACTIVE_EXISTS_409", "该就诊已有活动分诊")
    priority = PRIORITY_BY_LEVEL.get(final_level, 0)
    ticket = _ensure_triaged_ticket(ctx, encounter, priority)
    ctx.emit("encounter", encounter.pk, "TriageCompleted", triage_id=record.pk, encounter_id=encounter.pk,
             patient_id=encounter.patient_id, level=final_level, requested_level=requested,
             escalated=final_level < requested, rule_version=RULE_VERSION, reason_code=reason_code)
    if final_level < requested:
        ctx.emit("encounter", encounter.pk, "TriageEscalated", triage_id=record.pk,
                 encounter_id=encounter.pk, from_level=requested, to_level=final_level,
                 rule_version=RULE_VERSION)
    ctx.set_after({"encounter_id": encounter.pk, "triage_id": record.pk, "triage_status": record.status,
                   "level": record.level, "requested_level": requested, "priority": priority,
                   "rule_version": RULE_VERSION,
                   "queue_ticket_id": ticket.pk if ticket else None})
    return _triage_dto(record) | {
        "requested_level": requested, "escalated": final_level < requested,
        "priority": priority, "queue_ticket_id": str(ticket.pk) if ticket else None,
    }


def _ensure_triaged_ticket(ctx, encounter, priority):
    ticket = _bump_ticket(ctx, encounter.pk, priority)
    if ticket is not None:
        return ticket
    if QueueTicket.objects.filter(
        encounter=encounter, status__in=("WAITING", "CALLED", "IN_CONSULTATION"),
    ).exists():
        return None
    reg = Registration.objects.filter(encounter=encounter, status="BOOKED").order_by("-created_at").first()
    if reg is None:
        return None
    schedule = reg.slot.schedule
    now = db_now()
    try:
        with transaction.atomic():
            ticket = QueueTicket.objects.create(
                schedule=schedule, encounter=encounter, patient=encounter.patient,
                department_code=encounter.department_code, ticket_no=reg.ticket_no, priority=priority,
                enqueued_at=now, status="WAITING", room_id=schedule.room_id, checked_in_at=now,
            )
    except IntegrityError:
        return None
    ctx.emit("queue", ticket.pk, "QueueTicketCreated", ticket_id=ticket.pk, ticket_no=ticket.ticket_no,
             encounter_id=encounter.pk, patient_id=encounter.patient_id, schedule_id=schedule.pk,
             department_code=encounter.department_code, priority=priority)
    return ticket


def _reviewer_qualified(staff_id, role):
    configured = {str(item) for item in getattr(settings, "PATIENT_TRIAGE_REVIEWERS", ())}
    if configured:
        return str(staff_id) in configured or role in configured
    return role in {"outpatient_doc", "inpatient_doc"}


@command
def re_triage(ctx, triage_id, level=None, vitals=None, chief_complaint=None, reason="",
              expected_version=None, reviewer_id=None, reviewer_password=None, password=None,
              new_level=None, review_reason=None):
    old = row(TriageRecord, triage_id)
    encounter = lock(Encounter, old.encounter_id)
    _triage_auth(ctx, encounter)
    old = row(TriageRecord, triage_id)
    if old.status != "TRIAGED":
        error("TRIAGE_VERSION_STALE_409", "分诊记录已变更")
    expect(old, expected_version, "TRIAGE_VERSION_STALE_409")
    requested = _validate_level(level if level is not None else (new_level if new_level is not None else old.level))
    new_vitals = _validate_vitals(vitals if vitals is not None else old.vitals)
    if not _vitals_complete(new_vitals):
        error("TRIAGE_FIELDS_INCOMPLETE_422", "生命体征不完整，须录入实测值后再分诊")
    chief = old.chief_complaint if chief_complaint is None else text_value(
        chief_complaint, max_length=500, required=False)
    rule = _rule_level(new_vitals, chief)
    if rule is None and requested >= 4 and not _vitals_complete(new_vitals):
        error("TRIAGE_FIELDS_INCOMPLETE_422", "生命体征不完整，不能自动降为低危级别")
    final_level = min(requested, rule) if rule else requested
    downgrade = final_level > old.level
    review_text = text_value(reason if reason else (review_reason or ""), max_length=500, required=False)
    reviewed_by = None
    reviewer_snapshot = None
    if downgrade:
        if not review_text or not ctx.staff:
            error("TRIAGE_DOWNGRADE_FORBIDDEN_409", "降级必须由独立高资质医师复核并记录原因")
        if reviewer_id is None:
            error("TRIAGE_DOWNGRADE_FORBIDDEN_409", "降级必须指定独立复核医师")
        if same_id(reviewer_id, ctx.actor_id) or same_id(reviewer_id, old.created_by):
            error("TRIAGE_DOWNGRADE_FORBIDDEN_409", "复核人不得为申请人或原分诊人")
        snapshot = kernel.get_staff_identity_snapshot(reviewer_id, include_department_code=True)
        if (not snapshot or not snapshot["is_active"] or snapshot["role"] not in STAFF_PHYSICIANS
                or not _reviewer_qualified(reviewer_id, snapshot["role"])):
            error("TRIAGE_DOWNGRADE_FORBIDDEN_409", "复核医师资质不足")
        configured = {str(item) for item in getattr(settings, "PATIENT_TRIAGE_REVIEWERS", ())}
        whitelisted = str(reviewer_id) in configured or snapshot["role"] in configured
        if snapshot["department_code"] != encounter.department_code and not whitelisted:
            error("TRIAGE_DOWNGRADE_FORBIDDEN_409", "复核医师科室不匹配")
        pwd = reviewer_password if reviewer_password is not None else password
        if not pwd or not kernel.verify_staff_password(reviewer_id, str(pwd)):
            error("TRIAGE_DOWNGRADE_FORBIDDEN_409", "复核认证失败")
        reviewed_by = reviewer_id
        reviewer_snapshot = {
            "reviewer_id": reviewer_id, "role": snapshot["role"],
            "department_code": snapshot["department_code"],
        }
    ctx.set_before({"triage_id": old.pk, "level": old.level, "status": old.status,
                    "version": old.version, "created_by": old.created_by})
    ctx.set_reason(review_text, "TRIAGE_DOWNGRADED" if downgrade else "TRIAGE_REVIEWED")
    change(old, guards={"status": "TRIAGED"}, stale="TRIAGE_VERSION_STALE_409", status="RE_TRIAGED")
    record = TriageRecord.objects.create(
        encounter=encounter, patient=encounter.patient, level=final_level, vitals=new_vitals,
        chief_complaint=chief, reason=review_text, created_by=ctx.actor_id, reviewed_by=reviewed_by,
        previous=old, rule_version=RULE_VERSION, status="TRIAGED",
    )
    priority = PRIORITY_BY_LEVEL.get(final_level, 0)
    ticket = _ensure_triaged_ticket(ctx, encounter, priority)
    ctx.emit("encounter", encounter.pk, "TriageReTriaged", triage_id=record.pk,
             previous_triage_id=old.pk, encounter_id=encounter.pk, old_level=old.level,
             level=final_level, downgraded=downgrade, verified_by=reviewed_by,
             reviewer_snapshot=reviewer_snapshot)
    ctx.set_after({"triage_id": record.pk, "previous_triage_id": old.pk, "level": record.level,
                   "status": record.status, "downgraded": downgrade, "reviewed_by": reviewed_by,
                   "reviewer_snapshot": reviewer_snapshot, "priority": priority})
    return _triage_dto(record) | {
        "old_level": old.level, "downgraded": downgrade,
        "escalated": final_level < requested,
        "queue_ticket_id": str(ticket.pk) if ticket else None,
    }


# 绿通子域从拆分文件导出，保持 emergency.py 作为急诊服务统一入口。
from .green_channel import (  # noqa: E402
    activate_green_channel, approve_green_channel, consume_green_channel, expire_green_channels,
    request_green_channel, revoke_green_channel,
)

