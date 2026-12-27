"""检验趋势只读服务：按就诊鉴权后回放时间窗内的已发布有效检验项。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone

from django.utils import timezone

from ..models import LabReport
from .access_guard import enforce_decision, evaluate_clinical_object_access
from .access_query import FORBIDDEN_METRIC_TOKENS
from .common import error, utc_iso

MASKED = "[MASKED]"
CONTAINER_KEYS = ("items", "observations", "results", "tests", "lab_items")
FALLBACK_KEYS = ("critical_items", "critical_values", "criticals")
META_KEYS = {"patient_id", "encounter_id", "order_id", "report_id",
             "specimen_id", "version", "status", "summary", "note", "text"}
CODE_KEYS = ("item_code", "code", "test_code", "analyte", "metric_code")


def _iso(value):
    if value is None or value == "":
        return None
    return utc_iso(value) if hasattr(value, "isoformat") else str(value)


def _first(entry: dict, *keys, default=None):
    for key in keys:
        if entry.get(key) is not None:
            return entry.get(key)
    return default


def _reference(entry: dict, side: str):
    direct = _first(entry, f"ref_{side}", f"reference_{side}", f"{side}_limit", side)
    if direct is not None:
        return direct
    for key in ("reference_range", "ref_range", "reference"):
        raw = entry.get(key)
        if isinstance(raw, dict) and raw.get(side) is not None:
            return raw.get(side)
    return None


def _entry_dicts(raw) -> list[dict]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        if any(key in raw for key in CODE_KEYS):
            return [raw]
        return [({"code": code, **value} if isinstance(value, dict)
                 else {"code": code, "value": value})
                for code, value in raw.items()]
    return []


def _entries(content: dict) -> list[dict]:
    for key in CONTAINER_KEYS + FALLBACK_KEYS:
        found = _entry_dicts(content.get(key))
        if found:
            return found
    if any(content.get(key) for key in CODE_KEYS):
        return [content]
    entries = []
    for code, value in content.items():
        if code in META_KEYS or code in CONTAINER_KEYS or code in FALLBACK_KEYS:
            continue
        if str(code).startswith("_"):
            continue
        if isinstance(value, dict):
            if any(k in value for k in ("value", "result", "numeric_value")):
                entries.append({"code": code, **value})
        elif isinstance(value, (int, float, str)) and not isinstance(value, bool):
            entries.append({"code": code, "value": value})
    return entries


def _collected_value(entry: dict, report: LabReport):
    specimen = getattr(report, "specimen", None) if report.specimen_id else None
    collected = _first(entry, "collected_at", "observed_at", "collected_at_utc")
    if collected is None and specimen is not None:
        collected = specimen.collected_at
    if collected is None:
        collected = report.published_at or report.updated_at or report.created_at
    return collected


def _parse_entry(entry: dict, report: LabReport) -> dict | None:
    code = str(_first(entry, *CODE_KEYS, default="")).strip()
    if not code:
        return None
    name = str(_first(entry, "name", "item_name", "test_name", "label",
                      "display_name", default=code))
    if any(token in text.lower() for token in FORBIDDEN_METRIC_TOKENS for text in (code, name)):
        return None
    value = _first(entry, "value", "result", "numeric_value", "val", "v")
    collected = _collected_value(entry, report)
    flag = _first(entry, "abnormal_flag", "flag", "severity", "level",
                  "status", default="")
    return {
        "code": code, "name": name, "value": value,
        "unit": str(_first(entry, "unit", default="") or ""),
        "ref_low": _reference(entry, "low"), "ref_high": _reference(entry, "high"),
        "abnormal_flag": str(flag or ""), "collected_at": _iso(collected),
        "report_id": str(report.pk), "_sort_time": collected,
    }


def _sort_epoch(value) -> float:
    if value is None:
        return 0.0
    if hasattr(value, "timestamp"):
        try:
            moment = value
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=dt_timezone.utc)
            return moment.timestamp()
        except (AttributeError, TypeError, ValueError, OverflowError):
            return 0.0
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt_timezone.utc)
    return moment.timestamp()


def _mask_point(point: dict) -> None:
    point["value"] = MASKED
    point["abnormal_flag"] = "MASKED"
    point["ref_low"] = None
    point["ref_high"] = None
    point["report_id"] = "MASKED"
    point["collected_at"] = None


def _normalize_codes(codes) -> list[str] | None:
    if codes is None:
        return None
    raw = codes.split(",") if isinstance(codes, str) else codes
    if not isinstance(raw, (list, tuple, set)):
        error("INVALID_REQUEST_422", "codes 必须为逗号分隔字符串或列表", 422)
    result: list[str] = []
    for item in raw:
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
    return result or None


def get_encounter_lab_trends(
    actor, encounter_id: str, *, codes=None, window_hours=168,
    purpose="CLINICAL", tenant_id="default",
) -> dict:
    lab_decision = evaluate_clinical_object_access(
        actor, "lab_report", "READ", encounter_id=encounter_id,
        purpose=purpose, tenant_id=tenant_id,
    )
    trend_decision = evaluate_clinical_object_access(
        actor, "trend", "TREND", encounter_id=encounter_id,
        purpose=purpose, tenant_id=tenant_id,
    )
    enforce_decision(lab_decision)
    enforce_decision(trend_decision)
    masked = bool(lab_decision.masked or trend_decision.masked)
    field_mask = {
        **(lab_decision.field_mask or {}), **(trend_decision.field_mask or {}),
    }
    try:
        if isinstance(window_hours, bool):
            raise ValueError
        hours = float(window_hours)
        if hours <= 0:
            raise ValueError
    except (TypeError, ValueError):
        error("INVALID_REQUEST_422", "window_hours 必须为正数", 422)
    hours_out = int(hours) if hours.is_integer() else hours
    requested = _normalize_codes(codes)
    for code in requested or ():
        if any(token in code.lower() for token in FORBIDDEN_METRIC_TOKENS):
            error("ACCESS_DENIED", "指标项越权", 403, {"metric_code": code})
    since = timezone.now() - timedelta(hours=hours)
    qs = LabReport.objects.filter(
        encounter_id=lab_decision.encounter_id, patient_id=lab_decision.patient_id,
        status="RELEASED", current=True, late_after_stop=False,
        published_at__isnull=False, published_at__gte=since,
    ).select_related("specimen").order_by("published_at", "version", "pk")
    rows = list(qs)
    grouped: dict[str, list[tuple[tuple, dict]]] = {}
    for report in rows:
        content = report.result_json if isinstance(report.result_json, dict) else {}
        for index, entry in enumerate(_entries(content)):
            point = _parse_entry(entry, report)
            if point is None:
                continue
            sort_time = point.pop("_sort_time", None)
            if masked:
                _mask_point(point)
            sort_key = (
                _sort_epoch(sort_time), int(report.version or 0),
                str(report.pk), index,
            )
            grouped.setdefault(point["code"], []).append((sort_key, point))
    ordered = {
        code: [point for _, point in sorted(items, key=lambda item: item[0])]
        for code, items in grouped.items()
    }
    lookup = {code.lower(): code for code in ordered}
    if requested is not None:
        selected: dict[str, list[dict]] = {}
        missing: list[str] = []
        for code in requested:
            actual = lookup.get(code.lower())
            if actual is None:
                missing.append(code)
            else:
                selected[actual] = ordered[actual]
    else:
        selected = {code: ordered[code] for code in sorted(ordered)}
        missing = []
    latest = {code: points[-1] for code, points in selected.items() if points}
    return {
        "encounter_id": str(lab_decision.encounter_id),
        "patient_id": str(lab_decision.patient_id),
        "window_hours": hours_out, "masked": masked,
        "field_mask": field_mask,
        "series": selected, "latest_by_code": latest,
        "missing_codes": missing, "report_count": len(rows),
    }
