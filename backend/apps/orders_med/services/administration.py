"""统一给药管道：五查八对、最小间隔、皮试硬闸、令牌原子消费与同事务副作用。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.db import transaction

from apps.kernel import facade as kernel
from apps.patient_resource import facade as pr

from ..models import (
    ClinicalOrder, DispenseReturn, DrugCatalog, DrugInventoryBatch, LongOrderPlanBinding,
    MedAdminEventLink, MedicationAdministration, MedicationTask, OrderExecutionPlan,
    PharmacyDispense, PharmacyDispenseLine, PrnAdministrationGuard, TempOrderQuota,
)
from .approvals import finalize_approval_consume, prepare_approval_for_consume
from .common import (
    CLINICAL, CONTROLLED_ROUTES, PHYSICIANS, cas_update, command, db_now, decimal_value,
    encounter_dto, error, expect_version, int_value, jsonable, local_parts, lock_row,
    require_care_relation, require_roles, row_or_404, same_id, text_value, today_shanghai, utc_iso,
    uuid_value,
)
from .pharmacy import net_dispensed_qty
from .schedules import prn_rules_check
from .skin_tests import evaluate_skin_gate_in_tx


def validate_five_rights(patient_no, batch_no, dose_given, route):
    pno = text_value(patient_no, field="患者腕带号", max_length=64)
    bno = text_value(batch_no, field="批号", max_length=64)
    amount = decimal_value(dose_given, field="给药剂量", positive=True)
    route_value = text_value(route, field="给药途径", max_length=16).upper()
    if route_value not in CONTROLLED_ROUTES:
        error("ROUTE_INVALID_422", "给药途径不在受控枚举", 422)
    return pno, bno, amount, route_value


def _lock_order_plan(plan_id, order_id=None):
    if order_id is not None and isinstance(order_id, str) and not order_id.strip():
        order_id = None
    probe = row_or_404(OrderExecutionPlan, plan_id, code="PLAN_NOT_FOUND_404", message="执行计划不存在")
    if order_id is not None and str(uuid_value(order_id)) != str(probe.order_id):
        error("PLAN_ORDER_MISMATCH_422", "计划不属于该医嘱", 422)
    order = lock_row(ClinicalOrder, probe.order_id)
    plan = lock_row(OrderExecutionPlan, probe.pk)
    return order, plan


def require_admin_access(ctx, order: ClinicalOrder, patient_id=None):
    require_roles(ctx, CLINICAL, code="ADMIN_FORBIDDEN_403")
    if isinstance(patient_id, str) and not patient_id.strip():
        patient_id = None
    if patient_id is not None and str(uuid_value(patient_id)) != str(order.patient_id):
        error("FORBIDDEN_403", "跨患者给药被拒绝", 403)
    encounter = encounter_dto(order.encounter_id)
    if str(encounter.get("patient_id")) != str(order.patient_id):
        error("ENCOUNTER_PATIENT_MISMATCH_409", "患者与就诊归属不一致", 409)
    if ctx.role in PHYSICIANS:
        require_care_relation(ctx, encounter, roles=PHYSICIANS, code="ADMIN_FORBIDDEN_403")
    elif ctx.role == "nurse":
        if ctx.staff.get("department_code") != encounter.get("department_code"):
            error("ADMIN_FORBIDDEN_403", "越病区给药被拒绝", 403)
    return encounter


def check_dispensed_batch_locked(order: ClinicalOrder, batch_no: str, dose_given: Decimal):
    """在 L6→L7 锁定后按 L8 批次→L9 发药单锁序校验已发药批次。"""
    line_probe = (
        PharmacyDispenseLine.objects.filter(
            dispense__order=order, drug_code=order.drug_code, batch__batch_no=batch_no,
            dispense__status__in=("DISPENSED", "PARTIALLY_RETURNED"),
        ).order_by("dispense__created_at", "fefo_rank").first()
    )
    if line_probe is None:
        error("NOT_DISPENSED_409", "无对应已发药记录", 409)
    batch = kernel.lock_one(DrugInventoryBatch, line_probe.batch_id)
    dispense = kernel.lock_one(PharmacyDispense, line_probe.dispense_id)
    line = PharmacyDispenseLine.objects.filter(pk=line_probe.pk).first()
    if dispense.status not in ("DISPENSED", "PARTIALLY_RETURNED"):
        error("NOT_DISPENSED_409", "发药单状态无效", 409)
    if (line.drug_code != order.drug_code or batch.drug_code != order.drug_code
            or batch.batch_no != batch_no or batch.warehouse_id != line.warehouse_id):
        error("BATCH_MISMATCH_422", "批次与发药明细不一致", 422)
    if batch.status in ("RECALLED", "QUARANTINE", "EXPIRED"):
        error("BATCH_MISMATCH_422", "批次已召回/隔离/过期，禁止给药", 422)
    today = today_shanghai(db_now())
    if batch.expiry_date < today:
        error("BATCH_MISMATCH_422", "批次已过期", 422)
    administered = MedicationAdministration.objects.filter(
        order=order, status__in=("EXECUTED", "RETROSPECTIVE"),
    )
    administered_total = sum((row.dose_given for row in administered), Decimal("0"))
    this_batch_lines = PharmacyDispenseLine.objects.filter(
        batch=batch, dispense__order=order,
    ).exclude(dispense__status="CANCELLED")
    batch_dispensed = sum((row.qty for row in this_batch_lines), Decimal("0"))
    batch_administered = sum(
        (row.dose_given for row in administered.filter(batch=batch)), Decimal("0"),
    )
    if batch_administered + dose_given > batch_dispensed:
        error("NOT_DISPENSED_409", "该批次给药剂量超过该批次实发量", 409)
    net_dispensed = net_dispensed_qty(order)
    if administered_total + dose_given > net_dispensed:
        error("NOT_DISPENSED_409", "给药剂量超过有效发药量", 409)
    if administered_total + dose_given > order.authorized_qty:
        error("ADMIN_EXCEEDS_AUTHORIZED_409", "给药剂量超过医嘱授权总量", 409)
    return batch, line, dispense


def _resolve_min_interval(order: ClinicalOrder, plan: OrderExecutionPlan, catalog) -> int:
    for value in (
        order.min_interval_minutes, plan.min_interval_minutes,
        catalog.min_interval_minutes if catalog else 0,
    ):
        if value and int(value) > 0:
            return int(value)
    return 0


@command
def execute_medication_administration(ctx, plan_id, order_id=None, admin_seq=1, patient_id=None,
                                      patient_no=None, batch_no=None, dose_given=None, route=None,
                                      indication_code=None, approval_no=None):
    pno, bno, amount, route_value = validate_five_rights(patient_no, batch_no, dose_given, route)
    order, plan = _lock_order_plan(plan_id, order_id)
    require_admin_access(ctx, order, patient_id=patient_id)
    now = db_now()
    if order.status == "DISCONTINUED":
        error("ORDER_DISCONTINUED_409", "已停嘱医嘱禁止给药", 409)
    if order.status != "ACTIVE":
        error("ORDER_NOT_ACTIVE_409", "医嘱未生效或已终态", 409)
    seq = int_value(admin_seq, field="给药序号", minimum=1)
    if MedicationAdministration.objects.filter(plan=plan, admin_seq=seq).exists():
        error("ADMIN_DUPLICATE_409", "同一计划序号已执行给药", 409)
    if plan.status == "EXECUTED":
        error("ADMIN_DUPLICATE_409", "计划已执行，禁止重复给药", 409)
    if plan.status == "PAUSED":
        error("PLAN_PAUSED_409", "计划已暂停，禁止给药", 409)
    if plan.status == "CANCELLED":
        error("PLAN_CANCELLED_409", "计划已取消", 409)
    if plan.status == "PLANNED":
        early_window = int(plan.window_seconds or 0)
        if now >= plan.planned_at - timedelta(seconds=early_window):
            plan.status = "READY"
            plan.version = int(plan.version) + 1
            plan.updated_at = now
            plan.save(update_fields=["status", "version", "updated_at"])
    if plan.status not in ("READY", "RUNNING"):
        error("PLAN_NOT_READY_409", "计划未就绪", 409)
    if order.total_doses and int(order.total_doses) > 0:
        executed_total = MedicationAdministration.objects.filter(
            order=order, status__in=("EXECUTED", "RETROSPECTIVE"),
        ).count()
        if executed_total >= int(order.total_doses):
            error("ORDER_TOTAL_DOSES_EXCEEDED", "医嘱超过总剂次硬上限，禁止继续给药", 409)
    catalog = DrugCatalog.objects.filter(drug_code=order.drug_code).first()
    is_prn = order.freq_code in ("PRN", "LONG_PRN") or plan.rule_type in ("PRN", "LONG_PRN")
    is_temp = order.freq_code == "TEMP" or plan.rule_type == "TEMP"
    if order.freq_code == "LONG" or plan.rule_type == "LONG":
        binding = LongOrderPlanBinding.objects.filter(order=order).first()
        if (binding is None or binding.plan_id != plan.pk or not binding.verified_by
                or not binding.verified_at):
            error("LONG_PLAN_NOT_BOUND_409", "LONG 医嘱未校对绑定到该计划", 409)
    if not is_prn:
        last = (
            MedicationAdministration.objects.filter(
                order=order, status__in=("EXECUTED", "RETROSPECTIVE"),
            ).order_by("-administered_at", "-id").first()
        )
        interval = _resolve_min_interval(order, plan, catalog)
        if last is not None and interval > 0 and (now - last.administered_at).total_seconds() < interval * 60:
            interval_violation = True
        else:
            interval_violation = False
    else:
        interval = _resolve_min_interval(order, plan, catalog)
        interval_violation = False
    window_violation = False
    if not is_prn and int(plan.window_seconds or 0) > 0:
        if abs((now - plan.planned_at).total_seconds()) > int(plan.window_seconds):
            window_violation = True
    need_types = []
    if interval_violation:
        need_types.append("MIN_INTERVAL_OVERRIDE")
    if window_violation:
        need_types.append("WINDOW_OVERRIDE")
    if need_types and not approval_no:
        if "MIN_INTERVAL_OVERRIDE" in need_types:
            error("MIN_INTERVAL_NOT_MET_409", "未达到最小给药间隔且缺少授权令牌", 409)
        error("WINDOW_OVERRIDE_REQUIRED_409", "超出计划给药窗且缺少授权令牌", 409)
    approval = None
    if approval_no:
        expected_type = need_types[0] if need_types else None
        if expected_type is None:
            probe = __import__(
                "apps.orders_med.models", fromlist=["ClinicalOverrideApproval"],
            ).ClinicalOverrideApproval.objects.filter(approval_no=str(approval_no)).first()
            expected_type = probe.override_type if probe else "UNKNOWN"
        approval = prepare_approval_for_consume(
            approval_no, patient_id=order.patient_id, encounter_id=order.encounter_id,
            order_id=order.pk, plan_id=plan.pk, override_type=expected_type, dose=order.dose,
            drug_code=order.drug_code, now=now,
        )
    gate = evaluate_skin_gate_in_tx(order, plan, now=now)
    if not gate["allowed"]:
        error("SKIN_TEST_BLOCKED_409", "皮试硬闸阻断给药（令牌不可绕过）", 409,
              {"reason_code": gate["reason_code"]})
    guard = None
    if is_prn:
        local_date, _ = local_parts(now)
        guard, _created = PrnAdministrationGuard.objects.get_or_create(
            order=order, local_date=local_date,
            defaults={"patient_id": order.patient_id, "version": 0},
        )
        guard = kernel.lock_one(PrnAdministrationGuard, guard.pk)
        max_per_day = int(order.prn_max_per_day or (catalog.prn_max_per_day if catalog else 0) or 0)
        max_daily = order.max_daily_dose if order.max_daily_dose and order.max_daily_dose > 0 else (
            catalog.daily_max_dose if catalog else Decimal("0")
        )
        prn_rules_check(
            order, guard, indication_code=indication_code, dose=amount, now=now,
            min_interval_minutes=interval, max_per_day=max_per_day, max_daily_dose=max_daily,
        )
    quota = None
    if is_temp:
        quota = TempOrderQuota.objects.filter(order=order).first()
        if quota is None:
            error("TEMP_QUOTA_MISSING_409", "TEMP 医嘱缺少总剂次配额", 409)
        if quota.expires_at is not None and now >= quota.expires_at:
            error("PLAN_EXPIRED_409", "TEMP 医嘱已到期", 409)
        if quota.used_doses >= quota.total_doses:
            error("TEMP_DOSE_LIMIT_409", "TEMP 医嘱超过总剂次配额", 409)
    batch, line, dispense = check_dispensed_batch_locked(order, bno, amount)
    if need_types and approval is not None and len(need_types) > 1:
        error("WINDOW_OVERRIDE_REQUIRED_409", "超窗与最小间隔需分别授权，单令牌不足", 409)
    updated_plan = OrderExecutionPlan.objects.filter(
        pk=plan.pk, status__in=("READY", "RUNNING"), version=int(plan.version),
    ).update(
        status="EXECUTED", executed_at=now, executed_count=int(plan.executed_count) + 1,
        version=int(plan.version) + 1, updated_at=now,
    )
    if updated_plan != 1:
        error("ADMIN_DUPLICATE_409", "计划状态已变化，禁止重复给药", 409)
    plan.refresh_from_db()
    if guard is not None:
        cas_update(
            guard, code="PRN_GUARD_CONFLICT_409",
            given_count=int(guard.given_count) + 1,
            given_dose=guard.given_dose + amount, last_admin_at=now,
        )
    if quota is not None:
        updated_quota = TempOrderQuota.objects.filter(
            pk=quota.pk, version=int(quota.version), used_doses__lt=quota.total_doses,
        ).update(used_doses=int(quota.used_doses) + 1, version=int(quota.version) + 1,
                 updated_at=now)
        if updated_quota != 1:
            error("TEMP_DOSE_LIMIT_409", "TEMP 配额并发冲突", 409)
        quota.refresh_from_db()
    mar_uuid = uuid4()
    if approval is not None:
        finalize_approval_consume(approval, mar_id=mar_uuid, executed_by=ctx.actor_id, now=now)
    mar = MedicationAdministration.objects.create(
        id=mar_uuid, order=order, plan=plan, admin_seq=seq, encounter_id=order.encounter_id,
        patient_id=order.patient_id, patient_no=pno, drug_code=order.drug_code, batch=batch,
        batch_no=bno, dose_given=amount, route=route_value, administered_at=now,
        is_retrospective=False, retrospective_review_id=None,
        approval_no=str(approval_no or ""), min_interval_minutes_snapshot=interval,
        executed_by=ctx.actor_id, status="EXECUTED", idempotency_key=ctx.key[:128], version=1,
    )
    task = MedicationTask.objects.create(
        order=order, plan=plan, patient_id=order.patient_id, status="COMPLETED",
        completed_at=now, completed_by=ctx.actor_id, version=1,
    )
    ctx.emit("medication_admin", mar.pk, "NURSE_ADMINISTERED", mar_id=mar.pk,
             order_id=order.pk, plan_id=plan.pk, drug_code=order.drug_code,
             dose_given=str(amount), route=route_value, batch_id=batch.pk,
             administered_at=utc_iso(now))
    event_ids, outbox_ids = ctx.commit(
        "EXECUTE_MEDICATION_ADMINISTRATION", resource_type="medication_administration",
        resource_id=mar.pk,
        detail={"order_id": str(order.pk), "plan_id": str(plan.pk), "dose_given": str(amount),
                "approval_consumed": bool(approval)},
    )
    event_uuid = uuid_value(event_ids[0])
    MedAdminEventLink.objects.create(mar=mar, event_id=event_uuid, task=task)
    return {
        "mar_id": str(mar.pk), "status": mar.status, "plan_status": plan.status,
        "event_id": event_ids[0], "outbox_event_id": outbox_ids[0] if outbox_ids else None,
        "task_id": str(task.pk), "administered_at": utc_iso(now),
        "order_id": str(order.pk), "plan_id": str(plan.pk), "batch_id": str(batch.pk),
        "batch_no": bno, "dose_given": str(amount), "route": route_value,
        "approval_no": str(approval_no or "") or None,
        "approval_consumed": bool(approval), "idempotency_key": ctx.key,
    }


def check_min_interval(order_id, plan_id=None, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL:
        error("FORBIDDEN_403", "无权校验给药间隔", 403)
    order = row_or_404(ClinicalOrder, order_id, code="ORDER_NOT_FOUND_404", message="医嘱不存在")
    plan = None
    if plan_id is not None:
        plan = row_or_404(OrderExecutionPlan, plan_id, code="PLAN_NOT_FOUND_404", message="计划不存在")
    now = db_now()
    catalog = DrugCatalog.objects.filter(drug_code=order.drug_code).first()
    interval = _resolve_min_interval(order, plan or type("P", (), {"min_interval_minutes": 0})(), catalog)
    last = MedicationAdministration.objects.filter(
        order=order, status__in=("EXECUTED", "RETROSPECTIVE"),
    ).order_by("-administered_at", "-id").first()
    met = True
    if last and interval > 0:
        met = (now - last.administered_at).total_seconds() >= interval * 60
    return {
        "order_id": str(order.pk), "min_interval_minutes": interval,
        "last_administered_at": utc_iso(last.administered_at) if last else None,
        "interval_met": met, "checked_at": utc_iso(now),
    }


GLOBAL_MAR_ROLES = {"sys_admin", "ops_director", "sec_auditor"}


def _actor_ref(staff):
    return {"id": staff["id"], "role": staff["role"]}


def _break_glass_patient_ids(staff):
    ids = set()
    for ref in kernel.list_active_break_glass_patient_refs(_actor_ref(staff)):
        key = str(ref or "").strip()
        if not key:
            continue
        patient = None
        try:
            patient = pr.get_patient_ref(key)
        except Exception:
            found = pr.search_patients_dto(mrn=key, limit=1).get("items") or []
            patient = found[0] if found else None
        if patient and patient.get("patient_id"):
            ids.add(str(patient["patient_id"]))
    return ids


def _authorized_encounter_ids(staff):
    if staff["role"] in GLOBAL_MAR_ROLES:
        return None
    ids = set()

    def collect(**filters):
        offset = 0
        while True:
            res = pr.list_encounters_dto(limit=200, offset=offset, **filters)
            items = res.get("items") or []
            ids.update(str(item["encounter_id"]) for item in items if item.get("encounter_id"))
            if len(items) < 200:
                return
            offset += 200

    own_dept = staff.get("department_code") or ""
    if own_dept:
        collect(department_code=own_dept)
    if staff.get("id"):
        collect(attending_id=str(staff["id"]))
    for patient_id in _break_glass_patient_ids(staff):
        collect(patient_id=patient_id)
    return ids


def _mar_access_allowed(staff, mar, encounter=None):
    if staff["role"] in GLOBAL_MAR_ROLES:
        return True
    enc = encounter or encounter_dto(mar.encounter_id)
    if staff.get("department_code") and staff["department_code"] == enc.get("department_code"):
        return True
    if same_id(enc.get("attending_id"), staff.get("id")):
        return True
    actor_ref = _actor_ref(staff)
    if kernel.has_active_break_glass(actor_ref, str(mar.patient_id)):
        return True
    try:
        patient = pr.get_patient_ref(str(mar.patient_id))
        mrn = patient.get("mrn") if isinstance(patient, dict) else None
        if mrn and kernel.has_active_break_glass(actor_ref, str(mrn)):
            return True
    except Exception:
        pass
    return False


def get_mar(mar_id, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | {"pharmacist", "sys_admin", "ops_director", "sec_auditor"}:
        error("FORBIDDEN_403", "无权查看给药记录", 403)
    mar = row_or_404(MedicationAdministration, mar_id, code="MAR_NOT_FOUND_404", message="给药记录不存在")
    if not _mar_access_allowed(staff, mar):
        error("FORBIDDEN_403", "跨病区查看给药记录被拒绝", 403)
    link = MedAdminEventLink.objects.filter(mar=mar).first()
    return {
        "mar_id": str(mar.pk), "order_id": str(mar.order_id), "plan_id": str(mar.plan_id),
        "admin_seq": int(mar.admin_seq), "patient_id": str(mar.patient_id),
        "encounter_id": str(mar.encounter_id), "drug_code": mar.drug_code,
        "batch_id": str(mar.batch_id) if mar.batch_id else None, "batch_no": mar.batch_no,
        "dose_given": str(mar.dose_given), "route": mar.route,
        "administered_at": utc_iso(mar.administered_at), "is_retrospective": mar.is_retrospective,
        "retrospective_review_id": str(mar.retrospective_review_id) if mar.retrospective_review_id else None,
        "approval_no": mar.approval_no or None, "status": mar.status,
        "event_id": str(link.event_id) if link else None,
        "task_id": str(link.task_id) if link else None, "version": int(mar.version),
    }


def list_mars(order_id=None, plan_id=None, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | {"pharmacist", "sys_admin", "ops_director", "sec_auditor"}:
        error("FORBIDDEN_403", "无权查看给药记录", 403)
    rows = MedicationAdministration.objects.all().order_by("administered_at", "id")
    scope_ids = _authorized_encounter_ids(staff)
    if scope_ids is not None:
        rows = rows.filter(encounter_id__in=scope_ids)
    if order_id is not None:
        rows = rows.filter(order_id=uuid_value(order_id))
    if plan_id is not None:
        rows = rows.filter(plan_id=uuid_value(plan_id))
    return {"count": rows.count(), "administrations": [get_mar(str(item.pk), actor=actor) for item in rows]}
