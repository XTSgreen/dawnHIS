"""影像报告版本化服务：建草稿、核验、发布、修订。"""

from __future__ import annotations

from django.db import transaction

from apps.kernel import facade as kernel
from apps.orders_med import facade as orders

from ..models import ImagingReport, StopPropagation
from .common import (
    DIAG_WRITERS, db_now, digest, emit_domain, error, require_order_by_id,
    require_roles, run_idempotent, staff_snapshot, uuid_value,
)
from .reports_common import (
    check_expected_version, ensure_fhir_map, ensure_releaseable, flip_previous_current,
    imaging_report_dto, snapshot_hash,
)


def _run(staff, action, params, key, fn):
    return run_idempotent(
        "diag:" + digest([action, staff["id"], str(key)], purpose="diag-receipt")[:56],
        digest([action, params], purpose="diag-request"),
        fn,
    )


def _ensure_imaging_map(row):
    for resource_type in ("DiagnosticReport", "ImagingStudy"):
        ensure_fhir_map(
            resource_type=resource_type, resource_id=str(row.pk),
            local_type="imaging_report", local_id=row.pk,
            patient_id=row.patient_id, encounter_id=row.encounter_id,
        )


def create_imaging_report(
    order_id,
    accession_no,
    report_json,
    actor=None,
    idempotency_key="",
    late_after_stop=False,
    source_message_id=None,
    rule_version="",
    status=None,
):
    staff = staff_snapshot(actor)
    require_roles(staff, DIAG_WRITERS | {"sys_admin"}, code="FORBIDDEN_403")
    params = {"order_id": str(order_id), "accession_no": str(accession_no),
              "report_json": report_json, "late_after_stop": bool(late_after_stop)}

    def run():
        with transaction.atomic():
            order = require_order_by_id(order_id)
            acc = str(accession_no or "").strip()
            if not acc:
                error("EXT_BARCODE_MISMATCH", "影像 accession_no 不能为空", 409)
            related_ids = sorted(ImagingReport.objects.filter(order_id=order["order_id"]).values_list("pk", flat=True))
            locked = kernel.lock_rows(ImagingReport, related_ids) if related_ids else []
            next_ver = max([int(r.version) for r in locked] or [0]) + 1
            final_status = "LATE_AFTER_STOP" if late_after_stop else (status or "DRAFT")
            if final_status not in ("DRAFT", "PRELIMINARY", "LATE_AFTER_STOP"):
                error("INVALID_REQUEST_422", "影像报告初始状态非法", 422)
            content = report_json if isinstance(report_json, dict) else {}
            now = db_now()
            row = ImagingReport.objects.create(
                order_id=order["order_id"],
                accession_no=acc,
                patient_id=order["patient_id"],
                encounter_id=order["encounter_id"],
                version=next_ver,
                status=final_status,
                report_json=content,
                snapshot_hash=snapshot_hash(
                    content=content, version=next_ver, owner_key=str(order["order_id"]),
                ),
                current=False,
                late_after_stop=bool(late_after_stop),
                source_message_id=source_message_id,
                rule_version=str(rule_version or ""),
                updated_at=now,
            )
            _ensure_imaging_map(row)
            emit_domain(
                staff=staff, stream_type="imaging_report", stream_id=row.pk,
                action="IMAGING_REPORT_DRAFT", resource_type="imaging_report", resource_id=row.pk,
                events=[("ReportDraftCreated", {
                    "report_id": str(row.pk), "report_type": "imaging",
                    "order_id": str(row.order_id), "version": next_ver, "status": row.status,
                })],
                detail={"report_id": str(row.pk), "version": next_ver, "status": row.status},
            )
            return imaging_report_dto(row)

    return _run(staff, "create_imaging_report", params, idempotency_key, run)


def verify_imaging_report(
    report_id, expected_version=None, actor=None, idempotency_key="", opinion=""
):
    staff = staff_snapshot(actor)
    require_roles(staff, DIAG_WRITERS | {"sys_admin"}, code="FORBIDDEN_403")
    params = {"report_id": str(report_id), "expected_version": expected_version}

    def run():
        with transaction.atomic():
            key = uuid_value(report_id, code="REPORT_NOT_FOUND_404", status=404)
            if not ImagingReport.objects.filter(pk=key).exists():
                error("REPORT_NOT_FOUND_404", "影像报告不存在", 404)
            row = kernel.lock_one(ImagingReport, key)
            if row.status not in ("DRAFT", "PRELIMINARY"):
                error("DIAG_ILLEGAL_TRANSITION", "仅草稿/初步影像报告可核验", 409,
                      {"status": row.status})
            if row.late_after_stop:
                error("DIAG_ILLEGAL_TRANSITION", "迟到影像报告禁止核验发布", 409)
            check_expected_version(row.version, expected_version)
            now = db_now()
            updated = ImagingReport.objects.filter(
                pk=row.pk, version=row.version, status=row.status
            ).update(status="VERIFIED", verified_by=uuid_value(staff["id"]),
                     verified_at=now, updated_at=now)
            if updated != 1:
                error("VERSION_STALE_409", "影像报告状态已变化", 409)
            row.status, row.verified_by, row.verified_at = "VERIFIED", uuid_value(staff["id"]), now
            emit_domain(
                staff=staff, stream_type="imaging_report", stream_id=row.pk,
                action="IMAGING_REPORT_VERIFY", resource_type="imaging_report", resource_id=row.pk,
                events=[("ReportVerified", {
                    "report_id": str(row.pk), "version": int(row.version), "status": row.status,
                })],
                detail={"report_id": str(row.pk), "version": int(row.version)},
            )
            return imaging_report_dto(row)

    return _run(staff, "verify_imaging_report", params, idempotency_key, run)


def _imaging_stop_in_flight(order_id) -> bool:
    order = orders.get_order_for_diagnostics(order_id)
    if order and (order.get("is_stopped") or order.get("status") == "DISCONTINUED"):
        return True
    return StopPropagation.objects.filter(
        order_id=order_id, channel="PACS", status__in=("PENDING", "SENT", "ACKED")
    ).exists()


def release_imaging_report(
    report_id, expected_version=None, actor=None, idempotency_key=""
):
    staff = staff_snapshot(actor)
    require_roles(staff, DIAG_WRITERS | {"sys_admin"}, code="FORBIDDEN_403")
    params = {"report_id": str(report_id), "expected_version": expected_version}

    def run():
        with transaction.atomic():
            key = uuid_value(report_id, code="REPORT_NOT_FOUND_404", status=404)
            pre = ImagingReport.objects.filter(pk=key).first()
            if pre is None:
                error("REPORT_NOT_FOUND_404", "影像报告不存在", 404)
            related_ids = sorted(set(
                list(ImagingReport.objects.filter(order_id=pre.order_id).values_list("pk", flat=True))
                + [key]
            ))
            locked = {r.pk: r for r in kernel.lock_rows(ImagingReport, related_ids)}
            row = locked[key]
            if row.current and row.status == "RELEASED":
                return imaging_report_dto(row)
            ensure_releaseable(row, report_status=row.status)
            check_expected_version(row.version, expected_version)
            if _imaging_stop_in_flight(row.order_id):
                error("DIAG_ILLEGAL_TRANSITION", "医嘱已停嘱或在途停嘱，禁止发布有效影像报告", 409,
                      {"late_after_stop": True})
            now = db_now()
            flip_previous_current(ImagingReport, list(locked.values()), row.pk)
            updated = ImagingReport.objects.filter(
                pk=row.pk, version=row.version, status=row.status
            ).update(status="RELEASED", current=True, published_at=now,
                     released_by=uuid_value(staff["id"]), updated_at=now)
            if updated != 1:
                error("VERSION_STALE_409", "影像报告发布冲突", 409)
            row.status, row.current, row.published_at = "RELEASED", True, now
            row.released_by = uuid_value(staff["id"])
            _ensure_imaging_map(row)
            emit_domain(
                staff=staff, stream_type="imaging_report", stream_id=row.pk,
                action="IMAGING_REPORT_RELEASE", resource_type="imaging_report", resource_id=row.pk,
                events=[("ReportReleased", {
                    "report_id": str(row.pk), "version": int(row.version),
                    "order_id": str(row.order_id), "patient_id": str(row.patient_id),
                })],
                outbox=[("diagnostics.report.released", {
                    "report_id": str(row.pk), "report_type": "imaging",
                    "order_id": str(row.order_id), "version": int(row.version),
                })],
                detail={"report_id": str(row.pk), "version": int(row.version)},
            )
            return imaging_report_dto(row)

    return _run(staff, "release_imaging_report", params, idempotency_key, run)


def amend_imaging_report(
    report_id, report_json=None, change_reason="", actor=None, idempotency_key=""
):
    staff = staff_snapshot(actor)
    require_roles(staff, DIAG_WRITERS | {"sys_admin"}, code="FORBIDDEN_403")
    params = {"report_id": str(report_id), "report_json": report_json,
              "change_reason": str(change_reason or "")}

    def run():
        with transaction.atomic():
            key = uuid_value(report_id, code="REPORT_NOT_FOUND_404", status=404)
            pre = ImagingReport.objects.filter(pk=key).first()
            if pre is None:
                error("REPORT_NOT_FOUND_404", "影像报告不存在", 404)
            related_ids = sorted(ImagingReport.objects.filter(order_id=pre.order_id).values_list("pk", flat=True))
            locked = list(kernel.lock_rows(ImagingReport, related_ids))
            base = next((r for r in locked if r.pk == key), None)
            if base is None:
                error("REPORT_NOT_FOUND_404", "影像报告不存在", 404)
            if base.status != "RELEASED" or not base.current:
                error("DIAG_ILLEGAL_TRANSITION", "仅当前已发布影像报告可修订", 409,
                      {"status": base.status})
            next_ver = max(int(r.version) for r in locked) + 1
            content = report_json if report_json is not None else (base.report_json or {})
            if not isinstance(content, dict):
                error("INVALID_REQUEST_422", "report_json 必须为 object", 422)
            now = db_now()
            row = ImagingReport.objects.create(
                order_id=base.order_id,
                accession_no=base.accession_no,
                patient_id=base.patient_id,
                encounter_id=base.encounter_id,
                version=next_ver,
                status="DRAFT",
                report_json=content,
                snapshot_hash=snapshot_hash(
                    content=content, version=next_ver, owner_key=str(base.order_id),
                ),
                current=False,
                late_after_stop=False,
                source_message_id=base.source_message_id,
                rule_version=base.rule_version,
                updated_at=now,
            )
            _ensure_imaging_map(row)
            emit_domain(
                staff=staff, stream_type="imaging_report", stream_id=row.pk,
                action="IMAGING_REPORT_AMEND", resource_type="imaging_report", resource_id=row.pk,
                events=[("ReportAmended", {
                    "report_id": str(row.pk), "previous_report_id": str(base.pk),
                    "version": next_ver,
                })],
                detail={"report_id": str(row.pk), "previous_report_id": str(base.pk),
                        "version": next_ver},
            )
            return imaging_report_dto(row)

    return _run(staff, "amend_imaging_report", params, idempotency_key, run)


def get_imaging_report(report_id, actor=None) -> dict:
    key = uuid_value(report_id, code="REPORT_NOT_FOUND_404", status=404)
    row = ImagingReport.objects.filter(pk=key).first()
    if row is None:
        error("REPORT_NOT_FOUND_404", "影像报告不存在", 404)
    return imaging_report_dto(row)
