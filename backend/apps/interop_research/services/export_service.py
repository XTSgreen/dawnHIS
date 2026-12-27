"""科研导出申请、双人审批、一次性令牌、脱敏产物生成与清理服务。"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
import secrets
from collections import Counter
from datetime import date, datetime, timedelta, timezone as dt_timezone
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.diagnostics import facade as diagnostics
from apps.emr import facade as emr
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError
from apps.kernel import facade as kernel

from ..models import ExportApproval, ExportRequest, ExportToken
from .common import (
    actor_id, actor_name, actor_role, authenticated_role, audit, canonical_json, digest_json,
    digest_text, export_storage_dir, now_utc, parse_dt, policy_snapshot, pseudo_salt,
    require_permission, utc_iso, uuid_or_none,
)
from .research_service import require_cohort_owner, resolve_cohort_version
from .export_policy import (
    ALLOWED_FIELDS, APPROVER_ROLES, DEIDENT_POLICY_VERSION, FORBIDDEN_FIELDS,
    POLICY_ALIASES, _current_policy_version, _fields_digest, _normalize_policy,
)
from .export_dto import _export_dto, get_export
from .export_execute import (
    download_export, execute_export, purge_expired_exports,
)

def request_export(command=None, *, actor=None, cohort_id=None, cohort_version_id=None,
                   cohort_version=None, fields=None, format=None, export_format=None,
                   purpose=None, legal_basis=None, deident_policy_version=None,
                   idempotency_key=None, tenant_id=None, **kwargs):
    payload = dict(command) if isinstance(command, dict) else {}
    if command is not None and not isinstance(command, dict):
        if hasattr(command, "pk") and actor is None:
            actor = command
        elif isinstance(command, str):
            cohort_id = cohort_id or command
    merged = {**payload, **kwargs}
    cohort_id = cohort_id or merged.get("cohort_id")
    cohort_version_id = cohort_version_id or merged.get("cohort_version_id") or merged.get("cohort_version")
    fields = fields if fields is not None else merged.get("fields")
    fmt = str(format or export_format or merged.get("format") or merged.get("export_format") or "CSV").upper()
    purpose = purpose or merged.get("purpose") or ""
    legal_basis = legal_basis or merged.get("legal_basis") or "ETHICS_APPROVAL"
    deident_policy_version = deident_policy_version if deident_policy_version is not None else merged.get("deident_policy_version")
    idempotency_key = idempotency_key or merged.get("idempotency_key")
    require_permission(actor, "research.export.request")
    if fmt not in ("CSV", "JSON"):
        raise DomainError("INVALID_REQUEST_422", "导出格式仅支持 CSV/JSON", 422)
    if not isinstance(fields, (list, tuple)) or not [x for x in fields if str(x).strip()]:
        raise DomainError("RES_FIELD_NOT_ALLOWED", "导出字段不能为空", 403)
    final_fields = [str(x).strip() for x in fields if str(x).strip()]
    for field in final_fields:
        key = field.lower()
        if key in FORBIDDEN_FIELDS or key not in ALLOWED_FIELDS:
            raise DomainError("RES_FIELD_NOT_ALLOWED", f"字段超出最小必要白名单: {field}", 403,
                              {"field": field})
    if len(set(final_fields)) != len(final_fields):
        raise DomainError("RES_FIELD_NOT_ALLOWED", "导出字段存在重复", 403)
    normalized_policy = _normalize_policy(deident_policy_version)
    if normalized_policy != _current_policy_version():
        raise DomainError("RES_EXPORT_POLICY_MISMATCH", "去标识化策略版本失效", 409,
                          {"requested": normalized_policy, "current": _current_policy_version()})
    cohort, version = resolve_cohort_version(
        cohort_id, cohort_version, tenant_id=tenant_id, cohort_version_id=cohort_version_id,
    )
    require_cohort_owner(cohort, actor)
    tenant = str(tenant_id or cohort.tenant_id or "default")
    applicant = actor_id(actor)
    if not purpose:
        purpose = cohort.purpose or "RESEARCH"
    if not idempotency_key:
        idempotency_key = uuid4().hex
    digest = digest_json({
        "tenant_id": tenant, "cohort_id": str(cohort.pk), "cohort_version_id": str(version.pk),
        "applicant_id": applicant, "purpose": purpose, "legal_basis": legal_basis,
        "fields": sorted(final_fields), "format": fmt,
        "deident_policy_version": normalized_policy,
    })
    existing = ExportRequest.objects.filter(
        tenant_id=tenant, idempotency_key=str(idempotency_key),
    ).first()
    if existing is not None:
        if existing.request_digest != digest:
            raise DomainError("RES_EXPORT_STATE_INVALID", "同幂等键请求摘要冲突", 409,
                              {"reason": "IDEMPOTENCY_CONFLICT"})
        return _export_dto(existing) | {"replay": True}
    now = now_utc()
    try:
        with transaction.atomic():
            export = ExportRequest.objects.create(
                tenant_id=tenant, cohort=cohort, cohort_version=version,
                applicant_id=applicant[:64], purpose=str(purpose)[:200],
                legal_basis=str(legal_basis)[:200], fields=final_fields, format=fmt,
                deident_policy_version=normalized_policy, status="REQUESTED",
                idempotency_key=str(idempotency_key)[:128], request_digest=digest,
                updated_at=now, version=0,
            )
    except Exception as exc:
        existing = ExportRequest.objects.filter(
            tenant_id=tenant, idempotency_key=str(idempotency_key),
        ).first()
        if existing is not None and existing.request_digest == digest:
            return _export_dto(existing) | {"replay": True}
        raise DomainError("RES_EXPORT_STATE_INVALID", "导出申请幂等冲突", 409) from exc
    audit(actor, "RESEARCH_EXPORT_REQUEST", "export_request", export.pk,
          detail={"export_id": str(export.pk), "fields_digest": _fields_digest(final_fields),
                  "format": fmt, "request_digest": digest}, purpose="RESEARCH")
    return _export_dto(export) | {"replay": False, "fields_digest": _fields_digest(final_fields)}


def approve_export(export_id=None, decision="APPROVE", reason="", reauth_proof=None,
                   *, actor=None, approver=None, password=None, approver_role=None,
                   approval_seq=None, tenant_id=None, reauth_at=None, **kwargs):
    payload = dict(export_id) if isinstance(export_id, dict) else {}
    if payload:
        export_id = payload.get("export_id") or payload.get("id")
        decision = payload.get("decision", decision)
        reason = payload.get("reason", reason)
        reauth_proof = payload.get("reauth_proof", reauth_proof)
        if password is None:
            password = payload.get("password")
        approver = approver or payload.get("approver")
        if not actor and "actor" in payload:
            actor = payload["actor"]
    merged = {**payload, **kwargs}
    action = str(merged.get("action") or decision or "APPROVE").strip().upper()
    if action in ("APPROVE", "APPROVED", "批准"):
        action = "APPROVE"
    elif action in ("REJECT", "REJECTED", "拒绝"):
        action = "REJECT"
    else:
        raise DomainError("RES_APPROVAL_QUALIFICATION", "审批动作非法", 403)
    if actor is None:
        raise DomainError("RES_APPROVAL_QUALIFICATION", "缺少已认证审批主体", 403)
    approver_id = str(actor_id(actor))
    if approver is not None:
        override = approver.get("id") if isinstance(approver, dict) else (
            getattr(approver, "pk", None) or getattr(approver, "id", None) or approver
        )
        if str(override) != approver_id:
            raise DomainError("RES_APPROVAL_QUALIFICATION", "审批身份必须来自认证会话", 403)
    key = uuid_or_none(export_id)
    export = ExportRequest.objects.filter(pk=key).first() if key else None
    if export is None or (tenant_id and str(export.tenant_id) != str(tenant_id)):
        raise DomainError("NOT_FOUND", "导出申请不存在", 404)
    if str(approver_id) == str(export.applicant_id):
        audit(actor, "RESEARCH_EXPORT_APPROVE", "export_request", export.pk,
              result="DENIED", detail={"reason": "RES_APPROVAL_SELF"})
        raise DomainError("RES_APPROVAL_SELF", "申请人不可审批本人导出申请", 409)
    snapshot = kernel.get_staff_identity_snapshot(
        uuid_or_none(approver_id), include_department_code=True,
    ) if uuid_or_none(approver_id) else None
    if not snapshot or not snapshot.get("is_active"):
        raise DomainError("RES_APPROVAL_QUALIFICATION", "审批人账号无效或已停用", 403)
    role = str(snapshot.get("role") or authenticated_role(actor) or "")
    if approver_role not in (None, "") and str(approver_role) != role:
        audit(actor, "RESEARCH_EXPORT_APPROVE", "export_request", export.pk,
              result="DENIED", detail={"reason": "RES_APPROVAL_ROLE_SPOOF"})
        raise DomainError("RES_APPROVAL_QUALIFICATION", "审批角色声明与认证身份不一致", 403)
    approver_actor = {
        "id": approver_id, "role": role, "username": actor_name(actor), "is_active": True,
    }
    if role not in APPROVER_ROLES:
        audit(approver_actor, "RESEARCH_EXPORT_APPROVE", "export_request", export.pk,
              result="DENIED", detail={"reason": "RES_APPROVAL_QUALIFICATION"})
        raise DomainError("RES_APPROVAL_QUALIFICATION", "审批人角色不符合资格", 403)
    try:
        kernel.require_permission(approver_actor, "research.export.approve")
    except DomainError as exc:
        audit(approver_actor, "RESEARCH_EXPORT_APPROVE", "export_request", export.pk,
              result="DENIED", detail={"reason": "RES_APPROVAL_QUALIFICATION"})
        raise DomainError("RES_APPROVAL_QUALIFICATION", "审批人缺少独立审批授权", 403) from exc
    verified_at = _verify_reauth(approver_actor, reauth_proof, password, merged)
    token_plain = None
    with transaction.atomic():
        locked = ExportRequest.objects.select_for_update().filter(pk=export.pk).first()
        if locked.status not in ("REQUESTED", "FIRST_APPROVED"):
            raise DomainError("RES_EXPORT_STATE_INVALID", "当前导出状态不可审批", 409,
                              {"status": locked.status})
        if locked.approvals.filter(approver_id=str(approver_id)).exists():
            raise DomainError("RES_APPROVAL_DUPLICATE", "同一审批人重复审批", 409)
        if locked.approvals.filter(decision="REJECT").exists():
            raise DomainError("RES_EXPORT_STATE_INVALID", "已拒绝申请不可再审批", 409)
        next_seq = 1 if locked.status == "REQUESTED" else 2
        if approval_seq is not None and int(approval_seq) != next_seq:
            raise DomainError("RES_APPROVAL_DUPLICATE", "审批顺序冲突", 409)
        if next_seq == 2:
            first = locked.approvals.filter(approval_seq=1, decision="APPROVE").first()
            if first is None:
                raise DomainError("RES_EXPORT_STATE_INVALID", "缺少第一审批", 409)
            if str(first.approver_id) == str(approver_id):
                raise DomainError("RES_APPROVAL_DUPLICATE", "两位审批人必须互异", 409)
        now = now_utc()
        try:
            ExportApproval.objects.create(
                export=locked, approver_id=str(approver_id)[:64], approval_seq=next_seq,
                decision=action, approver_role=role[:64], reauth_at=verified_at,
                reason=str(reason or "")[:1000],
            )
        except Exception as exc:
            raise DomainError("RES_APPROVAL_DUPLICATE", "审批冲突或资格校验失败", 409) from exc
        if action == "REJECT":
            locked.status = "REJECTED"
        elif next_seq == 1:
            locked.status = "FIRST_APPROVED"
        else:
            locked.status = "APPROVED"
            token_plain = secrets.token_urlsafe(32)
            snap = policy_snapshot(locked.tenant_id)
            expires = now + timedelta(hours=24)
            ExportToken.objects.create(
                export=locked, token_hash=hashlib.sha256(token_plain.encode()).hexdigest(),
                fields_digest=_fields_digest(locked.fields),
                policy_version=str(snap.get("policy_version") or ""),
                nonce=uuid4(), expires_at=expires, version=0,
            )
        locked.version = int(locked.version) + 1
        locked.updated_at = now
        locked.save(update_fields=["status", "version", "updated_at"])
    audit(approver_actor, "RESEARCH_EXPORT_APPROVE", "export_request", export.pk,
          detail={"export_id": str(export.pk), "decision": action, "approval_seq": next_seq,
                  "approver_role": role, "reauth_at": utc_iso(verified_at)},
          purpose="RESEARCH")
    result = _export_dto(ExportRequest.objects.get(pk=export.pk)) | {
        "token_issued": token_plain is not None,
        "approval_seq": next_seq,
    }
    if token_plain:
        result.update({
            "token": token_plain, "download_token": token_plain,
            "token_expires_at": utc_iso(locked.token.expires_at),
            "token_hash_stored": locked.token.token_hash,
        })
    return result


def _verify_reauth(actor, proof, password, merged):
    now = now_utc()
    candidate_password = password
    if candidate_password is None and isinstance(proof, dict):
        candidate_password = proof.get("password")
    elif candidate_password is None and isinstance(proof, str) and proof.strip():
        candidate_password = proof
    if candidate_password is None:
        candidate_password = merged.get("password")
    if not candidate_password:
        raise DomainError("RES_APPROVAL_QUALIFICATION", "必须提供审批人口令完成服务端二次认证", 403)
    staff_key = uuid_or_none(actor_id(actor))
    ok = False
    if staff_key is not None:
        try:
            ok = bool(kernel.verify_staff_password(staff_key, str(candidate_password)))
        except Exception:
            ok = False
    if not ok:
        raise DomainError("RES_APPROVAL_QUALIFICATION", "二次认证凭证无效", 403)
    return now


