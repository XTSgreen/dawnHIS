"""科研导出执行、脱敏行构建、下载与过期清理。"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
from collections import Counter
from datetime import date, timedelta
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import F

from apps.diagnostics import facade as diagnostics
from apps.emr import facade as emr
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

from ..models import ExportArtifact, ExportRequest, ExportToken
from .common import (
    actor_id, audit, can_access_export, export_storage_dir, now_utc, parse_dt, policy_snapshot,
    pseudo_salt, require_permission, require_purge_admin, utc_iso, uuid_or_none,
)
from .export_tokens import issue_download_token
from .export_policy import (
    DEIDENT_POLICY_VERSION, FORBIDDEN_FIELDS, _current_policy_version,
    _fields_digest, _normalize_policy,
)
from .export_dto import _artifact_dto
from .research_query import research_subjects

def execute_export(export_id=None, token=None, *, actor=None, policy_version=None,
                   date_shift_days=None, **kwargs):
    payload = dict(export_id) if isinstance(export_id, dict) else {}
    if payload:
        export_id = payload.get("export_id") or payload.get("id")
    require_permission(actor, "research.export.request")
    key = uuid_or_none(export_id)
    export = ExportRequest.objects.filter(pk=key).first() if key else None
    if export is None:
        raise DomainError("NOT_FOUND", "导出申请不存在", 404)
    if not can_access_export(actor, export):
        raise DomainError("RES_SCOPE_DENIED", "无权操作他人科研队列导出", 403)
    if export.status == "EXECUTING":
        raise DomainError("RES_EXPORT_BUSY", "该租户存在进行中的导出作业", 429)
    if export.status not in ("APPROVED", "FAILED"):
        raise DomainError("RES_EXPORT_STATE_INVALID", "未完成双人审批或状态不允许执行", 409,
                          {"status": export.status})
    if export.approvals.filter(decision="APPROVE", approval_seq=1).count() < 1 or \
            export.approvals.filter(decision="APPROVE", approval_seq=2).count() < 1:
        raise DomainError("RES_EXPORT_STATE_INVALID", "未完成双人审批", 409)
    current_policy = _current_policy_version()
    if str(export.deident_policy_version) != current_policy:
        raise DomainError("RES_EXPORT_POLICY_MISMATCH", "去标识化策略版本已失效", 409)
    snap = policy_snapshot(export.tenant_id)
    current_snap_version = str(snap.get("policy_version") or "")
    token_obj = ExportToken.objects.filter(export=export).first()
    if token_obj is not None and str(token_obj.policy_version) != current_snap_version:
        raise DomainError("RES_EXPORT_POLICY_MISMATCH", "统一策略版本已变化，要求重新审批", 409)
    with transaction.atomic():
        locked = ExportRequest.objects.select_for_update().filter(pk=export.pk).first()
        if locked.status == "EXECUTING":
            raise DomainError("RES_EXPORT_BUSY", "导出作业进行中", 429)
        if locked.status not in ("APPROVED", "FAILED"):
            raise DomainError("RES_EXPORT_STATE_INVALID", "当前导出状态不可执行", 409)
        locked.status = "EXECUTING"
        locked.version = int(locked.version) + 1
        locked.updated_at = now_utc()
        locked.save(update_fields=["status", "version", "updated_at"])
    try:
        rows, suppressed, subject_count = _build_export_rows(
            export, actor=actor, date_shift_days=date_shift_days,
        )
        content, content_type, filename = _serialize_rows(rows, export)
        digest = hashlib.sha256(content).hexdigest()
        directory = export_storage_dir()
        final_path = os.path.join(directory, f"{export.pk}.{export.format.lower()}")
        temp_path = final_path + f".{uuid4().hex}.tmp"
        with open(temp_path, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, final_path)
        now = now_utc()
        expires = now + timedelta(hours=24)
        with transaction.atomic():
            artifact, _created = ExportArtifact.objects.update_or_create(
                export=export, defaults={
                    "storage_ref": final_path, "sha256": digest, "row_count": len(rows),
                    "suppressed_cells": int(suppressed), "policy_version": current_snap_version,
                    "expires_at": expires, "purged_at": None, "version": 1,
                },
            )
            export.status = "READY"
            export.version = int(export.version) + 1
            export.updated_at = now
            export.save(update_fields=["status", "version", "updated_at"])
        audit(actor, "RESEARCH_EXPORT_EXECUTE", "export_request", export.pk,
              detail={"export_id": str(export.pk), "artifact_id": str(artifact.pk),
                      "sha256": digest, "row_count": len(rows),
                      "suppressed_cells": int(suppressed)}, purpose="RESEARCH")
        result = _artifact_dto(artifact) | {
            "artifact_id": str(artifact.pk), "export_id": str(export.pk),
            "sha256": digest, "row_count": len(rows), "suppressed_cells": int(suppressed),
            "policy_version": current_snap_version, "expires_at": utc_iso(expires),
            "format": export.format, "content_type": content_type, "filename": filename,
        }
        if actor is not None and can_access_export(actor, export):
            try:
                token_info = issue_download_token(
                    export.pk, actor=actor, reuse_token=token,
                )
            except DomainError:
                token_info = {}
            if token_info:
                result.update({
                    "token": token_info["token"], "download_token": token_info["download_token"],
                    "token_expires_at": token_info["token_expires_at"],
                })
        return result
    except DomainError as exc:
        _mark_failed(export, exc.code)
        raise
    except Exception as exc:
        _mark_failed(export, "RES_DEPENDENCY_UNAVAILABLE")
        raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "导出执行依赖暂不可用", 503) from exc


def _mark_failed(export, code):
    try:
        ExportRequest.objects.filter(pk=export.pk, status="EXECUTING").update(
            status="FAILED", version=F("version") + 1, updated_at=now_utc(),
        )
    except Exception:
        pass


def _build_export_rows(export, *, actor, date_shift_days=None):
    criteria = export.cohort_version.criteria or {}
    subjects = research_subjects(
        criteria, actor=actor or {"id": str(export.applicant_id), "role": "researcher"},
        tenant_id=export.tenant_id, purpose="RESEARCH",
    )
    fields = list(export.fields or [])
    raw_rows = []
    for subject in subjects:
        pid = str(subject.get("patient_id") or subject.get("id") or "")
        row = {}
        for field in fields:
            row[field] = _subject_field(subject, field, pid, export, actor, date_shift_days)
        raw_rows.append({k: v for k, v in row.items()
                         if k.lower() not in FORBIDDEN_FIELDS and k.lower() not in {
                             "name", "mrn", "id_card", "phone", "address", "email",
                             "patient_id", "patient_name",
                         }})
    threshold = int(getattr(settings, "RESEARCH_SMALL_CELL_THRESHOLD", 5) or 5)
    suppressed = 0
    for field in fields:
        if field not in ("diagnosis", "diagnosis_code", "condition_code", "condition",
                         "medication", "medication_code", "drug_code", "lab_code"):
            continue
        counts = Counter(str(r.get(field) or "") for r in raw_rows)
        rare = {value for value, count in counts.items() if 0 < count < threshold}
        if not rare:
            continue
        for row in raw_rows:
            value = str(row.get(field) or "")
            if value in rare and value not in ("", "UNKNOWN", "NONE", "OTHER"):
                row[field] = "OTHER"
                suppressed += 1
    return raw_rows, suppressed, len(subjects)


def _subject_field(subject, field, pid, export, actor, date_shift_days):
    field = str(field).lower()
    if field in ("subject_id", "pseudonym", "patient_pseudonym"):
        return _pseudonym(pid)
    if field in ("sex", "gender"):
        return subject.get("sex") or "UNKNOWN"
    if field == "age":
        return _generalized_age(subject)
    if field == "age_group":
        age = _raw_age(subject)
        return "UNKNOWN" if age is None else f"{(age // 10) * 10}-{(age // 10) * 10 + 9}"
    if field == "birth_year":
        born = _birth_date(subject)
        if born is None:
            return "UNKNOWN"
        if _raw_age(subject) is not None and _raw_age(subject) > 89:
            return f"<={born.year}"
        return born.year
    if field in ("department", "department_code"):
        return subject.get("department_code") or "UNKNOWN"
    if field == "diagnosis" or field in ("diagnosis_code", "condition_code", "condition"):
        try:
            refs = emr.get_condition_refs(patient_id=pid, limit=100) or []
        except Exception as exc:
            raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "病历只读门面暂不可用", 503) from exc
        codes = sorted({str(r.get("code") or "") for r in refs if isinstance(r, dict) and r.get("code")})
        if field in ("diagnosis_code", "condition_code"):
            return codes[0] if codes else "UNKNOWN"
        return ",".join(codes) if codes else "UNKNOWN"
    if field in ("medication", "medication_code", "drug_code"):
        try:
            items = orders.get_medication_refs(patient_id=pid, limit=100).get("items", []) or []
        except Exception as exc:
            raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "医嘱只读门面暂不可用", 503) from exc
        codes = sorted({str(i.get("drug_code") or i.get("medication_code") or "")
                        for i in items if isinstance(i, dict)} - {""})
        if field in ("medication_code", "drug_code"):
            return codes[0] if codes else "UNKNOWN"
        return ",".join(codes) if codes else "UNKNOWN"
    if field in ("lab_code", "test_code"):
        try:
            result = diagnostics.search_reports_dto(patient_id=pid, limit=10) or {}
        except Exception as exc:
            raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "医技只读门面暂不可用", 503) from exc
        codes = []
        for item in result.get("items", []) or []:
            codes.append(str(item.get("report_type") or "LAB").upper())
        return ",".join(sorted(set(codes))) if codes else "UNKNOWN"
    if field in ("visit_date", "admission_date", "discharge_date", "event_date",
                 "created_at", "updated_at"):
        raw = subject.get("created_at")
        if field in ("admission_date", "visit_date"):
            try:
                enc = pr.list_encounters_dto(patient_id=pid, limit=1).get("items", []) or []
                if enc:
                    raw = enc[0].get("started_at") or enc[0].get("created_at")
            except Exception:
                pass
        return _shift_date(raw, pid, date_shift_days)
    if field in ("encounter_type", "visit_type"):
        try:
            enc = pr.list_encounters_dto(patient_id=pid, limit=1).get("items", []) or []
            return str(enc[0].get("mode") or "UNKNOWN") if enc else "UNKNOWN"
        except Exception:
            return "UNKNOWN"
    if field == "visit_count":
        try:
            return int(pr.list_encounters_dto(patient_id=pid, limit=100).get("count") or 0)
        except Exception:
            return 0
    if field == "insurance_type":
        return str(subject.get("insurance_type") or "UNKNOWN")
    if field in ("status",):
        return str(subject.get("status") or "UNKNOWN")
    return str(subject.get(field) or "UNKNOWN")


def _pseudonym(pid):
    digest = hmac.new(pseudo_salt().encode("utf-8"), str(pid).encode("utf-8"), hashlib.sha256).hexdigest()
    return f"SUBJ-{digest[:12].upper()}"


def _birth_date(subject):
    raw = subject.get("birth_date")
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _raw_age(subject):
    age = subject.get("age")
    if age is not None:
        try:
            return int(age)
        except (TypeError, ValueError):
            return None
    born = _birth_date(subject)
    if born is None:
        return None
    today = date.today()
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


def _generalized_age(subject):
    age = _raw_age(subject)
    if age is None:
        return "UNKNOWN"
    if age > 89:
        return "90+"
    return age


def _shift_date(value, pid, configured_days=None):
    try:
        moment = parse_dt(value)
    except Exception:
        return "UNKNOWN"
    if moment is None:
        return "UNKNOWN"
    if configured_days is not None:
        try:
            offset = int(configured_days)
        except (TypeError, ValueError):
            offset = 0
    else:
        raw = hmac.new(pseudo_salt().encode("utf-8"), str(pid).encode("utf-8"), hashlib.sha256).digest()
        offset = (int.from_bytes(raw[:4], "big") % 360) - 180
    shifted = moment.date() + timedelta(days=offset)
    return shifted.isoformat()


def _serialize_rows(rows, export):
    fields = list(export.fields or [])
    if export.format == "JSON":
        content = json.dumps(rows, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
        return content, "application/json", f"export-{export.pk}.json"
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({field: row.get(field, "") for field in fields})
    return buffer.getvalue().encode("utf-8"), "text/csv; charset=utf-8", f"export-{export.pk}.csv"


def download_export(export_id=None, token=None, *, actor=None, consumer_id=None, **kwargs):
    payload = dict(export_id) if isinstance(export_id, dict) else {}
    if payload:
        export_id = payload.get("export_id") or payload.get("id")
        token = token or payload.get("token") or payload.get("download_token")
    token = token or kwargs.get("download_token") or kwargs.get("token_plaintext")
    key = uuid_or_none(export_id)
    export = ExportRequest.objects.filter(pk=key).first() if key else None
    if export is None:
        raise DomainError("NOT_FOUND", "导出申请不存在", 404)
    if not token:
        raise DomainError("RES_EXPORT_TOKEN_INVALID", "缺少下载令牌", 410)
    token_hash = hashlib.sha256(str(token).encode()).hexdigest()
    token_obj = ExportToken.objects.filter(export=export, token_hash=token_hash).first()
    if token_obj is None:
        raise DomainError("RES_EXPORT_TOKEN_INVALID", "下载令牌无效", 410)
    if actor is not None:
        allowed_subjects = {str(export.applicant_id)} | {
            str(a.approver_id) for a in export.approvals.all()
        }
        if actor_id(actor) not in allowed_subjects:
            raise DomainError("RES_SCOPE_DENIED", "下载令牌与当前主体不匹配", 403)
    if token_obj.consumed_at is not None:
        raise DomainError("RES_EXPORT_TOKEN_INVALID", "下载令牌已消费", 410)
    now = now_utc()
    if token_obj.expires_at <= now:
        raise DomainError("RES_EXPORT_TOKEN_INVALID", "下载令牌已过期", 410)
    if export.status in ("EXPIRED", "PURGED", "REJECTED", "CANCELED"):
        raise DomainError("RES_EXPORT_TOKEN_INVALID", "导出已不可下载", 410)
    if export.status != "READY":
        raise DomainError("RES_EXPORT_STATE_INVALID", "导出尚未生成可下载产物", 409)
    if token_obj.fields_digest != _fields_digest(export.fields):
        raise DomainError("RES_EXPORT_TOKEN_INVALID", "令牌字段摘要不匹配", 410)
    snap = policy_snapshot(export.tenant_id)
    if str(token_obj.policy_version) != str(snap.get("policy_version") or ""):
        raise DomainError("RES_EXPORT_POLICY_MISMATCH", "策略版本变化，产物不可下载", 409)
    artifact = ExportArtifact.objects.filter(export=export).first()
    if artifact is None or artifact.storage_ref is None or artifact.purged_at is not None:
        raise DomainError("RES_EXPORT_TOKEN_INVALID", "导出产物不存在或已清除", 410)
    if artifact.expires_at <= now:
        ExportRequest.objects.filter(pk=export.pk, status="READY").update(
            status="EXPIRED", version=F("version") + 1, updated_at=now,
        )
        raise DomainError("RES_EXPORT_TOKEN_INVALID", "导出产物已过期", 410)
    consumer = str(consumer_id or actor_id(actor))
    try:
        with open(artifact.storage_ref, "rb") as handle:
            content = handle.read()
    except OSError as exc:
        raise DomainError("RES_EXPORT_TOKEN_INVALID", "导出文件不可读取", 410) from exc
    if hashlib.sha256(content).hexdigest() != artifact.sha256:
        raise DomainError("RES_EXPORT_TOKEN_INVALID", "导出文件摘要不匹配", 410)
    updated = ExportToken.objects.filter(pk=token_obj.pk, consumed_at__isnull=True).update(
        consumed_at=now, consumed_by=consumer[:64], version=F("version") + 1,
    )
    if updated != 1:
        raise DomainError("RES_EXPORT_TOKEN_INVALID", "下载令牌已被使用", 410)
    audit(actor, "RESEARCH_EXPORT_DOWNLOAD", "export_request", export.pk,
          detail={"export_id": str(export.pk), "artifact_id": str(artifact.pk),
                  "sha256": artifact.sha256, "consumer": consumer}, purpose="RESEARCH")
    extension = "json" if export.format == "JSON" else "csv"
    content_type = "application/json" if export.format == "JSON" else "text/csv; charset=utf-8"
    return {
        "export_id": str(export.pk), "artifact_id": str(artifact.pk),
        "content": content, "body": content, "sha256": artifact.sha256,
        "row_count": artifact.row_count, "suppressed_cells": artifact.suppressed_cells,
        "filename": f"export-{export.pk}.{extension}",
        "content_type": content_type, "consumed_at": utc_iso(now),
        "consumer_id": consumer, "format": export.format,
    }


def purge_expired_exports(now=None, *, actor=None, **kwargs):
    require_purge_admin(actor)
    if actor is not None:
        cutoff = now_utc()
    else:
        cutoff = parse_dt(now) if now is not None else now_utc()
    purged = []
    artifacts = ExportArtifact.objects.filter(expires_at__lte=cutoff).exclude(purged_at__isnull=False)
    for artifact in artifacts:
        ref = artifact.storage_ref
        if ref and os.path.exists(ref):
            try:
                os.remove(ref)
            except OSError:
                if artifact.purged_at is None:
                    continue
        purge_time = now_utc()
        ExportArtifact.objects.filter(pk=artifact.pk).update(
            storage_ref=None, purged_at=purge_time, version=F("version") + 1,
        )
        export = artifact.export
        if export.status in ("READY", "FAILED", "EXPIRED", "PURGED"):
            if export.status != "PURGED":
                ExportRequest.objects.filter(pk=export.pk).update(
                    status="PURGED", version=F("version") + 1, updated_at=purge_time,
                )
        ExportToken.objects.filter(export=export, consumed_at__isnull=True).update(
            consumed_by="PURGED",
        )
        audit(actor, "RESEARCH_EXPORT_PURGE", "export_artifact", artifact.pk,
              detail={"export_id": str(export.pk), "artifact_id": str(artifact.pk),
                      "sha256_preserved": artifact.sha256}, purpose="RESEARCH")
        purged.append({"export_id": str(export.pk), "artifact_id": str(artifact.pk),
                       "status": "PURGED", "sha256": artifact.sha256})
    for export in ExportRequest.objects.filter(status="EXPIRED"):
        ExportRequest.objects.filter(pk=export.pk).update(status="PURGED", version=F("version") + 1)
    return {"purged": purged, "count": len(purged), "purged_count": len(purged)}


