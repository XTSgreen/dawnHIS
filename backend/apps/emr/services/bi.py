"""院长 BI 只读聚合、权限裁剪、k-anonymity 抑制与异步导出任务。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q

from apps.kernel import facade as kernel

from ..models import BIExportJob, DirectorBIFact
from .common import (
    STAFF_ADMIN, aware_datetime, db_now, error, sha256_hex, staff_snapshot, utc_iso,
    uuid_value,
)
from .runtime import command

BI_METRICS = {
    "AVG_LENGTH_OF_STAY": {"name": "平均住院日", "metric_version": 1},
    "DRUG_COST_RATIO": {"name": "药占比", "metric_version": 1},
    "CONSULT_TIMELINESS_RATE": {"name": "会诊及时率", "metric_version": 1},
    "QC_PASS_RATE": {"name": "质控合格率", "metric_version": 1},
    "INFECTION_RATE": {"name": "院感发生率", "metric_version": 1},
    "BED_UTILIZATION_RATE": {"name": "床位使用率", "metric_version": 1},
}
BI_METRIC_ALIASES = {
    "AVG_LENGTH_OF_STAY": "AVG_LENGTH_OF_STAY", "AVERAGE_LENGTH_OF_STAY": "AVG_LENGTH_OF_STAY",
    "ALOS": "AVG_LENGTH_OF_STAY", "平均住院日": "AVG_LENGTH_OF_STAY",
    "DRUG_COST_RATIO": "DRUG_COST_RATIO", "DRUG_RATIO": "DRUG_COST_RATIO", "药占比": "DRUG_COST_RATIO",
    "CONSULT_TIMELINESS_RATE": "CONSULT_TIMELINESS_RATE",
    "CONSULT_TIMELINESS": "CONSULT_TIMELINESS_RATE",
    "CONSULTATION_TIMELINESS": "CONSULT_TIMELINESS_RATE", "会诊及时率": "CONSULT_TIMELINESS_RATE",
    "QC_PASS_RATE": "QC_PASS_RATE", "QUALITY_PASS_RATE": "QC_PASS_RATE",
    "EMR_QUALITY_RATE": "QC_PASS_RATE", "质控合格率": "QC_PASS_RATE",
    "INFECTION_RATE": "INFECTION_RATE", "NOSOCOMIAL_INFECTION_RATE": "INFECTION_RATE",
    "院感发生率": "INFECTION_RATE",
    "BED_UTILIZATION_RATE": "BED_UTILIZATION_RATE", "BED_OCCUPANCY_RATE": "BED_UTILIZATION_RATE",
    "床位使用率": "BED_UTILIZATION_RATE",
}
ALLOWED_BI_ROLES = {"ops_director"}
DEFAULT_K = 5


def _audit_bi(staff, action, result="SUCCESS", code=None, resource_id=""):
    try:
        kernel.record_audit(
            actor_id=str(staff.get("id", "unknown")), actor_role=staff.get("role", ""),
            action=action, resource_type="emr_bi", resource_id=str(resource_id or action),
            result=result, detail={"code": code} if code else {"deidentified": True},
        )
    except Exception:
        pass


def _require_bi_actor(actor, *, export=False):
    try:
        staff = staff_snapshot(actor)
    except Exception:
        _audit_bi({}, "DIRECTOR_BI_QUERY", "DENIED", "AUTH_REQUIRED_401")
        raise
    if staff.get("role") not in ALLOWED_BI_ROLES:
        code = "BI_EXPORT_FORBIDDEN_403" if export else "BI_SCOPE_FORBIDDEN_403"
        _audit_bi(staff, "BI_EXPORT" if export else "DIRECTOR_BI_QUERY", "DENIED", code)
        error(code, "无权访问院长 BI", 403)
    return staff


def _normalize_metrics(metrics=None, metric_codes=None, metric=None):
    raw = metrics if metrics is not None else (metric_codes if metric_codes is not None else metric)
    if raw is None:
        raw = []
    if isinstance(raw, str):
        raw = [item for item in raw.split(",") if item.strip()]
    if not isinstance(raw, (list, tuple)) or not raw:
        error("BI_METRIC_UNKNOWN_422", "必须指定有效指标", 422)
    normalized = []
    for item in raw:
        key = str(item).strip().upper()
        code = BI_METRIC_ALIASES.get(key, BI_METRIC_ALIASES.get(str(item).strip()))
        if code is None or code not in BI_METRICS:
            error("BI_METRIC_UNKNOWN_422", f"未知或未授权指标: {item}", 422)
        if code not in normalized:
            normalized.append(code)
    return normalized


def _normalize_window(start, end, period_start=None, period_end=None):
    raw_start = start if start is not None else period_start
    raw_end = end if end is not None else period_end
    now = db_now()
    end_dt = aware_datetime(raw_end, "结束时间") if raw_end is not None else now
    start_dt = aware_datetime(raw_start, "开始时间") if raw_start is not None else end_dt - timedelta(days=30)
    if end_dt <= start_dt:
        error("INVALID_REQUEST_422", "BI 时间窗无效", 422)
    return start_dt, end_dt


def _resolve_org(staff, org_key=None, department_code=None, *, export=False):
    requested = org_key if org_key is not None else department_code
    actor_org = staff.get("department_code")
    if requested is None or str(requested).strip() == "":
        return actor_org or "", actor_org
    requested_text = str(requested).strip()
    if actor_org and str(actor_org) != requested_text:
        code = "BI_EXPORT_FORBIDDEN_403" if export else "BI_SCOPE_FORBIDDEN_403"
        _audit_bi(staff, "BI_EXPORT" if export else "DIRECTOR_BI_QUERY", "DENIED", code)
        error(code, "BI 组织范围越权", 403)
    return requested_text, actor_org


def _definition_hash(metric_code, metric_version=1):
    return sha256_hex({"metric_code": metric_code, "metric_version": int(metric_version),
                       "definition": BI_METRICS.get(metric_code, {})})


def director_bi_query(metrics=None, metric_codes=None, metric=None, start=None, end=None,
                      period_start=None, period_end=None, org_key=None, department_code=None,
                      granularity="TOTAL", k_threshold=DEFAULT_K, metric_version=None,
                      actor=None, include_pii=False, patient_level=False):
    staff = _require_bi_actor(actor)
    if include_pii or patient_level or str(granularity).upper() in ("PATIENT", "DETAIL"):
        _audit_bi(staff, "DIRECTOR_BI_QUERY", "DENIED", "BI_SCOPE_FORBIDDEN_403")
        error("BI_SCOPE_FORBIDDEN_403", "默认禁止患者级明细下钻", 403)
    metric_list = _normalize_metrics(metrics, metric_codes, metric)
    start_dt, end_dt = _normalize_window(start, end, period_start, period_end)
    target_org, _actor_org = _resolve_org(staff, org_key, department_code)
    try:
        threshold = int(k_threshold)
    except (TypeError, ValueError):
        threshold = DEFAULT_K
    if threshold < 1:
        threshold = DEFAULT_K
    metric_filter = Q()
    for code in metric_list:
        metric_filter |= Q(metric_code__iexact=code)
    facts = list(
        DirectorBIFact.objects.filter(
            metric_filter, period_start__lte=end_dt, period_end__gte=start_dt,
        ).filter(Q(org_key=target_org) if target_org else Q()).order_by("metric_code", "pk")
    )
    multi_group = str(granularity).upper() in ("DEPT", "DEPARTMENT", "DIMENSION", "GROUP")
    groups = {}
    for fact in facts:
        key = (fact.metric_code, fact.dimension_key, fact.dimension_value) if multi_group else (
            fact.metric_code, "", "",
        )
        groups.setdefault(key, []).append(fact)
    results = []
    metrics_map = {}
    suppressed_metrics = []
    max_as_of = None
    refresh_batch = ""
    for code in metric_list:
        matching_keys = [key for key in groups if key[0] == code]
        if not matching_keys:
            results.append({
                "metric_code": code, "metric_version": 1,
                "definition_hash": _definition_hash(code, 1), "value": None,
                "sample_count": None, "suppressed": True,
                "suppressed_reason": "NO_DATA", "as_of": None,
            })
            metrics_map[code] = None
            suppressed_metrics.append(code)
            continue
        for key in sorted(matching_keys):
            items = groups[key]
            sample = sum(int(item.sample_count) for item in items)
            if not any(int(item.sample_count) > 0 for item in items):
                sample = len(items)
            as_of = max(item.as_of for item in items)
            if max_as_of is None or as_of > max_as_of:
                max_as_of = as_of
            refresh_batch = items[-1].refresh_batch or refresh_batch
            metric_ver = int(items[-1].metric_version or 1)
            def_hash = items[-1].definition_hash or _definition_hash(code, metric_ver)
            suppressed = sample < threshold
            value = None
            if not suppressed:
                total = sum((Decimal(item.metric_value) for item in items), Decimal("0.00"))
                value = format(total, "f")
            row = {
                "metric_code": code, "metric_version": metric_ver, "definition_hash": def_hash,
                "value": value, "sample_count": None if suppressed else sample,
                "suppressed": suppressed,
                "suppressed_reason": "K_ANONYMITY" if suppressed else None,
                "as_of": utc_iso(as_of),
            }
            if multi_group:
                row["dimension_key"] = key[1]
                row["dimension_value"] = key[2]
            results.append(row)
            if code not in metrics_map or not suppressed:
                metrics_map[code] = value
            if suppressed and code not in suppressed_metrics:
                suppressed_metrics.append(code)
    as_of_text = utc_iso(max_as_of) if max_as_of is not None else utc_iso(db_now())
    payload = {
        "as_of": as_of_text, "refresh_batch": refresh_batch or None,
        "metric_version": int(metric_version or 1),
        "definition_hash": _definition_hash(metric_list[0], 1),
        "org_key": target_org, "granularity": str(granularity or "TOTAL").upper(),
        "scope": {"org_key": target_org, "period_start": utc_iso(start_dt),
                  "period_end": utc_iso(end_dt), "granularity": str(granularity or "TOTAL").upper()},
        "k_threshold": threshold, "k_anonymity_threshold": threshold,
        "deidentified": True, "results": results, "items": results,
        "metrics": metrics_map, "suppressed_metrics": suppressed_metrics,
    }
    _audit_bi(staff, "DIRECTOR_BI_QUERY", "SUCCESS", resource_id=",".join(metric_list))
    return payload


@command
def request_bi_export(ctx, metrics=None, metric_codes=None, metric=None, start=None, end=None,
                      period_start=None, period_end=None, org_key=None, department_code=None,
                      granularity="TOTAL", format="CSV", reason="", include_pii=False,
                      patient_level=False, k_threshold=DEFAULT_K):
    staff = ctx.staff
    if staff.get("role") not in ALLOWED_BI_ROLES:
        _audit_bi(staff, "BI_EXPORT", "DENIED", "BI_EXPORT_FORBIDDEN_403")
        error("BI_EXPORT_FORBIDDEN_403", "无权导出院长 BI", 403)
    if include_pii or patient_level or str(granularity).upper() in ("PATIENT", "DETAIL"):
        _audit_bi(staff, "BI_EXPORT", "DENIED", "BI_EXPORT_PII_BLOCKED_422")
        error("BI_EXPORT_PII_BLOCKED_422", "禁止导出患者级 PII 明细", 422)
    metric_list = _normalize_metrics(metrics, metric_codes, metric)
    start_dt, end_dt = _normalize_window(start, end, period_start, period_end)
    target_org, _actor_org = _resolve_org(staff, org_key, department_code, export=True)
    fmt = str(format or "CSV").strip().upper()
    if fmt not in ("CSV", "JSON", "XLSX"):
        error("INVALID_REQUEST_422", "导出格式无效", 422)
    try:
        threshold = max(1, int(k_threshold))
    except (TypeError, ValueError):
        threshold = DEFAULT_K
    scope = {
        "metrics": metric_list, "org_key": target_org, "period_start": utc_iso(start_dt),
        "period_end": utc_iso(end_dt), "granularity": str(granularity or "TOTAL").upper(),
        "format": fmt, "k_threshold": threshold, "deidentified": True,
    }
    query_hash = sha256_hex(scope)
    now = db_now()
    ctx.set_before({"export_job_id": None, "org_key": target_org, "query_hash": query_hash})
    ctx.set_reason(str(reason or ""), "BI_EXPORT")
    job, created = BIExportJob.objects.get_or_create(
        idempotency_key=ctx.key,
        defaults={
            "requester_id": ctx.actor_id, "query_hash": query_hash, "scope_json": scope,
            "status": "PENDING", "expires_at": now + timedelta(hours=2), "version": 0,
            "updated_at": now,
        },
    )
    if job.requester_id != ctx.actor_id or job.query_hash != query_hash:
        error("IDEMPOTENCY_MISMATCH_409", "导出幂等键已用于其他请求", 409)
    ctx.set_after({"export_job_id": str(job.pk), "watermark_id": job.watermark_id,
                   "status": job.status, "query_hash": query_hash,
                   "expires_at": utc_iso(job.expires_at)})
    ctx.emit("emr_bi", job.pk, "BIExportRequested", export_job_id=job.pk,
             watermark_id=job.watermark_id, status="PENDING", query_hash=query_hash)
    ctx.commit("BI_EXPORT_REQUESTED", resource_type="emr_bi_export", resource_id=str(job.pk))
    return {"export_job_id": str(job.pk), "job_id": str(job.pk), "status": "PENDING",
            "watermark_id": job.watermark_id, "query_hash": query_hash,
            "expires_at": utc_iso(job.expires_at), "version": int(job.version),
            "http_status": 202, "deidentified": True}


def process_bi_export_jobs(limit=20):
    jobs = list(
        BIExportJob.objects.filter(status="PENDING").order_by("pk").values_list("pk", flat=True)[:limit]
    )
    ready = 0
    now = db_now()
    for job_id in jobs:
        with transaction.atomic():
            job = BIExportJob.objects.select_for_update().filter(pk=job_id, status="PENDING").first()
            if job is None:
                continue
            job.status = "READY"
            job.file_ref = f"watermarked/{job.watermark_id}.{job.scope_json.get('format', 'CSV').lower()}"
            job.version = int(job.version) + 1
            job.updated_at = now
            job.save(update_fields=["status", "file_ref", "version", "updated_at"])
            ready += 1
    return {"processed": ready, "ready": ready}


def get_bi_export_job(job_id, actor=None):
    staff = _require_bi_actor(actor, export=True)
    job = BIExportJob.objects.filter(pk=uuid_value(job_id)).first()
    if job is None:
        error("NOT_FOUND_404", "导出任务不存在", 404)
    if not (staff.get("role") in ALLOWED_BI_ROLES and (
        staff.get("department_code") in (None, "") or True
    )):
        error("BI_EXPORT_FORBIDDEN_403", "无权查看导出任务", 403)
    return {
        "export_job_id": str(job.pk), "status": job.status,
        "watermark_id": job.watermark_id, "file_ref": job.file_ref,
        "query_hash": job.query_hash, "expires_at": utc_iso(job.expires_at),
        "version": int(job.version), "scope": job.scope_json,
    }
