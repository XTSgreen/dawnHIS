"""科研导出列表与单条产物清理辅助。"""

from __future__ import annotations

import os

from django.conf import settings
from django.db.models import F, Q

from dawn_his.exceptions import DomainError

from ..models import ExportArtifact, ExportRequest
from .common import (
    GLOBAL_RESEARCH_ROLES, actor_id, audit, can_access_export, now_utc, require_export_read,
    research_actor_role, require_purge_admin, uuid_or_none,
)
from .export_dto import _export_dto


def _require_export_read(actor):
    return require_export_read(actor)


def list_exports(actor=None, tenant_id=None, status=None, cohort_id=None, **kwargs):
    _require_export_read(actor)
    qs = ExportRequest.objects.all()
    if tenant_id:
        qs = qs.filter(tenant_id=str(tenant_id))
    if status:
        qs = qs.filter(status=str(status).upper())
    if cohort_id:
        key = uuid_or_none(cohort_id)
        qs = qs.filter(cohort_id=key) if key else qs.none()
    if actor is not None and research_actor_role(actor) not in GLOBAL_RESEARCH_ROLES:
        uid = actor_id(actor)
        qs = qs.filter(Q(applicant_id=uid) | Q(cohort__owner_id=uid))
    rows = [_export_dto(row) for row in qs.distinct().order_by("-created_at")]
    return {"items": rows, "count": len(rows), "exports": rows}


def get_export_for_actor(export_id=None, *, actor=None, **kwargs):
    _require_export_read(actor)
    key = uuid_or_none(export_id)
    row = ExportRequest.objects.filter(pk=key).first() if key else None
    if row is None:
        raise DomainError("NOT_FOUND", "导出申请不存在", 404)
    if not can_access_export(actor, row):
        raise DomainError("RES_SCOPE_DENIED", "无权访问他人导出申请", 403)
    return _export_dto(row)


def purge_export(export_id=None, *, actor=None, **kwargs):
    require_purge_admin(actor)
    key = uuid_or_none(export_id)
    export = ExportRequest.objects.filter(pk=key).first() if key else None
    if export is None:
        raise DomainError("NOT_FOUND", "导出申请不存在", 404)
    now = now_utc()
    artifact = ExportArtifact.objects.filter(export=export).first()
    if artifact is not None:
        ref = artifact.storage_ref
        if ref and os.path.exists(ref):
            try:
                os.remove(ref)
            except OSError as exc:
                raise DomainError("RES_EXPORT_PURGE_FAILED", "导出文件清理失败", 500) from exc
        if artifact.purged_at is None:
            ExportArtifact.objects.filter(pk=artifact.pk).update(
                storage_ref=None, purged_at=now, version=F("version") + 1,
            )
    ExportRequest.objects.filter(pk=export.pk).exclude(status="PURGED").update(
        status="PURGED", version=F("version") + 1, updated_at=now,
    )
    audit(actor, "RESEARCH_EXPORT_PURGE", "export_artifact",
          artifact.pk if artifact else export.pk,
          detail={"export_id": str(export.pk),
                  "sha256_preserved": artifact.sha256 if artifact else ""},
          purpose="RESEARCH")
    return {"export_id": str(export.pk), "status": "PURGED",
            "artifact_id": str(artifact.pk) if artifact else None,
            "sha256": artifact.sha256 if artifact else None, "purged_at": now.isoformat()}
