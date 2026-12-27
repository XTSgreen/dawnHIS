"""执行计划排程：Asia/Shanghai 固定时点、间隔、PRN/LONG PRN 与 TEMP 多剂。"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

from apps.kernel import facade as kernel
from apps.patient_resource import facade as pr

from ..models import (
    ClinicalOrder, DrugCatalog, OrderExecutionPlan, PlanPauseHistory, PrnAdministrationGuard,
    TempOrderQuota,
)
from .common import (
    CLINICAL, PHARMACISTS, PHYSICIANS, SHANGHAI, aware_time, cas_update, command, db_now,
    decimal_value, encounter_dto, error, expect_version, int_value, local_parts, lock_row,
    parse_hhmm, require_care_relation, require_roles, row_or_404, text_value, utc_iso,
    uuid_value,
)

FIXED_TIMES = {
    "QD": ["08:00"],
    "BID": ["08:00", "20:00"],
    "TID": ["08:00", "12:00", "16:00"],
    "QID": ["08:00", "12:00", "16:00", "20:00"],
    "FIXED_TIMES": ["08:00", "12:00", "16:00", "20:00"],
}
FREQ_INTERVAL_HOURS = {
    "QD": 24, "BID": 12, "TID": 8, "QID": 6, "Q8H": 8, "Q6H": 6,
    "Q12H": 12, "Q24H": 24, "Q4H": 4, "Q2H": 2, "Q1H": 1,
}
INTERVAL_RE = re.compile(r"^Q(\d+)H$")
MAX_PLANS = 200


def plan_dto(plan: OrderExecutionPlan) -> dict:
    return {
        "plan_id": str(plan.pk),
        "order_id": str(plan.order_id),
        "seq": int(plan.seq),
        "planned_at": utc_iso(plan.planned_at),
        "local_date": plan.local_date.isoformat() if plan.local_date else None,
        "local_time": plan.local_time.isoformat() if plan.local_time else None,
        "rule_type": plan.rule_type,
        "status": plan.status,
        "prn_flags": plan.prn_flags or {},
        "max_doses": plan.max_doses,
        "max_daily_dose": str(plan.max_daily_dose),
        "min_interval_minutes": int(plan.min_interval_minutes),
        "window_seconds": int(plan.window_seconds),
        "executed_count": int(plan.executed_count),
        "executed_at": utc_iso(plan.executed_at),
        "paused_at": utc_iso(plan.paused_at),
        "version": int(plan.version),
    }


def _require_schedule_actor(ctx, order: ClinicalOrder):
    require_roles(ctx, CLINICAL | PHARMACISTS, code="SCHEDULE_FORBIDDEN_403")
    encounter = encounter_dto(order.encounter_id)
    if ctx.role in PHYSICIANS:
        require_care_relation(ctx, encounter, roles=PHYSICIANS, code="SCHEDULE_FORBIDDEN_403")
    elif ctx.role == "nurse":
        if ctx.staff.get("department_code") != encounter.get("department_code"):
            error("SCHEDULE_FORBIDDEN_403", "缺少就诊科室关系", 403)


def _fixed_plan_times(start: datetime, end: datetime, times: list[str]) -> list[datetime]:
    parsed = sorted(parse_hhmm(item) for item in times)
    if not parsed:
        error("SCHEDULE_RULE_INVALID_422", "固定时点规则不能为空", 422)
    local_start = start.astimezone(SHANGHAI)
    local_end = end.astimezone(SHANGHAI)
    output: list[datetime] = []
    day = local_start.date()
    last_day = local_end.date()
    while day <= last_day:
        for clock in parsed:
            local_dt = datetime.combine(day, clock, tzinfo=SHANGHAI)
            utc_dt = local_dt.astimezone(dt_timezone.utc)
            if start <= utc_dt < end:
                output.append(utc_dt)
        day += timedelta(days=1)
    if len(output) > MAX_PLANS:
        error("SCHEDULE_RULE_INVALID_422", "计划数量超过上限", 422)
    return output


@command
def generate_execution_plans(ctx, order_id, rule_type=None, start_at=None, end_at=None,
                             timezone_name="Asia/Shanghai", fixed_times=None,
                             interval_hours=None, max_doses=None, total_doses=None):
    order = lock_row(ClinicalOrder, order_id)
    _require_schedule_actor(ctx, order)
    if str(timezone_name or "Asia/Shanghai") != "Asia/Shanghai":
        error("TIMEZONE_INVALID_422", "排程时区必须为 Asia/Shanghai", 422)
    if order.status != "ACTIVE":
        error("ORDER_NOT_ACTIVE_409", "仅生效医嘱可生成执行计划", 409)
    if OrderExecutionPlan.objects.filter(order=order).exists():
        error("PLAN_DUPLICATE_409", "该医嘱已生成执行计划", 409)
    now = db_now()
    start = aware_time(start_at, "开始时间") if start_at is not None else (
        order.start_at or now
    )
    end = aware_time(end_at, "结束时间") if end_at is not None else order.end_at
    if end is not None and end <= start:
        error("SCHEDULE_RULE_INVALID_422", "结束时间必须晚于开始时间", 422)
    rule = str(rule_type or order.freq_code or "").strip().upper()
    if rule == "FIXED_TIME":
        rule = "FIXED_TIMES"
    max_d = int_value(max_doses, field="最大剂次", minimum=1) if max_doses is not None else order.max_doses
    total_d = int_value(total_doses, field="总剂次", minimum=1) if total_doses is not None else order.total_doses
    order_total = int(order.total_doses) if order.total_doses and int(order.total_doses) > 0 else None
    if order_total is not None:
        total_d = order_total if total_d is None else min(int(total_d), order_total)
        if max_d is not None:
            max_d = min(int(max_d), order_total)
    prn_flags = {}
    quota_total = None
    if rule == "STAT":
        times = [now]
        max_d = 1
    elif rule in ("PRN", "LONG_PRN"):
        count = int(max_d or total_d or 1)
        if count <= 0:
            error("PRN_LIMIT_INVALID_422", "PRN 剂次上限无效", 422)
        times = [start] * count
        prn_flags = {
            "prn": True,
            "indication_codes": list(order.indication_codes or []),
            "prn_max_per_day": int(order.prn_max_per_day or 0),
        }
        max_d = count
    elif rule == "TEMP":
        count = int(total_d or max_d or 0)
        if count <= 0:
            error("SCHEDULE_RULE_INVALID_422", "TEMP 医嘱必须指定总剂次", 422)
        step_hours = Decimal(str(interval_hours)) if interval_hours is not None else (
            Decimal(order.min_interval_minutes) / Decimal(60) if order.min_interval_minutes else Decimal(1)
        )
        if step_hours <= 0:
            error("SCHEDULE_RULE_INVALID_422", "TEMP 间隔无效", 422)
        times = [start + timedelta(hours=float(step_hours * i)) for i in range(count)]
        quota_total = count
        max_d = count
    elif rule == "LONG":
        times = [start]
        max_d = 1
    elif rule in FIXED_TIMES:
        if total_d and end is None and rule in FREQ_INTERVAL_HOURS:
            count = int(total_d)
            if count <= 0:
                error("SCHEDULE_RULE_INVALID_422", "总剂次无效", 422)
            if count > MAX_PLANS:
                error("SCHEDULE_RULE_INVALID_422", "计划数量超过上限", 422)
            interval = timedelta(hours=FREQ_INTERVAL_HOURS[rule])
            times = [start + interval * i for i in range(count)]
            max_d = count
        else:
            if end is None:
                end = start + timedelta(days=1)
            configured = fixed_times if fixed_times is not None else FIXED_TIMES.get(rule)
            if not isinstance(configured, list) or not configured:
                error("SCHEDULE_RULE_INVALID_422", "固定时点规则无效", 422)
            times = _fixed_plan_times(start, end, [str(item) for item in configured])
            if not times:
                error("SCHEDULE_RULE_INVALID_422", "给药窗内无可用时点", 422)
    else:
        match = INTERVAL_RE.match(rule)
        if not match:
            error("SCHEDULE_RULE_INVALID_422", "不支持的频次规则", 422)
        hours = int(match.group(1))
        if hours <= 0:
            error("SCHEDULE_RULE_INVALID_422", "间隔小时无效", 422)
        limit = int(total_d or max_d or 12)
        if end is not None:
            times = []
            cursor = start
            while cursor < end and len(times) < min(limit, MAX_PLANS):
                times.append(cursor)
                cursor = cursor + timedelta(hours=hours)
        else:
            times = [start + timedelta(hours=hours * i) for i in range(limit)]
        if len(times) > MAX_PLANS:
            error("SCHEDULE_RULE_INVALID_422", "计划数量超过上限", 422)
    if total_d and int(total_d) > 0:
        times = times[: int(total_d)]
    if quota_total is not None:
        TempOrderQuota.objects.create(
            order=order, total_doses=quota_total, used_doses=0, expires_at=end, version=1,
        )
    plans: list[OrderExecutionPlan] = []
    for index, planned in enumerate(times, start=1):
        local_date, local_time = local_parts(planned)
        status = "READY" if planned <= now else "PLANNED"
        plan = OrderExecutionPlan.objects.create(
            order=order, seq=index, planned_at=planned, local_date=local_date,
            local_time=local_time, rule_type=rule, status=status, prn_flags=prn_flags,
            max_doses=max_d, max_daily_dose=order.max_daily_dose,
            min_interval_minutes=int(order.min_interval_minutes or 0),
            window_seconds=int(order.window_seconds or 0),
        )
        plans.append(plan)
    ctx.emit("execution_plan", order.pk, "PlansGenerated", order_id=order.pk,
             plan_ids=[str(item.pk) for item in plans], count=len(plans), rule_type=rule,
             timezone="Asia/Shanghai")
    ctx.commit("GENERATE_EXECUTION_PLANS", resource_type="clinical_order", resource_id=order.pk,
               detail={"plan_count": len(plans), "rule_type": rule})
    return {
        "order_id": str(order.pk), "rule_type": rule, "timezone": "Asia/Shanghai",
        "plan_ids": [str(item.pk) for item in plans],
        "plans": [plan_dto(item) for item in plans],
        "total_count": len(plans),
    }


def _lock_plan_with_order(plan_id):
    plan = row_or_404(OrderExecutionPlan, plan_id, code="PLAN_NOT_FOUND_404", message="执行计划不存在")
    order = lock_row(ClinicalOrder, plan.order_id)
    plan = lock_row(OrderExecutionPlan, plan.pk)
    return order, plan


@command
def pause_plan(ctx, plan_id, reason="", expected_version=None):
    order, plan = _lock_plan_with_order(plan_id)
    _require_schedule_actor(ctx, order)
    if plan.status not in ("READY", "RUNNING"):
        error("PLAN_NOT_PAUSABLE_409", "当前计划状态不可暂停", 409)
    expect_version(plan, expected_version, code="PLAN_STALE_409")
    now = db_now()
    cas_update(plan, expected_version=expected_version, code="PLAN_STALE_409",
               status="PAUSED", paused_at=now)
    PlanPauseHistory.objects.create(
        plan=plan, action="PAUSE", reason=str(reason or ""), actor_id=ctx.actor_id, occurred_at=now,
    )
    ctx.emit("execution_plan", plan.pk, "PlanPaused", plan_id=plan.pk, order_id=order.pk,
             reason=str(reason or ""), version=int(plan.version))
    ctx.commit("PAUSE_PLAN", resource_type="execution_plan", resource_id=plan.pk,
               detail={"status": plan.status, "version": int(plan.version)})
    return plan_dto(plan)


@command
def resume_plan(ctx, plan_id, expected_version=None, resume_at=None):
    order, plan = _lock_plan_with_order(plan_id)
    _require_schedule_actor(ctx, order)
    if order.status == "DISCONTINUED":
        error("RESUME_AFTER_DISCONTINUE_409", "停嘱后不可恢复计划", 409)
    if plan.status != "PAUSED":
        error("PLAN_NOT_PAUSED_409", "计划不在暂停状态", 409)
    expect_version(plan, expected_version, code="PLAN_STALE_409")
    now = db_now()
    updates = {"status": "READY", "paused_at": None}
    if resume_at is not None:
        planned = aware_time(resume_at, "恢复时点")
        if planned > now:
            updates["status"] = "PLANNED"
        local_date, local_time = local_parts(planned)
        updates.update(planned_at=planned, local_date=local_date, local_time=local_time)
    cas_update(plan, expected_version=expected_version, code="PLAN_STALE_409", **updates)
    PlanPauseHistory.objects.create(
        plan=plan, action="RESUME", reason="resume", actor_id=ctx.actor_id, occurred_at=now,
    )
    ctx.emit("execution_plan", plan.pk, "PlanResumed", plan_id=plan.pk, order_id=order.pk,
             version=int(plan.version))
    ctx.commit("RESUME_PLAN", resource_type="execution_plan", resource_id=plan.pk,
               detail={"status": plan.status, "version": int(plan.version)})
    return plan_dto(plan)


@command
def cancel_plan(ctx, plan_id, reason="", expected_version=None):
    order, plan = _lock_plan_with_order(plan_id)
    _require_schedule_actor(ctx, order)
    if plan.status == "EXECUTED":
        error("PLAN_ALREADY_EXECUTED_409", "已执行计划不可取消", 409)
    if plan.status in ("CANCELLED", "FAILED", "COMPLETED"):
        error("PLAN_TERMINAL_409", "计划已处于终态", 409)
    if plan.status == "RUNNING":
        error("PLAN_NOT_CANCELLABLE_409", "执行中计划不可取消", 409)
    expect_version(plan, expected_version, code="PLAN_STALE_409")
    now = db_now()
    cas_update(plan, expected_version=expected_version, code="PLAN_STALE_409", status="CANCELLED")
    PlanPauseHistory.objects.create(
        plan=plan, action="CANCEL", reason=str(reason or ""), actor_id=ctx.actor_id, occurred_at=now,
    )
    ctx.emit("execution_plan", plan.pk, "PlanCancelled", plan_id=plan.pk, order_id=order.pk,
             reason=str(reason or ""), version=int(plan.version))
    ctx.commit("CANCEL_PLAN", resource_type="execution_plan", resource_id=plan.pk,
               detail={"status": plan.status, "version": int(plan.version)})
    return plan_dto(plan)


def prn_rules_check(order: ClinicalOrder, guard: PrnAdministrationGuard | None, *,
                    indication_code, dose: Decimal, now, min_interval_minutes: int,
                    max_per_day: int = 0, max_daily_dose: Decimal | None = None):
    allowed = set(order.indication_codes or [])
    if not indication_code or str(indication_code) not in allowed:
        error("PRN_INDICATION_REQUIRED_422", "PRN 给药必须提供受控适应证码", 422)
    if order.end_at is not None and now >= order.end_at:
        error("PRN_EXPIRED_409", "PRN 医嘱已过疗程截止时间", 409)
    given_count = int(guard.given_count) if guard else 0
    given_dose = guard.given_dose if guard else Decimal("0")
    last_at = guard.last_admin_at if guard else None
    if last_at is not None and min_interval_minutes > 0:
        if (now - last_at).total_seconds() < min_interval_minutes * 60:
            error("PRN_INTERVAL_NOT_MET_409", "未达到 PRN 最小给药间隔", 409)
    limit_count = int(max_per_day or order.prn_max_per_day or 0)
    if limit_count > 0 and given_count >= limit_count:
        error("PRN_DAILY_LIMIT_409", "PRN 超过每日最大给药次数", 409)
    daily_cap = max_daily_dose if max_daily_dose and max_daily_dose > 0 else order.max_daily_dose
    if daily_cap and daily_cap > 0 and given_dose + dose > daily_cap:
        error("PRN_DAILY_LIMIT_409", "PRN 超过每日最大剂量", 409)
    if order.max_doses:
        from ..models import MedicationAdministration
        total_admin = MedicationAdministration.objects.filter(
            order=order, status__in=("EXECUTED", "RETROSPECTIVE"),
        ).count()
        if total_admin >= int(order.max_doses):
            error("PRN_TOTAL_LIMIT_409", "PRN 超过总剂次上限", 409)
    return {
        "allowed": True,
        "given_count_today": given_count,
        "given_dose_today": str(given_dose),
        "last_admin_at": utc_iso(last_at),
        "remaining_count": (max(0, limit_count - given_count) if limit_count > 0 else None),
    }


def check_prn_eligibility(order_id, plan_id, indication_code, proposed_at=None, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | PHARMACISTS:
        error("FORBIDDEN_403", "无权校验 PRN", 403)
    order = row_or_404(ClinicalOrder, order_id, code="ORDER_NOT_FOUND_404", message="医嘱不存在")
    plan = row_or_404(OrderExecutionPlan, plan_id, code="PLAN_NOT_FOUND_404", message="计划不存在")
    if plan.order_id != order.pk:
        error("PLAN_ORDER_MISMATCH_422", "计划不属于该医嘱", 422)
    if order.status != "ACTIVE":
        error("ORDER_NOT_ACTIVE_409", "医嘱未生效", 409)
    if plan.status != "READY":
        error("PLAN_NOT_READY_409", "计划未就绪", 409)
    now = db_now()
    local_date, _ = local_parts(now)
    guard = PrnAdministrationGuard.objects.filter(order=order, local_date=local_date).first()
    catalog = DrugCatalog.objects.filter(drug_code=order.drug_code).first()
    max_per_day = int(order.prn_max_per_day or (catalog.prn_max_per_day if catalog else 0) or 0)
    result = prn_rules_check(
        order, guard, indication_code=indication_code, dose=order.dose, now=now,
        min_interval_minutes=int((catalog.min_interval_minutes if catalog and catalog.min_interval_minutes else order.min_interval_minutes) or 0),
        max_per_day=max_per_day, max_daily_dose=order.max_daily_dose,
    )
    result.update({"order_id": str(order.pk), "plan_id": str(plan.pk), "checked_at": utc_iso(now)})
    return result


def get_execution_plan(plan_id, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | PHARMACISTS | {"sys_admin", "ops_director", "sec_auditor"}:
        error("FORBIDDEN_403", "无权查看执行计划", 403)
    plan = row_or_404(OrderExecutionPlan, plan_id, code="PLAN_NOT_FOUND_404", message="执行计划不存在")
    return plan_dto(plan)


def list_plans(order_id=None, actor=None):
    from .common import staff_snapshot, require_read_access
    staff = staff_snapshot(actor)
    ctx = type("C", (), {"staff": staff, "actor_id": staff["id"]})()
    if order_id in (None, ""):
        if staff["role"] not in CLINICAL | PHARMACISTS | {"sys_admin", "ops_director", "sec_auditor"}:
            error("FORBIDDEN_403", "无权查看执行计划队列", 403)
        rows = list(
            OrderExecutionPlan.objects.filter(
                status__in=("PLANNED", "READY"), order__status="ACTIVE",
            ).select_related("order").order_by("planned_at", "seq", "pk")
        )
        encounter_ids = {str(plan.order.encounter_id) for plan in rows}
        encounter_refs = pr.get_encounter_refs_batch(encounter_ids)
        items = []
        for plan in rows:
            order = plan.order
            encounter = encounter_refs.get(str(order.encounter_id))
            if encounter is None:
                encounter = encounter_dto(order.encounter_id)
            try:
                require_read_access(ctx, encounter)
            except Exception as exc:
                if getattr(exc, "code", "") != "FORBIDDEN_403":
                    raise
                continue
            items.append({
                **plan_dto(plan),
                "order_id": str(order.pk), "encounter_id": str(order.encounter_id),
                "patient_id": str(order.patient_id), "drug_code": order.drug_code,
                "dose": str(order.dose), "dose_unit": order.dose_unit, "route": order.route,
                "status": plan.status, "scheduled_at": utc_iso(plan.planned_at),
            })
        return {"timezone": "Asia/Shanghai", "count": len(items), "plans": items}
    order = row_or_404(ClinicalOrder, order_id, code="ORDER_NOT_FOUND_404", message="医嘱不存在")
    encounter = encounter_dto(order.encounter_id)
    if staff["role"] not in {"sys_admin", "ops_director", "sec_auditor", "pharmacist"}:
        require_read_access(ctx, encounter)
    plans = OrderExecutionPlan.objects.filter(order=order).order_by("seq")
    items = [{
        **plan_dto(item),
        "order_id": str(order.pk), "encounter_id": str(order.encounter_id),
        "patient_id": str(order.patient_id), "drug_code": order.drug_code,
        "dose": str(order.dose), "dose_unit": order.dose_unit, "route": order.route,
        "status": item.status, "scheduled_at": utc_iso(item.planned_at),
    } for item in plans]
    return {"order_id": str(order.pk), "timezone": "Asia/Shanghai", "plans": items}
