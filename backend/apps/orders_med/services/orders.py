"""CPOE 用药安全评估与医嘱生命周期服务。"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

from django.db import transaction

from apps.kernel import facade as kernel
from ..models import (
    ClinicalOrder, DrugCatalog, OrderDiscontinue, OrderExecutionPlan, OrderSafetySnapshot,
    PatientAllergy, PlanPauseHistory,
)
from .common import (
    PHARMACISTS, PHYSICIANS, assert_encounter_active, aware_time, cas_update, command, db_now,
    decimal_value, digest, encounter_dto, error, expect_version, int_value, jsonable, lock_row,
    require_care_relation, require_read_access, require_roles, row_or_404, same_id,
    staff_snapshot, text_value, utc_iso, uuid_value,
)
from .units import default_authorized_qty

FREQ_DAILY_TIMES = {
    "QD": 1, "FIXED_TIMES": 1, "BID": 2, "TID": 3, "QID": 4, "Q8H": 3, "Q6H": 4,
    "Q12H": 2, "Q4H": 6, "Q1H": 24, "Q2H": 12, "STAT": 1,
}


def order_dto(order: ClinicalOrder) -> dict:
    return {
        "order_id": str(order.pk),
        "encounter_id": str(order.encounter_id),
        "patient_id": str(order.patient_id),
        "order_no": order.order_no,
        "order_type": order.order_type,
        "drug_code": order.drug_code,
        "dose": str(order.dose),
        "dose_unit": order.dose_unit,
        "route": order.route,
        "freq_code": order.freq_code,
        "start_at": utc_iso(order.start_at),
        "end_at": utc_iso(order.end_at),
        "status": order.status,
        "version": int(order.version),
        "safety_snapshot": order.safety_snapshot or {},
        "review_status": order.review_status,
        "reviewed_by": str(order.reviewed_by) if order.reviewed_by else None,
        "reviewed_at": utc_iso(order.reviewed_at),
        "review_opinion": order.review_opinion,
        "min_interval_minutes": int(order.min_interval_minutes),
        "window_seconds": int(order.window_seconds),
        "max_doses": order.max_doses,
        "total_doses": order.total_doses,
        "max_daily_dose": str(order.max_daily_dose),
        "prn_max_per_day": int(order.prn_max_per_day),
        "indication_codes": order.indication_codes or [],
        "authorized_qty": str(order.authorized_qty),
        "created_by": str(order.created_by),
        "verified_by": str(order.verified_by) if order.verified_by else None,
        "verified_at": utc_iso(order.verified_at),
        "activated_at": utc_iso(order.activated_at),
        "discontinued_at": utc_iso(order.discontinued_at),
    }


def _require_catalog(drug_code: str) -> DrugCatalog:
    catalog = DrugCatalog.objects.filter(drug_code=drug_code).first()
    if catalog is None or catalog.status != "ACTIVE":
        error("DRUG_CODE_UNKNOWN_422", "药品编码未登记或已停用", 422)
    return catalog


def _freq_times(freq_code: str, catalog: DrugCatalog) -> int:
    if freq_code in FREQ_DAILY_TIMES:
        return FREQ_DAILY_TIMES[freq_code]
    if freq_code.startswith("Q") and freq_code.endswith("H") and freq_code[1:-1].isdigit():
        hours = max(1, int(freq_code[1:-1]))
        return max(1, 24 // hours)
    if freq_code in ("PRN", "LONG_PRN"):
        return max(1, int(catalog.prn_max_per_day or 1))
    return 1


def evaluate_safety_values(*, encounter_id, patient_id, drug_code, dose, dose_unit, route,
                           freq_code, existing_order_id=None) -> dict:
    catalog = _require_catalog(drug_code)
    findings: list[dict] = []
    allergy_codes = set(
        PatientAllergy.objects.filter(patient_id=patient_id, status="ACTIVE")
        .values_list("allergen_code", flat=True)
    )
    allergy_targets = {drug_code, catalog.allergy_group, *(catalog.cross_reaction_groups or [])}
    allergy_targets.discard("")
    matched_allergy = sorted(allergy_codes & allergy_targets)
    if matched_allergy:
        findings.append({
            "rule_code": "DRUG_ALLERGY_HARD_STOP_409", "severity": "HARD_STOP",
            "message_key": "cpoe.allergy.hard_stop", "action": "STOP_ORDER",
            "matched_code": matched_allergy[0],
        })
    if catalog.unit and dose_unit and catalog.unit != dose_unit:
        findings.append({
            "rule_code": "DOSE_UNIT_MISMATCH_422", "severity": "HARD_STOP",
            "message_key": "cpoe.dose.unit_mismatch", "action": "CORRECT_UNIT",
            "expected_unit": catalog.unit,
        })
    if catalog.dose_max > 0 and dose > catalog.dose_max:
        findings.append({
            "rule_code": "DOSE_RANGE_EXCEEDED_422", "severity": "HARD_STOP",
            "message_key": "cpoe.dose.single_exceeded", "action": "REDUCE_DOSE",
            "limit": str(catalog.dose_max),
        })
    if catalog.dose_min > 0 and dose < catalog.dose_min:
        findings.append({
            "rule_code": "DOSE_RANGE_EXCEEDED_422", "severity": "HARD_STOP",
            "message_key": "cpoe.dose.below_min", "action": "ADJUST_DOSE",
            "limit": str(catalog.dose_min),
        })
    times = _freq_times(freq_code, catalog)
    if catalog.daily_max_dose > 0 and dose * Decimal(times) > catalog.daily_max_dose:
        findings.append({
            "rule_code": "DOSE_RANGE_EXCEEDED_422", "severity": "HARD_STOP",
            "message_key": "cpoe.dose.daily_exceeded", "action": "REDUCE_DOSE",
            "limit": str(catalog.daily_max_dose),
        })
    others = (
        ClinicalOrder.objects.filter(
            encounter_id=encounter_id, status__in=("DRAFT", "VERIFIED", "ACTIVE"),
        )
        .exclude(pk=existing_order_id) if existing_order_id else
        ClinicalOrder.objects.filter(
            encounter_id=encounter_id, status__in=("DRAFT", "VERIFIED", "ACTIVE"),
        )
    )
    other_rows = list(others.values("id", "drug_code"))
    if any(row["drug_code"] == drug_code for row in other_rows):
        findings.append({
            "rule_code": "DUPLICATE_DRUG_ORDER_409", "severity": "HARD_STOP",
            "message_key": "cpoe.duplicate.order", "action": "STOP_DUPLICATE",
        })
    interaction_codes = set(catalog.interaction_drug_codes or [])
    other_codes = {row["drug_code"] for row in other_rows}
    direct = sorted(interaction_codes & other_codes)
    reverse = []
    if other_codes:
        for other_catalog in DrugCatalog.objects.filter(drug_code__in=other_codes):
            if drug_code in set(other_catalog.interaction_drug_codes or []):
                reverse.append(other_catalog.drug_code)
    if direct or reverse:
        findings.append({
            "rule_code": "INTERACTION_HARD_STOP_409", "severity": "HARD_STOP",
            "message_key": "cpoe.interaction.hard_stop", "action": "STOP_COMBINATION",
            "interacting_drug_code": (direct or sorted(reverse))[0],
        })
    level = "HARD_STOP" if any(item["severity"] == "HARD_STOP" for item in findings) else "PASS"
    snapshot = {
        "rule_package_version": f"CPOE_RULES:v{int(catalog.version)}",
        "result_level": level,
        "findings": findings,
        "input_hash": digest({
            "patient_id": str(patient_id), "encounter_id": str(encounter_id),
            "drug_code": drug_code, "dose": str(dose), "route": route, "freq_code": freq_code,
            "catalog_version": int(catalog.version),
        }),
        "evaluated_at": utc_iso(db_now()),
    }
    hard = next((item for item in findings if item["severity"] == "HARD_STOP"), None)
    if hard is not None:
        error(hard["rule_code"], "CPOE 用药安全硬拦截", hard["rule_code"].rsplit("_", 1)[-1] == "422" and 422 or 409,
              {"rule_code": hard["rule_code"], "severity": "HARD_STOP",
               "action": hard.get("action", "STOP")})
    return snapshot


@command
def draft_order(ctx, encounter_id, drug_code, dose, dose_unit="mg", route="PO", freq_code="QD",
                order_type="DRUG", start_at=None, end_at=None, min_interval_minutes=0,
                window_seconds=0, max_doses=None, total_doses=None, max_daily_dose=0,
                prn_max_per_day=0, indication_codes=None, authorized_qty=None,
                order_no=None, order_type_invalid=None):
    require_roles(ctx, PHYSICIANS, code="PRESCRIBER_FORBIDDEN_403")
    encounter = assert_encounter_active(encounter_dto(encounter_id))
    require_care_relation(ctx, encounter, roles=PHYSICIANS, code="PRESCRIBER_FORBIDDEN_403")
    code = text_value(drug_code, field="药品编码", max_length=64)
    amount = decimal_value(dose, field="剂量", positive=True)
    unit = text_value(dose_unit, field="剂量单位", max_length=16)
    route_text = text_value(route, field="途径", max_length=16).upper()
    from .common import CONTROLLED_ROUTES
    if route_text not in CONTROLLED_ROUTES:
        error("ROUTE_INVALID_422", "给药途径不在受控枚举", 422)
    freq = text_value(freq_code, field="频次", max_length=24).upper()
    if freq not in {
        "QD", "BID", "TID", "QID", "Q8H", "Q6H", "Q12H", "Q4H", "Q24H", "Q1H", "Q2H",
        "PRN", "LONG_PRN", "TEMP", "LONG", "FIXED_TIMES", "STAT",
    }:
        error("SCHEDULE_RULE_INVALID_422", "频次规则无效", 422)
    start_value = aware_time(start_at, "开始时间") if start_at is not None else None
    end_value = aware_time(end_at, "结束时间") if end_at is not None else None
    if start_value and end_value and end_value <= start_value:
        error("ORDER_TIME_INVALID_422", "结束时间必须晚于开始时间", 422)
    patient_id = uuid_value(encounter["patient_id"])
    snapshot = evaluate_safety_values(
        encounter_id=uuid_value(encounter["encounter_id"]), patient_id=patient_id,
        drug_code=code, dose=amount, dose_unit=unit, route=route_text, freq_code=freq,
    )
    pack_dose = getattr(_require_catalog(code), "pack_dose", Decimal("1"))
    authorized = decimal_value(authorized_qty, field="授权总量", positive=True) if authorized_qty is not None else (
        default_authorized_qty(amount, total_doses or max_doses or 1, pack_dose)
    )
    max_daily = decimal_value(max_daily_dose, field="最大日剂量") if max_daily_dose else Decimal("0")
    indicators = list(indication_codes or [])
    now = db_now()
    doc = ClinicalOrder.objects.create(
        encounter_id=encounter["encounter_id"], patient_id=patient_id,
        order_no=order_no or f"ORD-{uuid4().hex[:12].upper()}",
        order_type=order_type or "DRUG", drug_code=code, dose=amount, dose_unit=unit,
        route=route_text, freq_code=freq, start_at=start_value, end_at=end_value,
        status="DRAFT", safety_snapshot=jsonable(snapshot),
        min_interval_minutes=int_value(min_interval_minutes or 0, field="最小间隔", minimum=0),
        window_seconds=int_value(window_seconds or 0, field="给药窗", minimum=0),
        max_doses=int(max_doses) if max_doses is not None else None,
        total_doses=int(total_doses) if total_doses is not None else None,
        max_daily_dose=max_daily,
        prn_max_per_day=int_value(prn_max_per_day or 0, field="PRN 日上限", minimum=0),
        indication_codes=indicators, authorized_qty=authorized, created_by=ctx.actor_id,
    )
    OrderSafetySnapshot.objects.create(
        order=doc, order_version=int(doc.version), rule_package_version=snapshot["rule_package_version"],
        input_hash=snapshot["input_hash"], result_level=snapshot["result_level"],
        findings_json=snapshot["findings"], evaluated_at=now,
    )
    ctx.emit("clinical_order", doc.pk, "OrderDrafted", order_id=doc.pk, encounter_id=doc.encounter_id,
             drug_code=doc.drug_code, dose=str(doc.dose), version=int(doc.version))
    ctx.commit("DRAFT_ORDER", resource_type="clinical_order", resource_id=doc.pk,
               detail={"order_no": doc.order_no, "drug_code": doc.drug_code})
    return order_dto(doc)


@command
def verify_order(ctx, order_id, expected_version=None, opinion="", warning_reason="",
                 override_approval_no=None):
    require_roles(ctx, PHYSICIANS | PHARMACISTS, code="ORDER_VERIFY_FORBIDDEN_403")
    order = lock_row(ClinicalOrder, order_id)
    encounter = assert_encounter_active(encounter_dto(order.encounter_id))
    if ctx.role in PHYSICIANS:
        require_care_relation(ctx, encounter, roles=PHYSICIANS, code="ORDER_VERIFY_FORBIDDEN_403")
    if order.status != "DRAFT":
        error("ORDER_STALE_409", "医嘱不是可核验草稿状态", 409)
    expect_version(order, expected_version, code="ORDER_STALE_409")
    snapshot = evaluate_safety_values(
        encounter_id=order.encounter_id, patient_id=order.patient_id, drug_code=order.drug_code,
        dose=order.dose, dose_unit=order.dose_unit, route=order.route, freq_code=order.freq_code,
        existing_order_id=order.pk,
    )
    now = db_now()
    OrderSafetySnapshot.objects.create(
        order=order, order_version=int(order.version) + 1,
        rule_package_version=snapshot["rule_package_version"], input_hash=snapshot["input_hash"],
        result_level=snapshot["result_level"], findings_json=snapshot["findings"], evaluated_at=now,
    )
    cas_update(order, expected_version=expected_version, guards={"status": "DRAFT"},
               code="ORDER_STALE_409", status="VERIFIED", verified_by=ctx.actor_id,
               verified_at=now, safety_snapshot=jsonable(snapshot))
    ctx.emit("clinical_order", order.pk, "OrderVerified", order_id=order.pk,
             encounter_id=order.encounter_id, drug_code=order.drug_code,
             version=int(order.version), opinion=opinion or "")
    ctx.commit("VERIFY_ORDER", resource_type="clinical_order", resource_id=order.pk,
               detail={"result_level": snapshot["result_level"], "version": int(order.version)})
    return order_dto(order)


@command
def activate_order(ctx, order_id, expected_version=None):
    require_roles(ctx, PHYSICIANS | PHARMACISTS, code="ORDER_ACTIVATE_FORBIDDEN_403")
    order = lock_row(ClinicalOrder, order_id)
    encounter = assert_encounter_active(encounter_dto(order.encounter_id))
    if ctx.role in PHYSICIANS:
        require_care_relation(ctx, encounter, roles=PHYSICIANS, code="ORDER_ACTIVATE_FORBIDDEN_403")
    if order.status != "VERIFIED":
        error("ORDER_NOT_VERIFIED_409", "仅已核验医嘱可生效", 409)
    expect_version(order, expected_version, code="ORDER_STALE_409")
    now = db_now()
    updates = {"status": "ACTIVE", "activated_at": now}
    if order.start_at is None:
        updates["start_at"] = now
    cas_update(order, expected_version=expected_version, guards={"status": "VERIFIED"},
               code="ORDER_STALE_409", **updates)
    ctx.emit("clinical_order", order.pk, "OrderActivated", order_id=order.pk,
             encounter_id=order.encounter_id, drug_code=order.drug_code, version=int(order.version))
    ctx.commit("ACTIVATE_ORDER", resource_type="clinical_order", resource_id=order.pk,
               detail={"version": int(order.version)})
    return order_dto(order)


@command
def discontinue_order(ctx, order_id, reason_code="", reason_text="", expected_version=None):
    require_roles(ctx, PHYSICIANS | PHARMACISTS, code="ORDER_DISCONTINUE_FORBIDDEN_403")
    order = lock_row(ClinicalOrder, order_id)
    encounter = encounter_dto(order.encounter_id)
    if ctx.role in PHYSICIANS:
        require_care_relation(ctx, encounter, roles=PHYSICIANS, code="ORDER_DISCONTINUE_FORBIDDEN_403")
    if order.status not in ("VERIFIED", "ACTIVE"):
        error("ORDER_ALREADY_TERMINAL_409", "医嘱已处于终态或不可停嘱", 409)
    expect_version(order, expected_version, code="ORDER_STALE_409")
    now = db_now()
    reason = text_value(reason_code or "CLINICAL_CHANGE", field="停嘱原因", max_length=64)
    OrderDiscontinue.objects.create(
        order=order, reason_code=reason, reason_text=str(reason_text or ""),
        operator_id=ctx.actor_id, discontinued_at=now, version=int(order.version) + 1,
    )
    plan_rows = list(OrderExecutionPlan.objects.filter(order=order).values_list("id", flat=True))
    if plan_rows:
        locked_plans = kernel.lock_rows(OrderExecutionPlan, plan_rows)
        for plan in locked_plans:
            if plan.status in ("PLANNED", "READY", "PAUSED"):
                PlanPauseHistory.objects.create(
                    plan=plan, action="CANCEL", reason=f"ORDER_DISCONTINUED:{reason}",
                    actor_id=ctx.actor_id, occurred_at=now,
                )
                cas_update(plan, code="PLAN_STALE_409", status="CANCELLED")
    cas_update(order, expected_version=expected_version,
               guards={"status__in": ("VERIFIED", "ACTIVE")}, code="ORDER_STALE_409",
               status="DISCONTINUED", discontinued_at=now)
    ctx.emit("clinical_order", order.pk, "OrderDiscontinued", order_id=order.pk,
             encounter_id=order.encounter_id, reason_code=reason, version=int(order.version))
    ctx.commit("DISCONTINUE_ORDER", resource_type="clinical_order", resource_id=order.pk,
               detail={"reason_code": reason, "version": int(order.version)})
    return order_dto(order)


@command
def cancel_draft(ctx, order_id, reason_text="", expected_version=None):
    order = lock_row(ClinicalOrder, order_id)
    require_roles(ctx, PHYSICIANS | PHARMACISTS, code="ORDER_CANCEL_FORBIDDEN_403")
    encounter = encounter_dto(order.encounter_id)
    if ctx.role in PHYSICIANS:
        require_care_relation(ctx, encounter, roles=PHYSICIANS, code="ORDER_CANCEL_FORBIDDEN_403")
    if order.status != "DRAFT":
        error("ORDER_NOT_DRAFT_409", "仅草稿医嘱可作废", 409)
    expect_version(order, expected_version, code="ORDER_STALE_409")
    cas_update(order, expected_version=expected_version, guards={"status": "DRAFT"},
               code="ORDER_STALE_409", status="CANCELLED")
    ctx.emit("clinical_order", order.pk, "OrderCancelled", order_id=order.pk,
             encounter_id=order.encounter_id, version=int(order.version))
    ctx.commit("CANCEL_DRAFT_ORDER", resource_type="clinical_order", resource_id=order.pk,
               detail={"reason": str(reason_text or "")})
    return order_dto(order)


@command
def bind_long_order_plan(ctx, order_id, plan_id):
    require_roles(ctx, PHYSICIANS, code="LONG_BIND_FORBIDDEN_403")
    order = lock_row(ClinicalOrder, order_id)
    encounter = encounter_dto(order.encounter_id)
    require_care_relation(ctx, encounter, roles=PHYSICIANS, code="LONG_BIND_FORBIDDEN_403")
    plan = lock_row(OrderExecutionPlan, plan_id)
    if plan.order_id != order.pk:
        error("LONG_PLAN_NOT_BOUND_409", "计划不属于该医嘱", 409)
    if order.freq_code != "LONG" or plan.rule_type in ("PRN", "LONG_PRN", "TEMP"):
        error("LONG_BIND_NOT_APPLICABLE_422", "仅长期非 PRN 医嘱可绑定单一计划", 422)
    if order.status != "ACTIVE":
        error("ORDER_NOT_ACTIVE_409", "医嘱未生效", 409)
    from ..models import LongOrderPlanBinding
    if LongOrderPlanBinding.objects.filter(order=order).exists():
        error("LONG_PLAN_ALREADY_BOUND_409", "该医嘱已绑定计划", 409)
    now = db_now()
    binding = LongOrderPlanBinding.objects.create(
        order=order, plan=plan, verified_by=ctx.actor_id, verified_at=now, version=1,
    )
    ctx.emit("clinical_order", order.pk, "LongOrderPlanBound", binding_id=binding.pk,
             order_id=order.pk, plan_id=plan.pk)
    ctx.commit("BIND_LONG_ORDER_PLAN", resource_type="long_order_plan_binding", resource_id=binding.pk,
               detail={"order_id": str(order.pk), "plan_id": str(plan.pk)})
    return {
        "binding_id": str(binding.pk), "order_id": str(order.pk), "plan_id": str(plan.pk),
        "verified_by": str(ctx.actor_id), "verified_at": utc_iso(now), "version": 1,
    }


def evaluate_safety(order_id=None, actor=None, **kwargs):
    staff = staff_snapshot(actor)
    if order_id is not None:
        order = row_or_404(ClinicalOrder, order_id)
        if staff["role"] not in PHYSICIANS | PHARMACISTS:
            error("FORBIDDEN_403", "无权评估", 403)
        return evaluate_safety_values(
            encounter_id=order.encounter_id, patient_id=order.patient_id, drug_code=order.drug_code,
            dose=order.dose, dose_unit=order.dose_unit, route=order.route,
            freq_code=order.freq_code, existing_order_id=order.pk,
        )
    if staff["role"] not in PHYSICIANS | PHARMACISTS:
        error("FORBIDDEN_403", "无权评估", 403)
    encounter = encounter_dto(kwargs["encounter_id"])
    return evaluate_safety_values(
        encounter_id=uuid_value(encounter["encounter_id"]),
        patient_id=uuid_value(encounter["patient_id"]),
        drug_code=str(kwargs["drug_code"]),
        dose=decimal_value(kwargs["dose"], field="剂量", positive=True),
        dose_unit=str(kwargs.get("dose_unit", "mg")), route=str(kwargs.get("route", "PO")),
        freq_code=str(kwargs.get("freq_code", "QD")),
    )


def get_order(order_id, actor=None):
    staff = staff_snapshot(actor)
    order = row_or_404(ClinicalOrder, order_id, code="ORDER_NOT_FOUND_404", message="医嘱不存在")
    encounter = encounter_dto(order.encounter_id)
    if staff["role"] not in PHYSICIANS | PHARMACISTS | {"nurse", "sys_admin", "ops_director", "sec_auditor"}:
        error("FORBIDDEN_403", "无权查看医嘱", 403)
    if staff["role"] not in {"sys_admin", "ops_director", "sec_auditor", "pharmacist"}:
        if not (same_id(encounter.get("attending_id"), staff["id"])
                or staff.get("department_code") == encounter.get("department_code")):
            error("FORBIDDEN_403", "缺少诊疗关系", 403)
    return order_dto(order)


def list_orders(encounter_id=None, actor=None, *, status=None, review_status=None):
    if encounter_id in (None, ""):
        from .order_workqueue import list_order_workqueue
        return list_order_workqueue(actor=actor, status=status, review_status=review_status)
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    encounter = encounter_dto(encounter_id)
    if staff["role"] not in {"sys_admin", "ops_director", "sec_auditor", "pharmacist"}:
        if staff["role"] not in PHYSICIANS | {"nurse"}:
            error("FORBIDDEN_403", "无权查看医嘱", 403)
        if not (same_id(encounter.get("attending_id"), staff["id"])
                or staff.get("department_code") == encounter.get("department_code")):
            error("FORBIDDEN_403", "缺少诊疗关系", 403)
    rows = ClinicalOrder.objects.filter(encounter_id=encounter["encounter_id"]).order_by("-created_at")
    return {"encounter_id": str(encounter["encounter_id"]), "count": rows.count(),
            "orders": [order_dto(item) for item in rows]}
