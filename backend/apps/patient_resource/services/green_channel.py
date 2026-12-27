"""受控绿通申请、审批、激活、消费与撤销服务。"""

from datetime import datetime, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F

from apps.kernel import facade as kernel

from ..models import (
    ActiveBedOccupancy, Encounter, GreenChannelApproval, GreenChannelGrant, GreenChannelUsage, Registration,
)
from ..models.emergency import GREEN_LIVE, GREEN_SCOPES
from ..models.identity import ACTIVE_ENCOUNTERS
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, assert_department, assert_relationship, aware_datetime, change, command,
    db_now, error, expect, lock, lock_batch_skip_locked, public, require_system, row, same_id, text_value,
    uuid_value,
)
from .queue import _bump_ticket

MAX_GREEN_WINDOW = timedelta(hours=4)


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


def _validate_scope(scope):
    if (not isinstance(scope, list) or not scope
            or any(not isinstance(item, str) or item not in GREEN_SCOPES for item in scope)
            or len(set(scope)) != len(scope)):
        error("GREEN_SCOPE_INVALID_422", "绿通范围无效")
    return list(scope)


@command
def request_green_channel(ctx, encounter_id, reason, scope, valid_until=None,
                          expected_duration_seconds=None, evidence=None):
    if not ctx.staff:
        error("FORBIDDEN_403", "绿通申请需要医护身份")
    encounter = lock(Encounter, encounter_id)
    assert_relationship(ctx, encounter, STAFF_CLINICAL, allow_unassigned=True)
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    scope = _validate_scope(scope)
    now = db_now()
    if valid_until is not None:
        valid_until = aware_datetime(valid_until) if isinstance(valid_until, str) else valid_until
        if not isinstance(valid_until, datetime):
            error("GREEN_WINDOW_INVALID_422", "有效期无效")
    elif expected_duration_seconds is not None:
        if type(expected_duration_seconds) is not int or not 1 <= expected_duration_seconds <= int(
            MAX_GREEN_WINDOW.total_seconds()
        ):
            error("GREEN_WINDOW_INVALID_422", "有效期无效")
        valid_until = now + timedelta(seconds=expected_duration_seconds)
    else:
        valid_until = now + MAX_GREEN_WINDOW
    if valid_until <= now or valid_until > now + MAX_GREEN_WINDOW:
        error("GREEN_WINDOW_INVALID_422", "有效期必须在四小时内")
    if GreenChannelApproval.objects.filter(encounter=encounter, status__in=GREEN_LIVE).exists():
        error("GREEN_DUPLICATE_ACTIVE_409", "该就诊已有活动绿通申请")
    ctx.set_before({"encounter_id": encounter.pk, "encounter_status": encounter.status, "approval": None})
    reason_code = ctx.set_reason(reason, "GREEN_REQUESTED")
    try:
        with transaction.atomic():
            approval = GreenChannelApproval.objects.create(
                encounter=encounter, patient=encounter.patient, requested_by=ctx.actor_id,
                scope=scope, reason=text_value(reason), valid_until=valid_until, status="REQUESTED",
            )
    except IntegrityError:
        error("GREEN_DUPLICATE_ACTIVE_409", "该就诊已有活动绿通申请")
    ctx.emit("emergency", encounter.pk, "GreenChannelRequested", approval_id=approval.pk,
             encounter_id=encounter.pk, patient_id=encounter.patient_id, scope=scope,
             reason_code=reason_code)
    ctx.set_after({"encounter_id": encounter.pk, "approval_id": approval.pk,
                   "approval_status": approval.status, "scope": approval.scope, "version": approval.version})
    return _approval_dto(approval)


def _approver_qualified(actor_id, role):
    configured = {str(item) for item in getattr(settings, "PATIENT_ED_APPROVERS", ())}
    if configured:
        return str(actor_id) in configured or role in configured
    return role in {"ops_director", "ed_director", "medical_director"}


@command
def approve_green_channel(ctx, approval_id, decision="APPROVED", decision_reason="", password=None,
                          approver_password=None, valid_until=None, expected_version=None):
    if not ctx.staff:
        error("FORBIDDEN_403", "绿通审批需要独立员工身份")
    approval = row(GreenChannelApproval, approval_id)
    encounter = lock(Encounter, approval.encounter_id)
    approval = row(GreenChannelApproval, approval_id)
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态")
    if same_id(approval.requested_by, ctx.actor_id):
        error("GREEN_SELF_APPROVAL_403", "申请人不得审批本人申请")
    if not _approver_qualified(ctx.actor_id, ctx.role):
        error("GREEN_APPROVER_NOT_QUALIFIED_403", "审批人不在白名单角色内")
    pwd = password if password is not None else approver_password
    if not pwd or not kernel.verify_staff_password(ctx.actor_id, str(pwd)):
        error("GREEN_APPROVER_NOT_QUALIFIED_403", "审批需要独立密码重认证")
    if decision not in ("APPROVED", "REJECTED"):
        error("INVALID_REQUEST_422", "审批决定无效")
    if approval.status != "REQUESTED":
        error("GREEN_APPROVAL_STATE_INVALID_409", "审批单状态不允许审批")
    expect(approval, expected_version, "GREEN_VERSION_STALE_409")
    ctx.set_before({"approval_id": approval.pk, "approval_status": approval.status,
                    "version": approval.version, "approved_by": approval.approved_by})
    now = db_now()
    reason_text = text_value(decision_reason, max_length=500, required=False)
    reason_code = ctx.set_reason(reason_text, f"GREEN_{decision}")
    if decision == "REJECTED":
        change(approval, guards={"status": "REQUESTED"}, stale="GREEN_APPROVAL_STATE_INVALID_409",
               status="REJECTED", decision_reason=reason_text)
        ctx.emit("emergency", encounter.pk, "GreenChannelRejected", approval_id=approval.pk,
                 encounter_id=encounter.pk, approved_by=ctx.actor_id, reason_code=reason_code)
        ctx.set_after({"approval_id": approval.pk, "approval_status": approval.status,
                       "version": approval.version, "approved_by": approval.approved_by})
        return _approval_dto(approval)
    if approval.valid_until <= now:
        error("GREEN_APPROVAL_EXPIRED_409", "绿通申请已过期")
    new_valid = approval.valid_until
    if valid_until is not None:
        new_valid = aware_datetime(valid_until) if isinstance(valid_until, str) else valid_until
        if not isinstance(new_valid, datetime) or new_valid <= now or new_valid > approval.valid_until:
            error("GREEN_WINDOW_INVALID_422", "审批有效期无效")
    change(
        approval, guards={"status": "REQUESTED"}, stale="GREEN_APPROVAL_STATE_INVALID_409",
        status="APPROVED", approved_by=ctx.actor_id, approver_role=ctx.role,
        decision_reason=reason_text, valid_until=new_valid,
    )
    _bump_ticket(ctx, encounter.pk, 9)
    ctx.emit("emergency", encounter.pk, "GreenChannelApproved", approval_id=approval.pk,
             encounter_id=encounter.pk, approved_by=ctx.actor_id, approver_role=ctx.role,
             scope=approval.scope, valid_until=approval.valid_until, reason_code=reason_code)
    ctx.set_after({"approval_id": approval.pk, "approval_status": approval.status,
                   "version": approval.version, "approved_by": approval.approved_by,
                   "approver_role": approval.approver_role, "scope": approval.scope})
    return _approval_dto(approval)


@command
def activate_green_channel(ctx, approval_id, encounter_id=None, expected_version=None, valid_until=None):
    approval = row(GreenChannelApproval, approval_id)
    if encounter_id is not None and str(encounter_id) != str(approval.encounter_id):
        error("GREEN_PATIENT_MISMATCH_409", "跨就诊激活被拒绝")
    encounter = lock(Encounter, approval.encounter_id)
    approval = row(GreenChannelApproval, approval_id)
    if ctx.system:
        pass
    elif not ctx.staff or ctx.role not in STAFF_CLINICAL | STAFF_ADMIN:
        error("FORBIDDEN_403", "无权激活绿通")
    else:
        assert_relationship(ctx, encounter, STAFF_CLINICAL | STAFF_ADMIN, allow_unassigned=True)
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("GREEN_ENCOUNTER_CLOSED_409", "就诊已结束")
    if approval.status != "APPROVED":
        if approval.status == "ACTIVE":
            error("GREEN_ALREADY_ACTIVATED_409", "绿通已激活")
        error("GREEN_APPROVAL_STATE_INVALID_409", "审批单状态不允许激活")
    expect(approval, expected_version, "GREEN_VERSION_STALE_409")
    now = db_now()
    if approval.valid_until <= now:
        error("GREEN_APPROVAL_EXPIRED_409", "绿通审批已过期")
    expires_at = approval.valid_until
    if valid_until is not None:
        expires_at = aware_datetime(valid_until) if isinstance(valid_until, str) else valid_until
        if not isinstance(expires_at, datetime) or expires_at <= now or expires_at > approval.valid_until:
            error("GREEN_WINDOW_INVALID_422", "授权有效期无效")
    ctx.set_before({"approval_id": approval.pk, "approval_status": approval.status,
                    "version": approval.version, "grant": None})
    change(approval, guards={"status": "APPROVED"}, stale="GREEN_ALREADY_ACTIVATED_409", status="ACTIVE")
    try:
        with transaction.atomic():
            grant = GreenChannelGrant.objects.create(
                approval=approval, encounter=encounter, scope=approval.scope,
                granted_at=now, expires_at=expires_at, status="ACTIVE",
            )
    except IntegrityError:
        error("GREEN_ALREADY_ACTIVATED_409", "绿通授权已存在")
    _bump_ticket(ctx, encounter.pk, 9)
    ctx.emit("emergency", encounter.pk, "GreenChannelActivated", grant_id=grant.pk,
             approval_id=approval.pk, encounter_id=encounter.pk, scope=grant.scope,
             expires_at=grant.expires_at)
    ctx.set_after({"approval_id": approval.pk, "approval_status": approval.status,
                   "grant_id": grant.pk, "grant_status": grant.status, "scope": grant.scope,
                   "version": grant.version})
    return _grant_dto(grant)


def _validate_consume_target(target_type, target_uuid, grant, role):
    if target_type == "registration":
        target = Registration.objects.filter(pk=target_uuid).first()
        if target is None:
            error("NOT_FOUND_404", "目标挂号不存在")
        if not same_id(target.encounter_id, grant.encounter_id):
            error("GREEN_TARGET_MISMATCH_409", "目标挂号不属于该就诊")
        return target
    if target_type == "bed_reserve":
        target = ActiveBedOccupancy.objects.filter(pk=target_uuid).first()
        if target is None:
            error("NOT_FOUND_404", "目标床位占用不存在")
        if not same_id(target.encounter_id, grant.encounter_id):
            error("GREEN_TARGET_MISMATCH_409", "目标床位占用不属于该就诊")
        return target
    if role is not None and role not in (STAFF_CLINICAL | {"technician", "pharmacist"}):
        error("FORBIDDEN_403", "该绿通范围仅限授权临床/医技/药房角色消费")
    return None


@command
def consume_green_channel(ctx, grant_id, target_type, target_id, encounter_id=None, consumed_by=None):
    # 客户端传入的 consumed_by 一律忽略，操作者永远取服务端当前认证身份。
    _ = consumed_by
    if target_type not in GREEN_SCOPES:
        error("GREEN_SCOPE_INVALID_403", "绿通适用范围无效")
    if encounter_id is None:
        error("INVALID_REQUEST_422", "消费绿通必须指定 encounter_id")
    target_uuid = uuid_value(target_id)
    consume_roles = STAFF_CLINICAL | {"front_desk", "technician", "pharmacist"} | STAFF_ADMIN
    role = None if ctx.system else (ctx.staff or {}).get("role")
    if not ctx.system and not (ctx.staff and role in consume_roles):
        error("FORBIDDEN_403", "无权消费绿通")
    grant = row(GreenChannelGrant, grant_id)
    if str(uuid_value(encounter_id)) != str(grant.encounter_id):
        error("GREEN_PATIENT_MISMATCH_409", "跨就诊消费被拒绝")
    encounter = lock(Encounter, grant.encounter_id)
    if not ctx.system and ctx.staff.get("department_code") != encounter.department_code:
        error("FORBIDDEN_403", "跨科室消费绿通被拒绝")
    grant = row(GreenChannelGrant, grant_id)
    if target_type not in grant.scope:
        error("GREEN_SCOPE_INVALID_403", "超出绿通授权范围")
    _validate_consume_target(target_type, target_uuid, grant, role)
    existing = GreenChannelUsage.objects.filter(
        grant=grant, target_type=target_type, target_id=target_uuid,
    ).first()
    if existing is not None:
        return _usage_dto(existing, grant_status=grant.status, replayed=True)
    now = db_now()
    if grant.status != "ACTIVE":
        error("GREEN_ALREADY_TERMINAL_409", "绿通授权已终止")
    if now < grant.granted_at or now >= grant.expires_at:
        error("GREEN_GRANT_EXPIRED_409", "绿通授权已过期")
    if encounter.status not in ACTIVE_ENCOUNTERS:
        error("GREEN_ENCOUNTER_CLOSED_409", "就诊已结束")
    ctx.set_before({"grant_id": grant.pk, "grant_status": grant.status, "scope": grant.scope,
                    "encounter_id": encounter.pk, "usage": None})
    try:
        with transaction.atomic():
            usage = GreenChannelUsage.objects.create(
                grant=grant, target_type=target_type, target_id=target_uuid,
                consumed_by=ctx.actor_id, consumed_at=now,
            )
    except IntegrityError:
        existing = GreenChannelUsage.objects.filter(
            grant=grant, target_type=target_type, target_id=target_uuid,
        ).first()
        if existing is None:
            error("GREEN_USAGE_CONFLICT_409", "绿通消费冲突")
        return _usage_dto(existing, grant_status=grant.status, replayed=True)
    used_types = set(GreenChannelUsage.objects.filter(grant=grant).values_list("target_type", flat=True))
    grant_status = grant.status
    if set(grant.scope) <= used_types:
        change(grant, guards={"status": "ACTIVE"}, stale="GREEN_ALREADY_TERMINAL_409", status="CONSUMED")
        grant_status = "CONSUMED"
        approval = row(GreenChannelApproval, grant.approval_id)
        if approval.status in GREEN_LIVE:
            change(approval, status="CONSUMED")
    ctx.emit("emergency", grant.encounter_id, "GreenChannelConsumed", usage_id=usage.pk,
             grant_id=grant.pk, encounter_id=grant.encounter_id, target_type=target_type,
             target_id=target_uuid, grant_status=grant_status)
    ctx.set_after({"grant_id": grant.pk, "grant_status": grant_status, "scope": grant.scope,
                   "encounter_id": encounter.pk, "usage_id": usage.pk,
                   "target_type": target_type, "consumed_by": ctx.actor_id})
    return _usage_dto(usage, grant_status=grant_status, replayed=False)


@command
def revoke_green_channel(ctx, grant_id, reason="", expected_version=None):
    if not ctx.staff or ctx.role not in STAFF_CLINICAL | STAFF_ADMIN:
        error("FORBIDDEN_403", "无权撤销绿通")
    grant = row(GreenChannelGrant, grant_id)
    pre_encounter = row(Encounter, grant.encounter_id)
    if not ctx.system:
        assert_relationship(ctx, pre_encounter, STAFF_CLINICAL | STAFF_ADMIN, allow_unassigned=True)
    encounter = lock(Encounter, grant.encounter_id)
    grant = row(GreenChannelGrant, grant_id)
    if grant.status != "ACTIVE":
        error("GREEN_ALREADY_TERMINAL_409", "绿通授权已终止")
    expect(grant, expected_version, "GREEN_VERSION_STALE_409")
    ctx.set_before({"grant_id": grant.pk, "grant_status": grant.status, "version": grant.version})
    now = db_now()
    reason_code = ctx.set_reason(reason, "GREEN_REVOKED")
    change(grant, guards={"status": "ACTIVE"}, stale="GREEN_ALREADY_TERMINAL_409", status="REVOKED")
    approval = row(GreenChannelApproval, grant.approval_id)
    if approval.status in GREEN_LIVE:
        change(approval, status="REVOKED", decision_reason=text_value(reason, max_length=500, required=False))
    ctx.emit("emergency", encounter.pk, "GreenChannelRevoked", grant_id=grant.pk,
             approval_id=approval.pk, encounter_id=encounter.pk, revoked_at=now,
             reason_code=reason_code)
    ctx.set_after({"grant_id": grant.pk, "grant_status": grant.status, "version": grant.version,
                   "approval_id": approval.pk, "approval_status": approval.status})
    return _grant_dto(grant) | {"revoked_at": now}


@command
def expire_green_channels(ctx, limit=100):
    require_system(ctx)
    now = db_now()
    if type(limit) is not int or not 1 <= limit <= 200:
        error("INVALID_REQUEST_422", "批大小无效")
    expired_grants, expired_approvals = [], []
    grants, approvals = [], []
    with transaction.atomic():
        grants = lock_batch_skip_locked(GreenChannelGrant.objects.filter(status="ACTIVE", expires_at__lte=now), limit)
        for grant in grants:
            updated = GreenChannelGrant.objects.filter(
                pk=grant.pk, status="ACTIVE", expires_at__lte=now,
            ).update(status="EXPIRED", version=F("version") + 1, updated_at=now)
            if updated == 1:
                expired_grants.append(str(grant.pk))
                GreenChannelApproval.objects.filter(
                    pk=grant.approval_id, status__in=GREEN_LIVE,
                ).update(status="EXPIRED", version=F("version") + 1, updated_at=now)
                ctx.emit("emergency", grant.encounter_id, "GreenChannelExpired", grant_id=grant.pk,
                         encounter_id=grant.encounter_id)
        approvals = lock_batch_skip_locked(GreenChannelApproval.objects.filter(
            status__in=GREEN_LIVE, valid_until__lte=now,
        ), limit)
        for approval in approvals:
            updated = GreenChannelApproval.objects.filter(
                pk=approval.pk, status__in=GREEN_LIVE, valid_until__lte=now,
            ).update(status="EXPIRED", version=F("version") + 1, updated_at=now)
            if updated == 1:
                expired_approvals.append(str(approval.pk))
                ctx.emit("emergency", approval.encounter_id, "GreenChannelApprovalExpired",
                         approval_id=approval.pk, encounter_id=approval.encounter_id)
    ctx.set_before({"candidate_grants": len(grants), "candidate_approvals": len(approvals)})
    ctx.set_after({"expired_grants": expired_grants, "expired_approvals": expired_approvals})
    return {"expired_grants": len(expired_grants), "expired_approvals": len(expired_approvals),
            "grant_ids": expired_grants, "approval_ids": expired_approvals}
