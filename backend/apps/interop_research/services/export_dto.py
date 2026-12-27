"""科研导出 DTO 序列化与查询。"""

from __future__ import annotations

from dawn_his.exceptions import DomainError

from ..models import ExportRequest
from .common import can_access_export, require_export_read, utc_iso, uuid_or_none

def _export_dto(export):
    return {
        "id": str(export.pk), "export_id": str(export.pk),
        "tenant_id": export.tenant_id, "cohort_id": str(export.cohort_id),
        "cohort_version_id": str(export.cohort_version_id),
        "applicant_id": str(export.applicant_id), "purpose": export.purpose,
        "legal_basis": export.legal_basis, "fields": list(export.fields or []),
        "format": export.format, "deident_policy_version": export.deident_policy_version,
        "status": export.status, "idempotency_key": export.idempotency_key,
        "request_digest": export.request_digest, "version": int(export.version),
        "created_at": utc_iso(export.created_at), "updated_at": utc_iso(export.updated_at),
        "approvals": [
            {"id": str(a.pk), "approver_id": str(a.approver_id),
             "approval_seq": int(a.approval_seq), "decision": a.decision,
             "approver_role": a.approver_role, "reauth_at": utc_iso(a.reauth_at),
             "reason": a.reason, "created_at": utc_iso(a.created_at)}
            for a in export.approvals.order_by("approval_seq")
        ],
    }


def _artifact_dto(artifact):
    return {
        "artifact_id": str(artifact.pk), "export_id": str(artifact.export_id),
        "sha256": artifact.sha256, "row_count": int(artifact.row_count),
        "suppressed_cells": int(artifact.suppressed_cells),
        "policy_version": artifact.policy_version,
        "expires_at": utc_iso(artifact.expires_at),
        "purged_at": utc_iso(artifact.purged_at), "version": int(artifact.version),
        "status": "PURGED" if artifact.purged_at else "READY",
    }


def get_export(export_id=None, *, actor=None, **kwargs):
    key = uuid_or_none(export_id)
    export = ExportRequest.objects.filter(pk=key).first() if key else None
    if export is None:
        raise DomainError("NOT_FOUND", "导出申请不存在", 404)
    if actor is not None:
        require_export_read(actor)
        if not can_access_export(actor, export):
            raise DomainError("RES_SCOPE_DENIED", "无权访问他人导出申请", 403)
    return _export_dto(export)
