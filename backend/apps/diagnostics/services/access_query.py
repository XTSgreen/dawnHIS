"""统一临床对象查询入口：列表、详情、趋势、派发、标本与脱敏。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone

from typing import Any

from apps.orders_med import facade as orders

from ..models import CriticalValueDelivery, ImagingReport, LabReport, Specimen
from .access_guard import (
    AccessDecision, enforce_decision, evaluate_clinical_object_access,
    evaluate_physician_critical_care_scope, normalize_type,
)
from .access_workqueue import build_work_queue
from .common import PHYSICIANS, db_now, error, jsonable, parse_time, utc_iso
from .critical import delivery_dto
from .reports_common import imaging_report_dto, lab_report_dto
from .specimen_common import specimen_dto

MASKED = "[MASKED]"
FORBIDDEN_METRIC_TOKENS = (
    "name", "secret", "diagnosis", "id_card", "ssn", "phone", "address", "password",
    "token", "身份证", "姓名", "诊断",
)
TREND_MAX_DAYS = 90


def _apply_mask(data: dict, decision: AccessDecision) -> dict:
    result = dict(data)
    if decision.masked:
        for key, rule in (decision.field_mask or {}).items():
            if key in result:
                result[key] = MASKED
            elif key in ("result_json", "report_json", "value_snapshot") and key not in result:
                result[key] = MASKED
        result["masked"] = True
        result["code"] = "ACCESS_FIELD_MASKED"
    return result


def serialize_object(local_type: str, obj, decision: AccessDecision) -> dict:
    if local_type == "lab_report":
        data = lab_report_dto(obj)
    elif local_type == "imaging_report":
        data = imaging_report_dto(obj)
    elif local_type == "specimen":
        data = specimen_dto(obj)
        data["dispatch_eligible"] = obj.status in ("COLLECTED", "IN_TRANSIT", "RECEIVED", "CONSUMED")
    elif local_type == "critical_value":
        role = str((decision.staff or {}).get("role") or "")
        data = delivery_dto(
            obj, can_ack=bool(role in PHYSICIANS and obj.status in ("DELIVERED", "ESCALATED")),
        )
    else:
        data = {"id": str(obj.pk)}
    data["resource_type"] = local_type
    data["masked"] = bool(decision.masked)
    return _apply_mask(data, decision)


def _scope_filters(decision: AccessDecision) -> dict:
    filters = {}
    if decision.patient_id:
        filters["patient_id"] = decision.patient_id
    if decision.encounter_id:
        filters["encounter_id"] = decision.encounter_id
    return filters


def _paginate(qs, limit, offset):
    total = qs.count()
    li = max(0, int(limit if limit is not None else 50))
    off = max(0, int(offset if offset is not None else 0))
    return total, list(qs[off:off + li])


def list_objects(
    actor,
    resource_type=None,
    *,
    object_type=None,
    patient_id=None,
    encounter_id=None,
    purpose="CLINICAL",
    tenant_id="default",
    status=None,
    barcode=None,
    limit=50,
    offset=0,
):
    kind = normalize_type(object_type or resource_type or "object")
    if not patient_id and not encounter_id:
        work_queue = build_work_queue(
            actor, kind, status=status, barcode=barcode, purpose=purpose,
            tenant_id=tenant_id, limit=limit, offset=offset,
        )
        if work_queue is not None:
            return work_queue
    if kind == "critical_value" and not patient_id and not encounter_id:
        scoped = evaluate_physician_critical_care_scope(
            actor, tenant_id=tenant_id, purpose=purpose,
        )
        if scoped is not None:
            decision, qs = scoped
            if status:
                qs = qs.filter(status=str(status).upper())
            else:
                qs = qs.filter(status__in=("PENDING", "DELIVERED", "ESCALATED"))  # 医师补拉也逐条裁决
            ordered = list(qs.order_by("-created_at"))
            allowed_rows: list[tuple[Any, AccessDecision]] = []
            denied_count = 0
            for row in ordered:
                list_decision = evaluate_clinical_object_access(
                    actor, "critical_value", "LIST",
                    patient_id=str(row.patient_id), encounter_id=str(row.encounter_id),
                    object_id=str(row.pk), purpose=purpose, tenant_id=tenant_id,
                )
                if not list_decision.allowed:
                    denied_count += 1
                    continue
                read_decision = evaluate_clinical_object_access(
                    actor, "critical_value", "READ",
                    patient_id=str(row.patient_id), encounter_id=str(row.encounter_id),
                    object_id=str(row.pk), purpose=purpose, tenant_id=tenant_id,
                )
                if not read_decision.allowed:
                    denied_count += 1
                    continue
                if read_decision.masked:
                    merged_mask = {**(list_decision.field_mask or {}),
                                   **(read_decision.field_mask or {})}
                    list_decision.masked = True
                    list_decision.field_mask = merged_mask
                    list_decision.decision = "MASK"
                allowed_rows.append((row, list_decision))
            total_c = len(allowed_rows)
            off = max(0, int(offset if offset is not None else 0))
            li = max(0, int(limit if limit is not None else 50))
            page = allowed_rows[off:off + li]
            items_c = [
                serialize_object("critical_value", row, row_decision)
                for row, row_decision in page
            ]
            masked_flag = any(item.get("masked") for item in items_c)
            decision_out = decision.to_dict()
            if page:
                decision_out = page[0][1].to_dict()
                decision_out["masked"] = masked_flag
                if masked_flag:
                    decision_out["decision"] = "MASK"
            elif denied_count:
                decision_out.update({"allowed": False, "decision": "DENY",
                                     "reason_code": "ACCESS_DENIED", "status_code": 403,
                                     "masked": False})
            return {
                "count": total_c, "items": items_c, "objects": items_c,
                "masked": masked_flag, "decision": decision_out,
            }
    decision = evaluate_clinical_object_access(
        actor, resource_type or kind, "LIST",
        patient_id=patient_id, encounter_id=encounter_id,
        purpose=purpose, tenant_id=tenant_id,
    )
    enforce_decision(decision)
    filters = _scope_filters(decision)
    items = []
    total = 0
    if kind in ("report", "lab_report", "object"):
        qs = LabReport.objects.filter(**filters)
        if status:
            qs = qs.filter(status=str(status).upper())
        if encounter_id:
            qs = qs.filter(encounter_id=decision.encounter_id)
        total, rows = _paginate(qs.order_by("-created_at"), limit, offset)
        items.extend(serialize_object("lab_report", row, decision) for row in rows)
    if kind in ("report", "imaging_report", "object"):
        qs = ImagingReport.objects.filter(**filters)
        if status:
            qs = qs.filter(status=str(status).upper())
        total_i, rows = _paginate(qs.order_by("-created_at"), limit, offset)
        items.extend(serialize_object("imaging_report", row, decision) for row in rows)
        total += total_i
    if kind in ("specimen", "object"):
        qs = Specimen.objects.filter(**filters)
        if status:
            qs = qs.filter(status=str(status).upper())
        if barcode:
            qs = qs.filter(barcode=str(barcode))
        total_s, rows = _paginate(qs.order_by("-created_at"), limit, offset)
        items.extend(serialize_object("specimen", row, decision) for row in rows)
        total += total_s
    if kind in ("critical_value", "object"):
        qs = CriticalValueDelivery.objects.filter(**filters)
        if status:
            qs = qs.filter(status=str(status).upper())
        total_c, rows = _paginate(qs.order_by("-created_at"), limit, offset)
        items.extend(serialize_object("critical_value", row, decision) for row in rows)
        total += total_c
    if kind not in ("report", "lab_report", "imaging_report", "specimen", "critical_value", "object"):
        error("ACCESS_DENIED", "不支持的临床对象类型", 403, {"resource_type": kind})
    response = {
        "count": total, "items": items, "objects": items,
        "masked": decision.masked, "decision": decision.to_dict(),
    }
    if decision.masked:
        response["code"] = "ACCESS_FIELD_MASKED"
    return response


def get_detail(
    actor,
    resource_type,
    object_id,
    *,
    patient_id=None,
    encounter_id=None,
    purpose="CLINICAL",
    tenant_id="default",
):
    decision = evaluate_clinical_object_access(
        actor, resource_type, "READ",
        patient_id=patient_id, encounter_id=encounter_id, object_id=object_id,
        purpose=purpose, tenant_id=tenant_id,
    )
    enforce_decision(decision)
    obj = decision.resolved_object
    data = serialize_object(decision.object_type, obj, decision)
    data["decision"] = decision.to_dict()
    return data


def _trend_points(report, metric_code: str):
    content = report.result_json if isinstance(report.result_json, dict) else {}
    entries = []
    for key in ("items", "observations", "results", "tests", "lab_items"):
        if isinstance(content.get(key), list):
            entries.extend(entry for entry in content[key] if isinstance(entry, dict))
    if isinstance(content.get("critical_items"), list):
        entries.extend(entry for entry in content["critical_items"] if isinstance(entry, dict))
    points = []
    code_norm = metric_code.strip().lower()
    observed = utc_iso(report.published_at or report.updated_at or report.created_at)
    for entry in entries:
        code = str(entry.get("item_code") or entry.get("code") or entry.get("test_code") or "").strip()
        if code.lower() != code_norm:
            continue
        points.append({
            "metric_code": code,
            "value": entry.get("value", entry.get("result", "")),
            "unit": str(entry.get("unit") or ""),
            "flag": str(entry.get("flag") or entry.get("severity") or ""),
            "observed_at": observed,
            "report_id": str(report.pk),
            "report_version": int(report.version),
        })
    if not points and metric_code in content:
        points.append({
            "metric_code": metric_code, "value": content[metric_code], "unit": "",
            "observed_at": observed, "report_id": str(report.pk),
            "report_version": int(report.version),
        })
    return points


def get_trend(
    actor,
    *,
    patient_id=None,
    encounter_id=None,
    metric_code=None,
    metric_codes=None,
    start=None,
    end=None,
    resource_type="trend",
    purpose="CLINICAL",
    tenant_id="default",
    max_days=TREND_MAX_DAYS,
):
    decision = evaluate_clinical_object_access(
        actor, "trend", "TREND",
        patient_id=patient_id, encounter_id=encounter_id,
        purpose=purpose, tenant_id=tenant_id,
    )
    enforce_decision(decision)
    codes = list(metric_codes) if metric_codes else ([metric_code] if metric_code else [])
    codes = [str(code).strip() for code in codes if str(code or "").strip()]
    if not codes:
        error("INVALID_REQUEST_422", "缺少趋势指标项", 422)
    for code in codes:
        lowered = code.lower()
        if any(token in lowered for token in FORBIDDEN_METRIC_TOKENS):
            error("ACCESS_DENIED", "指标项越权", 403, {"metric_code": code})
    current = db_now()
    end_at = parse_time(end, "结束时间") if end else current
    start_at = parse_time(start, "开始时间") if start else (end_at - timedelta(days=30))
    if start_at > end_at:
        error("INVALID_REQUEST_422", "开始时间不得晚于结束时间", 422)
    if (end_at - start_at) > timedelta(days=int(max_days)):
        error("ACCESS_TREND_RANGE_TOO_WIDE", f"趋势时间窗不得超过 {max_days} 天", 422)
    if start_at.tzinfo is None:
        start_at = start_at.replace(tzinfo=dt_timezone.utc)
    if end_at.tzinfo is None:
        end_at = end_at.replace(tzinfo=dt_timezone.utc)
    qs = LabReport.objects.filter(
        status="RELEASED", current=True, late_after_stop=False,
        patient_id=decision.patient_id,
        published_at__gte=start_at, published_at__lte=end_at,
    )
    if decision.encounter_id:
        qs = qs.filter(encounter_id=decision.encounter_id)
    reports = list(qs.order_by("published_at"))
    series = {}
    for code in codes:
        points = []
        for report in reports:
            points.extend(_trend_points(report, code))
        if decision.masked:
            points = [{**point, "value": MASKED} for point in points]
        series[code] = points
    first_code = codes[0]
    return {
        "patient_id": decision.patient_id,
        "encounter_id": decision.encounter_id,
        "metric_code": first_code,
        "metric_codes": codes,
        "start": utc_iso(start_at),
        "end": utc_iso(end_at),
        "points": series[first_code],
        "series": series,
        "masked": decision.masked,
        "decision": decision.to_dict(),
    }


def list_dispatch(
    actor,
    *,
    order_no=None,
    status=None,
    patient_id=None,
    encounter_id=None,
    purpose="CLINICAL",
    tenant_id="default",
    limit=50,
    offset=0,
):
    decision = evaluate_clinical_object_access(
        actor, "dispatch", "LIST",
        patient_id=patient_id, encounter_id=encounter_id,
        purpose=purpose, tenant_id=tenant_id,
    )
    enforce_decision(decision)
    qs = Specimen.objects.filter(**_scope_filters(decision))
    if status:
        qs = qs.filter(status=str(status).upper())
    if order_no:
        matched = orders.find_orders_by_order_no(order_no)
        if len(matched) > 1:
            error("EXT_AMBIGUOUS_ORDER", "申请号匹配多个医嘱", 409)
        if not matched:
            return {"count": 0, "items": [], "masked": decision.masked,
                    "decision": decision.to_dict()}
        qs = qs.filter(order_id=matched[0]["order_id"])
    total, rows = _paginate(qs.order_by("-created_at"), limit, offset)
    items = []
    order_cache: dict[str, str | None] = {}
    for row in rows:
        data = serialize_object("specimen", row, decision)
        oid = str(row.order_id)
        if oid not in order_cache:
            order = orders.get_order_for_diagnostics(oid)
            order_cache[oid] = order.get("order_no") if order else None
        data["order_no"] = order_cache[oid]
        items.append(data)
    return {
        "count": total, "items": items, "dispatches": items,
        "masked": decision.masked, "decision": decision.to_dict(),
    }


def list_specimens(
    actor,
    *,
    barcode=None,
    status=None,
    patient_id=None,
    encounter_id=None,
    purpose="CLINICAL",
    tenant_id="default",
    limit=50,
    offset=0,
):
    if not patient_id and not encounter_id:
        work_queue = build_work_queue(
            actor, "specimen", status=status, barcode=barcode, purpose=purpose,
            tenant_id=tenant_id, limit=limit, offset=offset,
        )
        if work_queue is not None:
            return work_queue
    if not patient_id and not encounter_id and barcode:
        pre = Specimen.objects.filter(barcode=str(barcode)).first()
        if pre is not None:
            patient_id = str(pre.patient_id)
            encounter_id = str(pre.encounter_id)
    decision = evaluate_clinical_object_access(
        actor, "specimen", "LIST",
        patient_id=patient_id, encounter_id=encounter_id,
        purpose=purpose, tenant_id=tenant_id,
    )
    enforce_decision(decision)
    qs = Specimen.objects.filter(**_scope_filters(decision))
    if barcode:
        qs = qs.filter(barcode=str(barcode))
    if status:
        qs = qs.filter(status=str(status).upper())
    total, rows = _paginate(qs.order_by("-created_at"), limit, offset)
    items = [serialize_object("specimen", row, decision) for row in rows]
    return {
        "count": total, "items": items, "specimens": items,
        "masked": decision.masked, "decision": decision.to_dict(),
    }
