"""报告服务公共工具：DTO、快照哈希、FHIR 映射与状态守卫。"""

from __future__ import annotations

from django.db import transaction

from ..models import FhirResourceMap, ImagingReport, LabReport
from .common import canonical_json, digest, error, utc_iso


def lab_report_dto(row: LabReport) -> dict:
    return {
        "report_id": str(row.pk),
        "id": str(row.pk),
        "report_type": "lab",
        "specimen_id": str(row.specimen_id),
        "order_id": str(row.order_id),
        "patient_id": str(row.patient_id),
        "encounter_id": str(row.encounter_id),
        "version": int(row.version),
        "status": row.status,
        "result_json": row.result_json or {},
        "snapshot_hash": row.snapshot_hash,
        "current": bool(row.current),
        "late_after_stop": bool(row.late_after_stop),
        "published_at": utc_iso(row.published_at),
        "verified_by": str(row.verified_by) if row.verified_by else None,
        "verified_at": utc_iso(row.verified_at),
        "released_by": str(row.released_by) if row.released_by else None,
        "rule_version": row.rule_version,
        "created_at": utc_iso(row.created_at),
    }


def imaging_report_dto(row: ImagingReport) -> dict:
    return {
        "report_id": str(row.pk),
        "id": str(row.pk),
        "report_type": "imaging",
        "order_id": str(row.order_id),
        "accession_no": row.accession_no,
        "patient_id": str(row.patient_id),
        "encounter_id": str(row.encounter_id),
        "version": int(row.version),
        "status": row.status,
        "report_json": row.report_json or {},
        "snapshot_hash": row.snapshot_hash,
        "current": bool(row.current),
        "late_after_stop": bool(row.late_after_stop),
        "published_at": utc_iso(row.published_at),
        "verified_by": str(row.verified_by) if row.verified_by else None,
        "verified_at": utc_iso(row.verified_at),
        "released_by": str(row.released_by) if row.released_by else None,
        "rule_version": row.rule_version,
        "created_at": utc_iso(row.created_at),
    }


def snapshot_hash(*, content, version: int, owner_key: str) -> str:
    return digest(
        {"content": content, "version": int(version), "owner_key": str(owner_key)},
        purpose="diag-report-snapshot",
    )


def ensure_fhir_map(
    *, resource_type: str, resource_id: str, local_type: str, local_id,
    patient_id, encounter_id, tenant_id: str = "default",
) -> None:
    FhirResourceMap.objects.get_or_create(
        resource_type=resource_type,
        resource_id=str(resource_id),
        defaults={
            "local_type": local_type,
            "local_id": local_id,
            "patient_id": patient_id,
            "encounter_id": encounter_id,
            "tenant_id": tenant_id or "default",
        },
    )


def check_expected_version(version: int, expected_version):
    if expected_version is None:
        return
    if type(expected_version) is not int or expected_version < 0:
        error("INVALID_REQUEST_422", "expected_version 无效", 422)
    if int(version) != int(expected_version):
        error("VERSION_STALE_409", "报告版本已变化", 409)


def ensure_releaseable(row, *, report_status: str) -> None:
    if report_status == "LATE_AFTER_STOP" or bool(row.late_after_stop):
        error("DIAG_ILLEGAL_TRANSITION", "停嘱后迟到报告禁止发布为有效报告", 409,
              {"late_after_stop": True})
    if row.status != "VERIFIED":
        error("DIAG_ILLEGAL_TRANSITION", "仅已核验报告可发布", 409,
              {"status": row.status})
    if row.status == "QUARANTINED":
        error("DIAG_QUARANTINED", "隔离报告禁止发布", 423)


def flip_previous_current(model, rows, target_pk) -> None:
    for row in rows:
        if row.pk != target_pk and row.current:
            model.objects.filter(pk=row.pk, current=True).update(current=False)
