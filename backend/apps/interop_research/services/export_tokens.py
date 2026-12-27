"""科研导出下载令牌的受控签发与原申请人复用。"""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from uuid import uuid4

from django.db import transaction

from dawn_his.exceptions import DomainError

from ..models import ExportRequest, ExportToken
from .common import (
    GLOBAL_RESEARCH_ROLES, actor_id, audit, now_utc, policy_snapshot,
    require_export_read, research_actor_role, utc_iso, uuid_or_none,
)
from .export_policy import _current_policy_version, _fields_digest


def _authorize(actor, export):
    if actor is None:
        raise DomainError("AUTH_REQUIRED", "需要有效身份", 401)
    require_export_read(actor)
    if research_actor_role(actor) in GLOBAL_RESEARCH_ROLES:
        return
    if str(export.applicant_id) != actor_id(actor):
        raise DomainError("RES_SCOPE_DENIED", "仅原申请人可取得下载令牌", 403)


def _token_result(export, token_obj, plain: str, *, rotated: bool) -> dict:
    expires = utc_iso(token_obj.expires_at)
    return {
        "export_id": str(export.pk), "token": plain, "download_token": plain,
        "token_type": "Bearer", "expires_at": expires, "token_expires_at": expires,
        "fields_digest": token_obj.fields_digest, "rotated": bool(rotated),
    }


def issue_download_token(export_id=None, *, actor=None, reuse_token=None, **kwargs):
    key = uuid_or_none(export_id)
    export = ExportRequest.objects.filter(pk=key).first() if key else None
    if export is None:
        raise DomainError("NOT_FOUND", "导出申请不存在", 404)
    _authorize(actor, export)
    if export.approvals.filter(decision="APPROVE", approval_seq=1).count() < 1 or \
            export.approvals.filter(decision="APPROVE", approval_seq=2).count() < 1:
        raise DomainError("RES_EXPORT_STATE_INVALID", "未完成双人审批", 409)
    if export.status not in ("APPROVED", "EXECUTING", "READY"):
        raise DomainError("RES_EXPORT_STATE_INVALID", "当前导出状态不可签发下载令牌", 409,
                          {"status": export.status})
    now = now_utc()
    with transaction.atomic():
        locked = ExportRequest.objects.select_for_update().filter(pk=export.pk).first()
        token_obj = ExportToken.objects.select_for_update().filter(export=locked).first()
        if token_obj is not None and token_obj.consumed_at is not None:
            raise DomainError("RES_EXPORT_TOKEN_INVALID", "下载令牌已消费，不可重复签发", 410)
        if reuse_token and token_obj is not None:
            provided_hash = hashlib.sha256(str(reuse_token).encode()).hexdigest()
            if provided_hash == token_obj.token_hash and token_obj.expires_at > now:
                return _token_result(locked, token_obj, str(reuse_token), rotated=False)
        if str(locked.deident_policy_version) != _current_policy_version():
            raise DomainError("RES_EXPORT_POLICY_MISMATCH", "去标识化策略版本已失效", 409)
        snap = policy_snapshot(locked.tenant_id)
        plain = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(plain.encode()).hexdigest()
        expires = now + timedelta(hours=24)
        rotated = token_obj is not None
        if token_obj is None:
            token_obj = ExportToken.objects.create(
                export=locked, token_hash=token_hash, fields_digest=_fields_digest(locked.fields),
                policy_version=str(snap.get("policy_version") or ""), nonce=uuid4(),
                expires_at=expires, version=0,
            )
        else:
            ExportToken.objects.filter(pk=token_obj.pk).update(
                token_hash=token_hash, fields_digest=_fields_digest(locked.fields),
                policy_version=str(snap.get("policy_version") or ""), expires_at=expires,
                version=int(token_obj.version) + 1,
            )
            token_obj.refresh_from_db()
    audit(actor, "RESEARCH_EXPORT_TOKEN_ISSUE", "export_token", token_obj.pk,
          detail={"export_id": str(locked.pk), "rotated": rotated}, purpose="RESEARCH")
    return _token_result(locked, token_obj, plain, rotated=rotated)
