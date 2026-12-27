"""历史给药补录独立通道：强制双人审签引用与不可变证据。"""

from __future__ import annotations

from uuid import uuid4

from apps.kernel import facade as kernel

from ..models import (
    MedicationAdministration, MedicationTask, MedAdminEventLink, OrderExecutionPlan,
    RetrospectiveAdminReview,
)
from .administration import (
    _lock_order_plan, check_dispensed_batch_locked, require_admin_access, validate_five_rights,
)
from .common import (
    CLINICAL, PHARMACISTS, aware_time, command, db_now, error, int_value, require_roles,
    text_value, utc_iso, uuid_value,
)
from .skin_tests import evaluate_skin_gate_in_tx


def _check_reviewers(reviewer_a_id, reviewer_b_id, password_a, password_b):
    try:
        rev_a = uuid_value(reviewer_a_id)
        rev_b = uuid_value(reviewer_b_id)
    except Exception:
        error("RETROSPECTIVE_REVIEW_REQUIRED_409", "补录必须提供双人审签", 409)
    if str(rev_a) == str(rev_b):
        error("RETROSPECTIVE_REVIEW_REQUIRED_409", "双人审签必须为两名不同人员", 409)
    if not password_a or not password_b:
        error("RETROSPECTIVE_REVIEW_REQUIRED_409", "双人审签必须各自独立认证", 409)
    for reviewer, password in ((rev_a, password_a), (rev_b, password_b)):
        snapshot = kernel.get_staff_identity_snapshot(reviewer)
        if (not snapshot or not snapshot.get("is_active")
                or snapshot.get("role") not in CLINICAL | PHARMACISTS):
            error("RETROSPECTIVE_REVIEW_REQUIRED_409", "审签人资格无效", 409)
        if not kernel.verify_staff_password(reviewer, str(password)):
            error("RETROSPECTIVE_REVIEW_REQUIRED_409", "审签人独立重认证失败", 409)
    return rev_a, rev_b


@command
def record_retrospective_administration(
        ctx, plan_id, order_id=None, admin_seq=1, patient_no=None, batch_no=None, dose_given=None,
        route=None, occurred_at=None, reason_code="", evidence_ref="",
        reviewer_a_id=None, reviewer_b_id=None, reviewer_a_password=None, reviewer_b_password=None,
        indication_code=None, approval_no=None):
    require_roles(ctx, CLINICAL, code="RETROSPECTIVE_NOT_ALLOWED_403")
    pno, bno, amount, route_value = validate_five_rights(patient_no, batch_no, dose_given, route)
    if not str(evidence_ref or "").strip():
        error("RETROSPECTIVE_EVIDENCE_MISSING_422", "补录必须提供证据引用", 422)
    reason = text_value(reason_code, field="补录原因", max_length=64)
    if occurred_at is None:
        error("RETROSPECTIVE_EVIDENCE_MISSING_422", "补录必须提供原始发生时间", 422)
    occurred = aware_time(occurred_at, "原始发生时间")
    rev_a, rev_b = _check_reviewers(
        reviewer_a_id, reviewer_b_id, reviewer_a_password, reviewer_b_password,
    )
    order, plan = _lock_order_plan(plan_id, order_id)
    require_admin_access(ctx, order)
    now = db_now()
    if occurred > now:
        error("RETROSPECTIVE_TIME_INVALID_422", "补录发生时间不得晚于服务端时间", 422)
    if order.status not in ("ACTIVE", "DISCONTINUED"):
        error("ORDER_NOT_ACTIVE_409", "医嘱状态不允许补录", 409)
    if order.total_doses and int(order.total_doses) > 0:
        executed_total = MedicationAdministration.objects.filter(
            order=order, status__in=("EXECUTED", "RETROSPECTIVE"),
        ).count()
        if executed_total >= int(order.total_doses):
            error("ORDER_TOTAL_DOSES_EXCEEDED", "医嘱超过总剂次硬上限，禁止继续补录", 409)
    seq = int_value(admin_seq, field="给药序号", minimum=1)
    if MedicationAdministration.objects.filter(plan=plan, admin_seq=seq).exists():
        error("ADMIN_DUPLICATE_409", "该计划序号已存在给药记录", 409)
    if plan.status not in ("READY", "RUNNING"):
        error("PLAN_NOT_READY_409", "计划状态不允许补录", 409)
    gate = evaluate_skin_gate_in_tx(order, plan, now=now)
    if not gate["allowed"]:
        error("SKIN_TEST_BLOCKED_409", "皮试硬闸阻断补录（令牌不可绕过）", 409,
              {"reason_code": gate["reason_code"]})
    batch, line, dispense = check_dispensed_batch_locked(order, bno, amount)
    updated_plan = OrderExecutionPlan.objects.filter(
        pk=plan.pk, status__in=("READY", "RUNNING"), version=int(plan.version),
    ).update(
        status="EXECUTED", executed_at=occurred, executed_count=int(plan.executed_count) + 1,
        version=int(plan.version) + 1, updated_at=now,
    )
    if updated_plan != 1:
        error("ADMIN_DUPLICATE_409", "计划状态已变化", 409)
    plan.refresh_from_db()
    mar_uuid = uuid4()
    review = RetrospectiveAdminReview.objects.create(
        mar_id=mar_uuid, order=order, plan=plan, reason_code=reason,
        evidence_ref=str(evidence_ref), reviewer_a=rev_a, reviewer_b=rev_b, reviewed_at=now,
    )
    from ..models import DrugCatalog
    catalog = DrugCatalog.objects.filter(drug_code=order.drug_code).first()
    interval = int(order.min_interval_minutes or plan.min_interval_minutes
                   or (catalog.min_interval_minutes if catalog else 0) or 0)
    mar = MedicationAdministration.objects.create(
        id=mar_uuid, order=order, plan=plan, admin_seq=seq, encounter_id=order.encounter_id,
        patient_id=order.patient_id, patient_no=pno, drug_code=order.drug_code, batch=batch,
        batch_no=bno, dose_given=amount, route=route_value, administered_at=occurred,
        is_retrospective=True, retrospective_review_id=review.pk,
        approval_no=str(approval_no or ""), min_interval_minutes_snapshot=interval,
        executed_by=ctx.actor_id, status="RETROSPECTIVE", idempotency_key=ctx.key[:128],
        version=1,
    )
    task = MedicationTask.objects.create(
        order=order, plan=plan, patient_id=order.patient_id, status="COMPLETED",
        completed_at=now, completed_by=ctx.actor_id, version=1,
    )
    ctx.emit("medication_admin", mar.pk, "RETROSPECTIVE_MEDICATION_ADMINISTERED",
             mar_id=mar.pk, order_id=order.pk, plan_id=plan.pk, drug_code=order.drug_code,
             dose_given=str(amount), route=route_value, batch_id=batch.pk,
             administered_at=utc_iso(occurred), retrospective_review_id=review.pk)
    event_ids, outbox_ids = ctx.commit(
        "RECORD_RETROSPECTIVE_ADMIN", resource_type="medication_administration",
        resource_id=mar.pk,
        detail={"order_id": str(order.pk), "plan_id": str(plan.pk),
                "retrospective_review_id": str(review.pk), "reason_code": reason},
    )
    MedAdminEventLink.objects.create(
        mar=mar, event_id=uuid_value(event_ids[0]), task=task,
    )
    return {
        "mar_id": str(mar.pk), "status": mar.status, "plan_status": plan.status,
        "is_retrospective": True, "retrospective_review_id": str(review.pk),
        "reviewer_a": str(rev_a), "reviewer_b": str(rev_b),
        "administered_at": utc_iso(occurred), "event_id": event_ids[0],
        "outbox_event_id": outbox_ids[0] if outbox_ids else None,
        "task_id": str(task.pk), "order_id": str(order.pk), "plan_id": str(plan.pk),
        "batch_id": str(batch.pk), "batch_no": bno, "dose_given": str(amount),
        "route": route_value, "approval_no": str(approval_no or "") or None,
    }
