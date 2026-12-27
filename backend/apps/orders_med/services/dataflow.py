"""响应式数据流医嘱侧系统入口：排程自动物化、停嘱撤回与患者上下文计数。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Count, Q

from apps.kernel import facade as kernel
from apps.patient_resource import facade as pr

from ..models import (
    ClinicalOrder, DrugCatalog, OrderExecutionPlan, PlanPauseHistory, SkinTestRecord,
    TempOrderQuota,
)
from .common import db_now, digest, error, local_parts, utc_iso, uuid_value
from .pharmacy import net_dispensed_qty
from .schedules import (
    FIXED_TIMES, FREQ_INTERVAL_HOURS, INTERVAL_RE, MAX_PLANS, _fixed_plan_times, plan_dto,
)

SYSTEM_ACTOR_ID = UUID("00000000-0000-0000-0000-000000000000")
MED_ORDER_TYPES = {"DRUG", "MEDICATION", "MED", "PHARMACY"}


def _is_med_type(value) -> bool:
    text = str(value or "").strip().upper()
    return text in MED_ORDER_TYPES or text.startswith(("MED", "DRUG"))


def get_order_dataflow(order_id, *, lock=False) -> dict | None:
    try:
        key = uuid_value(order_id)
    except Exception:
        return None
    qs = ClinicalOrder.objects.filter(pk=key)
    if lock and transaction.get_connection().in_atomic_block:
        qs = qs.select_for_update()
    row = qs.first()
    if row is None:
        return None
    department_code = ""
    try:
        encounter = pr.get_encounter(str(row.encounter_id))
        department_code = str((encounter or {}).get("department_code") or "")
    except Exception:
        department_code = ""
    catalog = DrugCatalog.objects.filter(drug_code=row.drug_code).first()
    return {
        "order_id": str(row.pk), "encounter_id": str(row.encounter_id),
        "patient_id": str(row.patient_id), "order_no": row.order_no,
        "order_type": row.order_type, "drug_code": row.drug_code,
        "item_code": row.drug_code, "dose": str(row.dose), "dose_unit": row.dose_unit,
        "route": row.route, "freq_code": row.freq_code, "status": row.status,
        "review_status": row.review_status, "authorized_qty": str(row.authorized_qty),
        "pack_dose": str(catalog.pack_dose) if catalog and catalog.pack_dose else "1",
        "department_code": department_code,
        "start_at": utc_iso(row.start_at), "end_at": utc_iso(row.end_at),
        "min_interval_minutes": int(row.min_interval_minutes or 0),
        "window_seconds": int(row.window_seconds or 0),
        "max_doses": row.max_doses, "total_doses": row.total_doses,
        "version": int(row.version),
    }


def _order_plan_payload(order, plans, rule, *, replayed=False, skipped_reason=""):
    payload = {
        "order_id": str(order.pk), "rule_type": rule, "timezone": "Asia/Shanghai",
        "plan_ids": [str(item.pk) for item in plans],
        "plans": [plan_dto(item) for item in plans],
        "total_count": len(plans), "replayed": bool(replayed),
    }
    if skipped_reason:
        payload["skipped"] = True
        payload["reason"] = skipped_reason
    return payload


def _plan_times(order, now, rule, fixed_times):
    start = order.start_at or now
    end = order.end_at
    max_d = order.max_doses
    total_d = order.total_doses
    prn_flags = {}
    quota_total = None
    if rule == "STAT":
        times, max_d = [now], 1
    elif rule in ("PRN", "LONG_PRN"):
        count = int(max_d or total_d or 1)
        if count <= 0:
            error("PRN_LIMIT_INVALID_422", "PRN 剂次上限无效", 422)
        times = [start] * count
        prn_flags = {
            "prn": True, "indication_codes": list(order.indication_codes or []),
            "prn_max_per_day": int(order.prn_max_per_day or 0),
        }
        max_d = count
    elif rule == "TEMP":
        count = int(total_d or max_d or 0)
        if count <= 0:
            error("TEMP_ORDER_TOTAL_REQUIRED_422", "TEMP 医嘱必须指定总剂次", 422)
        step = Decimal(str(order.min_interval_minutes)) / Decimal(60) if order.min_interval_minutes else Decimal(1)
        if step <= 0:
            error("SCHEDULE_RULE_INVALID_422", "TEMP 间隔无效", 422)
        times = [start + timedelta(hours=float(step * i)) for i in range(count)]
        quota_total, max_d = count, count
    elif rule == "LONG":
        times, max_d = [start], 1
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
            configured = fixed_times if isinstance(fixed_times, list) and fixed_times else FIXED_TIMES.get(rule)
            times = _fixed_plan_times(start, end, [str(item) for item in configured])
    else:
        match = INTERVAL_RE.match(rule)
        if not match:
            error("SCHEDULE_RULE_INVALID_422", "不支持的频次规则", 422)
        hours = int(match.group(1))
        if hours <= 0:
            error("SCHEDULE_RULE_INVALID_422", "间隔小时无效", 422)
        limit = int(total_d or max_d or 12)
        if end is not None:
            times, cursor = [], start
            while cursor < end and len(times) < min(limit, MAX_PLANS):
                times.append(cursor)
                cursor = cursor + timedelta(hours=hours)
        else:
            times = [start + timedelta(hours=hours * i) for i in range(limit)]
        if len(times) > MAX_PLANS:
            error("SCHEDULE_RULE_INVALID_422", "计划数量超过上限", 422)
    if total_d and int(total_d) > 0:
        times = times[: int(total_d)]
    return times, max_d, prn_flags, quota_total, end


def ensure_execution_plans_for_order(
    order_id, idempotency_key="", rule_type=None, fixed_times=None,
) -> dict:
    order_key = uuid_value(order_id)
    key = str(idempotency_key or f"dataflow:schedule:{order_key}").strip()[:128]
    request_hash = digest(
        ["ensure_execution_plans", str(order_key), str(rule_type or "")],
        purpose="om-dataflow-plan",
    )

    def run():
        with transaction.atomic():
            order = ClinicalOrder.objects.filter(pk=order_key).first()
            if order is None:
                error("ORDER_NOT_FOUND_404", "医嘱不存在", 404)
            existing = list(OrderExecutionPlan.objects.filter(order=order).order_by("seq"))
            if existing:
                return _order_plan_payload(
                    order, existing, existing[0].rule_type, replayed=True,
                )
            if order.status != "ACTIVE":
                return _order_plan_payload(
                    order, [], str(rule_type or order.freq_code or ""),
                    skipped_reason=f"ORDER_STATUS_{order.status}",
                )
            if not _is_med_type(order.order_type):
                return _order_plan_payload(
                    order, [], str(rule_type or order.freq_code or ""),
                    skipped_reason="NON_MED_ORDER",
                )
            now = db_now()
            rule = str(rule_type or order.freq_code or "").strip().upper()
            if rule == "FIXED_TIME":
                rule = "FIXED_TIMES"
            times, max_d, prn_flags, quota_total, end = _plan_times(
                order, now, rule, fixed_times,
            )
            if not times:
                return _order_plan_payload(order, [], rule, skipped_reason="NO_PLAN_TIME")
            if quota_total is not None:
                TempOrderQuota.objects.get_or_create(
                    order=order,
                    defaults={"total_doses": quota_total, "used_doses": 0,
                              "expires_at": end, "version": 1},
                )
            plans = []
            for index, planned in enumerate(times, start=1):
                local_date, local_time = local_parts(planned)
                plan = OrderExecutionPlan.objects.create(
                    order=order, seq=index, planned_at=planned,
                    local_date=local_date, local_time=local_time, rule_type=rule,
                    status="READY" if planned <= now else "PLANNED",
                    prn_flags=prn_flags, max_doses=max_d,
                    max_daily_dose=order.max_daily_dose,
                    min_interval_minutes=int(order.min_interval_minutes or 0),
                    window_seconds=int(order.window_seconds or 0),
                )
                plans.append(plan)
            return _order_plan_payload(order, plans, rule, replayed=False)

    return kernel.run_idempotent(key, request_hash, run)


def cancel_open_plans_for_order(order_id, reason="ORDER_STOPPED", idempotency_key="") -> dict:
    order_key = uuid_value(order_id)
    key = str(idempotency_key or f"dataflow:cancel-plans:{order_key}").strip()[:128]
    request_hash = digest(
        ["cancel_open_plans", str(order_key), str(reason or "")], purpose="om-dataflow-plan-cancel",
    )

    def run():
        with transaction.atomic():
            rows = list(
                OrderExecutionPlan.objects.select_for_update().filter(
                    order_id=order_key, status__in=("PLANNED", "READY", "PAUSED"),
                ).order_by("seq")
            )
            now = db_now()
            cancelled = []
            for plan in rows:
                PlanPauseHistory.objects.create(
                    plan=plan, action="CANCEL", reason=str(reason or "ORDER_STOPPED"),
                    actor_id=SYSTEM_ACTOR_ID, occurred_at=now,
                )
                plan.status = "CANCELLED"
                plan.version = int(plan.version or 0) + 1
                plan.updated_at = now
                plan.save(update_fields=["status", "version", "updated_at"])
                cancelled.append(str(plan.pk))
            return {
                "order_id": str(order_key), "cancelled_plan_ids": cancelled,
                "count": len(cancelled),
            }

    return kernel.run_idempotent(key, request_hash, run)


def order_workflow_counts(encounter_id=None, patient_id=None) -> dict:
    qs = ClinicalOrder.objects.all()
    if encounter_id not in (None, ""):
        qs = qs.filter(encounter_id=uuid_value(encounter_id))
    elif patient_id not in (None, ""):
        qs = qs.filter(patient_id=uuid_value(patient_id))
    stats = qs.aggregate(
        total=Count("pk"),
        pending_review=Count(
            "pk", filter=Q(status__in=("VERIFIED", "ACTIVE"), review_status="PENDING"),
        ),
        active=Count("pk", filter=Q(status="ACTIVE")),
        active_approved=Count("pk", filter=Q(status="ACTIVE", review_status="APPROVED")),
    )
    pending_schedules = 0
    if stats["total"]:
        pending_schedules = OrderExecutionPlan.objects.filter(
            order_id__in=qs.values("pk"),
            status__in=("PLANNED", "READY", "RUNNING", "PAUSED"),
        ).count()
    pending_dispenses = 0
    if stats["active_approved"]:
        for order in qs.filter(status="ACTIVE", review_status="APPROVED"):
            if not _is_med_type(order.order_type):
                continue
            if net_dispensed_qty(order) < order.authorized_qty:
                pending_dispenses += 1
    return {
        "pending_review_orders": stats["pending_review"],
        "active_orders": stats["active"],
        "pending_dispenses": pending_dispenses,
        "pending_schedules": pending_schedules,
    }


def patient_skin_tests(patient_id, limit=20) -> list[dict]:
    try:
        key = uuid_value(patient_id)
    except Exception:
        return []
    now = db_now()
    rows = list(
        SkinTestRecord.objects.filter(
            patient_id=key, status__in=("ORDERED", "COMPLETED"),
        ).order_by("-created_at", "-id")[:100]
    )
    seen: set[str] = set()
    items: list[dict] = []
    for row in rows:
        if row.status == "COMPLETED" and row.valid_until is not None and row.valid_until <= now:
            continue
        if row.drug_code in seen:
            continue
        seen.add(row.drug_code)
        valid_until = utc_iso(row.valid_until)
        items.append({
            "skin_test_id": str(row.pk), "drug_code": row.drug_code,
            "result": row.result, "status": row.status,
            "valid_until": valid_until, "expires_at": valid_until,
        })
        if len(items) >= max(1, int(limit or 20)):
            break
    return items
