"""独立双签超窗/最小间隔一次性审批令牌服务。"""

from __future__ import annotations

import secrets
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.db import transaction

from apps.kernel import facade as kernel

from ..models import (
    ClinicalOrder, ClinicalOverrideApproval, OrderExecutionPlan, OverrideAuthEvidence,
    OverrideConsumption,
)
from .common import (
    APPROVER_ROLES, CLINICAL, PHARMACISTS, PHYSICIANS, approval_no_value, canonical_json,
    cas_update, command, db_now, decimal_value, encounter_dto, error, expect_version, int_value,
    lock_row, require_care_relation, require_roles, row_or_404, sha256_text, text_value, utc_iso,
    uuid_value,
)
from .skin_tests import evaluate_skin_gate_in_tx
from .ward_scope import GLOBAL_READ_ROLES, authorized_encounter_ids, encounter_access_allowed

MAX_TTL_SECONDS = 900
DEFAULT_TTL_SECONDS = 300


def approval_dto(approval: ClinicalOverrideApproval, *, token: str | None = None) -> dict:
    data = {
        "approval_id": str(approval.pk), "approval_no": approval.approval_no,
        "status": approval.status, "override_type": approval.override_type,
        "patient_id": str(approval.patient_id), "encounter_id": str(approval.encounter_id),
        "order_id": str(approval.order_id), "plan_id": str(approval.plan_id),
        "dose": str(approval.dose), "drug_code": approval.drug_code,
        "reason_code": approval.reason_code, "reason_text": approval.reason_text,
        "requester_id": str(approval.requester_id), "approver_id": str(approval.approver_id),
        "approver_role_snapshot": approval.approver_role_snapshot,
        "action_hash": approval.action_hash,
        "issued_at": utc_iso(approval.issued_at), "expires_at": utc_iso(approval.expires_at),
        "consumed_at": utc_iso(approval.consumed_at),
        "consumed_by": str(approval.consumed_by) if approval.consumed_by else None,
        "consumed_mar_id": str(approval.consumed_mar_id) if approval.consumed_mar_id else None,
        "version": int(approval.version),
    }
    if token is not None:
        data["approval_token"] = token
    return data


def _compute_action_hash(*, patient_id, encounter_id, order_id, plan_id, override_type,
                         reason_code, requester_id, approver_id, expires_at, dose, drug_code,
                         auth_nonce) -> str:
    material = canonical_json({
        "patient_id": str(patient_id), "encounter_id": str(encounter_id),
        "order_id": str(order_id), "plan_id": str(plan_id),
        "override_type": str(override_type), "reason_code": str(reason_code),
        "requester_id": str(requester_id), "approver_id": str(approver_id),
        "expires_at": utc_iso(expires_at), "dose": str(dose), "drug_code": str(drug_code),
        "auth_nonce": str(auth_nonce),
    })
    return sha256_text(material)


@command
def issue_override_approval(ctx, patient_id, encounter_id, order_id, plan_id, override_type,
                            reason_code, requester_id, reason_text="", ttl_seconds=None,
                            password=None, session_id=""):
    require_roles(ctx, APPROVER_ROLES, code="OVERRIDE_FORBIDDEN_403")
    if not password or not kernel.verify_staff_password(ctx.actor_id, str(password)):
        error("OVERRIDE_SESSION_MISMATCH_403", "审批人独立重认证失败", 403)
    requester = uuid_value(requester_id, code="OVERRIDE_INPUT_INVALID_400", status=400)
    if str(requester) == str(ctx.actor_id):
        error("OVERRIDE_SELF_APPROVAL_403", "申请人不得自批或代签", 403)
    requester_snapshot = kernel.get_staff_identity_snapshot(requester, include_department_code=True)
    if not requester_snapshot or not requester_snapshot.get("is_active"):
        error("OVERRIDE_INPUT_INVALID_400", "申请人无效", 400)
    kind = str(override_type or "").strip().upper()
    if kind not in ("WINDOW_OVERRIDE", "MIN_INTERVAL_OVERRIDE"):
        error("OVERRIDE_INPUT_INVALID_400", "审批类型无效", 400)
    reason = text_value(reason_code, field="原因码", max_length=64)
    ttl = DEFAULT_TTL_SECONDS if ttl_seconds is None else int_value(ttl_seconds, field="有效期", minimum=1)
    if ttl > MAX_TTL_SECONDS:
        error("OVERRIDE_INPUT_INVALID_400", "令牌有效期超过上限", 400)
    plan_probe = row_or_404(OrderExecutionPlan, plan_id, code="PLAN_NOT_FOUND_404", message="执行计划不存在")
    order = lock_row(ClinicalOrder, order_id)
    plan = lock_row(OrderExecutionPlan, plan_probe.pk)
    if plan.order_id != order.pk:
        error("OVERRIDE_BINDING_MISMATCH_409", "计划不属于该医嘱", 409)
    if order.status not in ("VERIFIED", "ACTIVE"):
        error("ORDER_NOT_ACTIVE_409", "医嘱状态不可签发令牌", 409)
    encounter = encounter_dto(order.encounter_id)
    if (str(uuid_value(patient_id)) != str(order.patient_id)
            or str(uuid_value(encounter_id)) != str(order.encounter_id)
            or str(encounter.get("patient_id")) != str(order.patient_id)):
        error("OVERRIDE_BINDING_MISMATCH_409", "患者/就诊/医嘱归属不一致", 409)
    if order.review_status == "REJECTED":
        error("OVERRIDE_BINDING_MISMATCH_409", "被退回医嘱不可签发", 409)
    if ctx.role in PHYSICIANS:
        require_care_relation(ctx, encounter, roles=PHYSICIANS, code="OVERRIDE_FORBIDDEN_403")
    if str(requester_snapshot.get("role")) == "nurse" and not encounter_access_allowed(
        requester_snapshot, encounter_id, encounter=encounter,
    ):
        error("OVERRIDE_FORBIDDEN_403", "申请护士不在就诊科室范围", 403)
    now = db_now()
    expires_at = now + timedelta(seconds=ttl)
    existing_max = (
        ClinicalOverrideApproval.objects.filter(order=order, override_type=kind)
        .order_by("-request_version").values_list("request_version", flat=True).first() or 0
    )
    nonce = uuid4()
    approval_no = approval_no_value("OVR")
    raw_token = secrets.token_urlsafe(32)
    session_hash = sha256_text(f"{ctx.actor_id}:{session_id or 'default'}")
    action_hash = _compute_action_hash(
        patient_id=order.patient_id, encounter_id=order.encounter_id, order_id=order.pk,
        plan_id=plan.pk, override_type=kind, reason_code=reason, requester_id=requester,
        approver_id=ctx.actor_id, expires_at=expires_at, dose=order.dose,
        drug_code=order.drug_code, auth_nonce=nonce,
    )
    approval = ClinicalOverrideApproval.objects.create(
        approval_no=approval_no, token_hash=sha256_text(raw_token),
        request_version=int(existing_max) + 1, patient_id=order.patient_id,
        encounter_id=order.encounter_id, order=order, plan=plan, override_type=kind,
        reason_code=reason, reason_text=str(reason_text or ""), dose=order.dose,
        drug_code=order.drug_code, requester_id=requester, approver_id=ctx.actor_id,
        approver_role_snapshot=ctx.role, session_hash=session_hash, auth_nonce=nonce,
        action_hash=action_hash, issued_at=now, expires_at=expires_at, status="ISSUED",
        version=1,
    )
    OverrideAuthEvidence.objects.create(
        approval=approval, approver_id=ctx.actor_id, session_id_hash=session_hash,
        auth_method="PASSWORD_REAUTH", reauth_at=now, role_snapshot=ctx.role,
        outcome="ISSUED", reason_code=reason,
    )
    gate = evaluate_skin_gate_in_tx(order, plan)
    if not gate["allowed"]:
        error("SKIN_TEST_BLOCKED_409", "皮试硬闸未通过，令牌不得绕过", 409,
              {"reason_code": gate["reason_code"]})
    ctx.emit("override_approval", approval.pk, "OverrideIssued", approval_id=approval.pk,
             approval_no=approval.approval_no, order_id=order.pk, plan_id=plan.pk,
             override_type=kind, expires_at=utc_iso(expires_at))
    ctx.commit("ISSUE_OVERRIDE_APPROVAL", resource_type="override_approval",
               resource_id=approval.pk,
               detail={"approval_no": approval.approval_no, "override_type": kind})
    return approval_dto(approval, token=raw_token)


def prepare_approval_for_consume(approval_no, *, patient_id, encounter_id, order_id, plan_id,
                                 override_type, dose, drug_code, now, expected_action_hash=None):
    probe = ClinicalOverrideApproval.objects.filter(approval_no=str(approval_no)).first()
    if probe is None:
        error("OVERRIDE_BINDING_MISMATCH_409", "审批令牌不存在或不匹配", 409)
    approval = lock_row(ClinicalOverrideApproval, probe.pk)
    if approval.status == "CONSUMED":
        error("OVERRIDE_ALREADY_CONSUMED_409", "审批令牌已消费", 409)
    if approval.status in ("EXPIRED", "REVOKED"):
        error("OVERRIDE_EXPIRED_409", "审批令牌已失效", 409)
    if approval.status != "ISSUED":
        error("OVERRIDE_BINDING_MISMATCH_409", "审批令牌状态非法", 409)
    if approval.expires_at <= now:
        error("OVERRIDE_EXPIRED_409", "审批令牌已过期", 409)
    if str(approval.patient_id) != str(patient_id):
        error("OVERRIDE_BINDING_MISMATCH_409", "审批令牌患者绑定不匹配", 409)
    if str(approval.encounter_id) != str(encounter_id):
        error("OVERRIDE_BINDING_MISMATCH_409", "审批令牌就诊绑定不匹配", 409)
    if str(approval.order_id) != str(order_id):
        error("OVERRIDE_BINDING_MISMATCH_409", "审批令牌医嘱绑定不匹配", 409)
    if str(approval.plan_id) != str(plan_id):
        error("OVERRIDE_BINDING_MISMATCH_409", "审批令牌计划绑定不匹配", 409)
    if approval.override_type != str(override_type):
        error("OVERRIDE_BINDING_MISMATCH_409", "审批令牌类型不匹配", 409)
    if str(approval.dose) != str(dose) or str(approval.drug_code) != str(drug_code):
        error("OVERRIDE_BINDING_MISMATCH_409", "审批令牌剂量/药码绑定不匹配", 409)
    if str(approval.requester_id) == str(approval.approver_id):
        error("OVERRIDE_SELF_APPROVAL_403", "审批令牌双主体非法", 403)
    recomputed = _compute_action_hash(
        patient_id=approval.patient_id, encounter_id=approval.encounter_id,
        order_id=approval.order_id, plan_id=approval.plan_id,
        override_type=approval.override_type, reason_code=approval.reason_code,
        requester_id=approval.requester_id, approver_id=approval.approver_id,
        expires_at=approval.expires_at, dose=approval.dose, drug_code=approval.drug_code,
        auth_nonce=approval.auth_nonce,
    )
    if recomputed != approval.action_hash:
        error("OVERRIDE_BINDING_MISMATCH_409", "审批令牌动作散列不匹配", 409)
    if expected_action_hash is not None and str(expected_action_hash) != approval.action_hash:
        error("OVERRIDE_BINDING_MISMATCH_409", "审批令牌动作散列不匹配", 409)
    return approval


def finalize_approval_consume(approval: ClinicalOverrideApproval, *, mar_id, executed_by, now):
    updated = ClinicalOverrideApproval.objects.filter(
        pk=approval.pk, status="ISSUED", version=int(approval.version),
        expires_at__gt=now,
    ).update(
        status="CONSUMED", consumed_at=now, consumed_by=executed_by, consumed_mar_id=mar_id,
        version=int(approval.version) + 1, updated_at=now,
    )
    if updated != 1:
        fresh = ClinicalOverrideApproval.objects.filter(pk=approval.pk).first()
        if fresh and fresh.status == "CONSUMED":
            error("OVERRIDE_ALREADY_CONSUMED_409", "审批令牌已消费", 409)
        error("OVERRIDE_EXPIRED_409", "审批令牌已过期或不可消费", 409)
    approval.refresh_from_db()
    OverrideConsumption.objects.create(
        approval=approval, approval_no=approval.approval_no, mar_id=mar_id,
        order_id=approval.order_id, plan_id=approval.plan_id,
        override_type=approval.override_type, consumed_by=executed_by,
        consumed_at=now, action_hash_snapshot=approval.action_hash,
    )
    return approval


@command
def consume_override_approval(ctx, approval_no, patient_id, encounter_id, order_id, plan_id,
                              override_type, dose=None, drug_code=None,
                              expected_action_hash=None, mar_id=None):
    require_roles(ctx, CLINICAL, code="OVERRIDE_FORBIDDEN_403")
    order = lock_row(ClinicalOrder, order_id)
    plan = lock_row(OrderExecutionPlan, plan_id)
    if plan.order_id != order.pk:
        error("OVERRIDE_BINDING_MISMATCH_409", "计划不属于该医嘱", 409)
    if not encounter_access_allowed(ctx.staff, order.encounter_id):
        error("OVERRIDE_FORBIDDEN_403", "跨病区消费审批令牌被拒绝", 403)
    now = db_now()
    expected_dose = decimal_value(dose, field="剂量", positive=True) if dose is not None else order.dose
    expected_code = str(drug_code) if drug_code is not None else order.drug_code
    approval = prepare_approval_for_consume(
        approval_no, patient_id=patient_id, encounter_id=encounter_id, order_id=order.pk,
        plan_id=plan.pk, override_type=override_type, dose=expected_dose,
        drug_code=expected_code, now=now, expected_action_hash=expected_action_hash,
    )
    gate = evaluate_skin_gate_in_tx(order, plan, now=now)
    if not gate["allowed"]:
        error("SKIN_TEST_BLOCKED_409", "皮试硬闸未通过，令牌不得消费", 409,
              {"reason_code": gate["reason_code"]})
    target_mar = uuid_value(mar_id) if mar_id else uuid4()
    finalize_approval_consume(
        approval, mar_id=target_mar, executed_by=ctx.actor_id, now=now,
    )
    ctx.emit("override_approval", approval.pk, "OverrideConsumed",
             approval_id=approval.pk, approval_no=approval.approval_no,
             order_id=order.pk, plan_id=plan.pk, mar_id=target_mar)
    ctx.commit("CONSUME_OVERRIDE_APPROVAL", resource_type="override_approval",
               resource_id=approval.pk, detail={"override_type": approval.override_type})
    result = approval_dto(approval)
    result["consumed_mar_id"] = str(target_mar)
    return result


@command
def revoke_override_approval(ctx, approval_no, expected_version=None, reason=""):
    probe = ClinicalOverrideApproval.objects.filter(approval_no=str(approval_no)).first()
    if probe is None:
        error("OVERRIDE_NOT_FOUND_404", "审批令牌不存在", 404)
    order = lock_row(ClinicalOrder, probe.order_id)
    plan = lock_row(OrderExecutionPlan, probe.plan_id)
    approval = lock_row(ClinicalOverrideApproval, probe.pk)
    if str(approval.approver_id) != str(ctx.actor_id) and ctx.role not in {"sys_admin", "ops_director"}:
        error("OVERRIDE_FORBIDDEN_403", "仅签发人或授权管理员可撤销", 403)
    if approval.status != "ISSUED":
        error("OVERRIDE_NOT_REVOCABLE_409", "仅 ISSUED 令牌可撤销", 409)
    expect_version(approval, expected_version, code="OVERRIDE_STALE_409")
    cas_update(approval, expected_version=expected_version, code="OVERRIDE_STALE_409",
               status="REVOKED")
    ctx.emit("override_approval", approval.pk, "OverrideRevoked", approval_id=approval.pk,
             approval_no=approval.approval_no, reason=str(reason or ""))
    ctx.commit("REVOKE_OVERRIDE_APPROVAL", resource_type="override_approval",
               resource_id=approval.pk, detail={"reason": str(reason or "")})
    return approval_dto(approval)


def expire_override_approvals(batch_size: int = 100):
    now = db_now()
    count = 0
    with transaction.atomic():
        ids = list(
            ClinicalOverrideApproval.objects.filter(status="ISSUED", expires_at__lte=now)
            .order_by("pk").values_list("id", flat=True)[:max(1, int(batch_size))]
        )
        if ids:
            rows = kernel.lock_rows(ClinicalOverrideApproval, ids)
            for approval in rows:
                if approval.status == "ISSUED" and approval.expires_at <= now:
                    ClinicalOverrideApproval.objects.filter(
                        pk=approval.pk, status="ISSUED", version=int(approval.version),
                    ).update(status="EXPIRED", version=int(approval.version) + 1, updated_at=now)
                    count += 1
            kernel.record_audit(
                actor_id="system", actor_role="system", action="EXPIRE_OVERRIDE_APPROVALS",
                resource_type="override_approval", resource_id="batch",
                detail={"expired_count": count},
            )
    return {"expired_count": count}


def get_override_approval(approval_no, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | PHARMACISTS | APPROVER_ROLES | {"sec_auditor"}:
        error("FORBIDDEN_403", "无权查看审批令牌", 403)
    approval = ClinicalOverrideApproval.objects.filter(approval_no=str(approval_no)).first()
    if approval is None:
        error("OVERRIDE_NOT_FOUND_404", "审批令牌不存在", 404)
    if staff["role"] not in GLOBAL_READ_ROLES and not encounter_access_allowed(
        staff, approval.encounter_id,
    ):
        error("OVERRIDE_FORBIDDEN_403", "跨病区查看审批令牌被拒绝", 403)
    return approval_dto(approval)


def list_override_approvals(order_id=None, plan_id=None, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | PHARMACISTS | APPROVER_ROLES | {"sec_auditor"}:
        error("FORBIDDEN_403", "无权查看审批令牌", 403)
    rows = ClinicalOverrideApproval.objects.all().order_by("-created_at")
    explicit = order_id is not None or plan_id is not None
    if order_id not in (None, ""):
        rows = rows.filter(order_id=uuid_value(order_id))
    if plan_id not in (None, ""):
        rows = rows.filter(plan_id=uuid_value(plan_id))
    if staff["role"] not in GLOBAL_READ_ROLES:
        candidate_count = rows.count()
        rows = rows.filter(encounter_id__in=authorized_encounter_ids(staff))
        if explicit and candidate_count > 0 and rows.count() == 0:
            error("OVERRIDE_FORBIDDEN_403", "跨病区查看审批令牌被拒绝", 403)
    return {"count": rows.count(), "approvals": [approval_dto(item) for item in rows]}
