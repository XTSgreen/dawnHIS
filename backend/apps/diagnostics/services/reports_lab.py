"""检验报告版本化服务：建草稿、核验、发布、修订。"""

from __future__ import annotations

from django.db import transaction
from django.db.models import Max

from apps.kernel import facade as kernel
from apps.orders_med import facade as orders

from ..models import LabReport, Specimen, StopPropagation
from .common import (
    DIAG_WRITERS, PHYSICIANS, TECHNICIANS,
    db_now, digest, emit_domain, error, require_roles, run_idempotent,
    staff_snapshot, uuid_value,
)
from .critical_flow import auto_handle_report_criticals
from .reports_common import (
    check_expected_version, ensure_fhir_map, ensure_releaseable, flip_previous_current,
    lab_report_dto, snapshot_hash,
)


def _run(staff, action, params, key, fn):
    return run_idempotent(
        "diag:" + digest([action, staff["id"], str(key)], purpose="diag-receipt")[:56],
        digest([action, params], purpose="diag-request"),
        fn,
    )


def _lock_specimen(specimen_id):
    key = uuid_value(specimen_id, code="SPEC_NOT_FOUND", status=404)
    if not Specimen.objects.filter(pk=key).exists():
        error("SPEC_NOT_FOUND", "标本不存在", 404)
    return kernel.lock_one(Specimen, key)


def create_lab_report(
    specimen_id,
    result_json,
    actor=None,
    idempotency_key="",
    late_after_stop=False,
    source_message_id=None,
    rule_version="",
    status=None,
):
    staff = staff_snapshot(actor)
    require_roles(staff, DIAG_WRITERS | {"sys_admin"}, code="FORBIDDEN_403")
    params = {"specimen_id": str(specimen_id), "result_json": result_json,
              "late_after_stop": bool(late_after_stop)}

    def run():
        with transaction.atomic():
            specimen = _lock_specimen(specimen_id)
            report_ids = sorted(LabReport.objects.filter(specimen=specimen).values_list("pk", flat=True))
            locked = kernel.lock_rows(LabReport, report_ids) if report_ids else []
            next_ver = max([int(r.version) for r in locked] or [0]) + 1
            now = db_now()
            final_status = "LATE_AFTER_STOP" if late_after_stop else (status or "DRAFT")
            if final_status not in ("DRAFT", "PRELIMINARY", "LATE_AFTER_STOP"):
                error("INVALID_REQUEST_422", "报告初始状态非法", 422)
            content = result_json if isinstance(result_json, dict) else {}
            row = LabReport.objects.create(
                specimen=specimen,
                order_id=specimen.order_id,
                patient_id=specimen.patient_id,
                encounter_id=specimen.encounter_id,
                version=next_ver,
                status=final_status,
                result_json=content,
                snapshot_hash=snapshot_hash(
                    content=content, version=next_ver, owner_key=str(specimen.pk),
                ),
                current=False,
                late_after_stop=bool(late_after_stop),
                source_message_id=source_message_id,
                rule_version=str(rule_version or ""),
                updated_at=now,
            )
            ensure_fhir_map(
                resource_type="DiagnosticReport", resource_id=str(row.pk),
                local_type="lab_report", local_id=row.pk,
                patient_id=row.patient_id, encounter_id=row.encounter_id,
            )
            emit_domain(
                staff=staff, stream_type="lab_report", stream_id=row.pk,
                action="LAB_REPORT_DRAFT", resource_type="lab_report", resource_id=row.pk,
                events=[("ReportDraftCreated", {
                    "report_id": str(row.pk), "report_type": "lab",
                    "specimen_id": str(specimen.pk), "version": next_ver,
                    "status": row.status,
                })],
                detail={"report_id": str(row.pk), "version": next_ver, "status": row.status},
            )
            return lab_report_dto(row)

    return _run(staff, "create_lab_report", params, idempotency_key, run)


def verify_lab_report(
    report_id, expected_version=None, actor=None, idempotency_key="", opinion=""
):
    staff = staff_snapshot(actor)
    require_roles(staff, DIAG_WRITERS | {"sys_admin"}, code="FORBIDDEN_403")
    params = {"report_id": str(report_id), "expected_version": expected_version}

    def run():
        with transaction.atomic():
            key = uuid_value(report_id, code="REPORT_NOT_FOUND_404", status=404)
            if not LabReport.objects.filter(pk=key).exists():
                error("REPORT_NOT_FOUND_404", "检验报告不存在", 404)
            row = kernel.lock_one(LabReport, key)
            if row.status not in ("DRAFT", "PRELIMINARY"):
                error("DIAG_ILLEGAL_TRANSITION", "仅草稿/初步报告可核验", 409,
                      {"status": row.status})
            if row.late_after_stop:
                error("DIAG_ILLEGAL_TRANSITION", "迟到报告禁止核验发布", 409)
            check_expected_version(row.version, expected_version)
            now = db_now()
            updated = LabReport.objects.filter(
                pk=row.pk, version=row.version, status=row.status
            ).update(status="VERIFIED", verified_by=uuid_value(staff["id"]),
                     verified_at=now, updated_at=now)
            if updated != 1:
                error("VERSION_STALE_409", "报告状态已变化", 409)
            row.status, row.verified_by, row.verified_at = "VERIFIED", uuid_value(staff["id"]), now
            emit_domain(
                staff=staff, stream_type="lab_report", stream_id=row.pk,
                action="LAB_REPORT_VERIFY", resource_type="lab_report", resource_id=row.pk,
                events=[("ReportVerified", {
                    "report_id": str(row.pk), "version": int(row.version),
                    "status": row.status,
                })],
                detail={"report_id": str(row.pk), "version": int(row.version)},
            )
            return lab_report_dto(row)

    return _run(staff, "verify_lab_report", params, idempotency_key, run)


def _order_stop_in_flight(order_id, channel="LIS") -> bool:
    order = orders.get_order_for_diagnostics(order_id)
    if order and (order.get("is_stopped") or order.get("status") == "DISCONTINUED"):
        return True
    return StopPropagation.objects.filter(
        order_id=order_id, status__in=("PENDING", "SENT", "ACKED")
    ).exists()


def release_lab_report(
    report_id, expected_version=None, actor=None, idempotency_key=""
):
    staff = staff_snapshot(actor)
    require_roles(staff, DIAG_WRITERS | {"sys_admin"}, code="FORBIDDEN_403")
    params = {"report_id": str(report_id), "expected_version": expected_version}

    def run():
        with transaction.atomic():
            key = uuid_value(report_id, code="REPORT_NOT_FOUND_404", status=404)
            pre = LabReport.objects.filter(pk=key).first()
            if pre is None:
                error("REPORT_NOT_FOUND_404", "检验报告不存在", 404)
            _lock_specimen(pre.specimen_id)
            related_ids = sorted(set(
                list(LabReport.objects.filter(specimen_id=pre.specimen_id).values_list("pk", flat=True))
                + [key]
            ))
            locked = {r.pk: r for r in kernel.lock_rows(LabReport, related_ids)}
            row = locked[key]
            if row.current and row.status == "RELEASED":
                return lab_report_dto(row)
            ensure_releaseable(row, report_status=row.status)
            check_expected_version(row.version, expected_version)
            if _order_stop_in_flight(row.order_id, "LIS"):
                error("DIAG_ILLEGAL_TRANSITION", "医嘱已停嘱或在途停嘱，禁止发布有效报告", 409,
                      {"late_after_stop": True})
            now = db_now()
            flip_previous_current(LabReport, list(locked.values()), row.pk)
            updated = LabReport.objects.filter(
                pk=row.pk, version=row.version, status=row.status
            ).update(status="RELEASED", current=True, published_at=now,
                     released_by=uuid_value(staff["id"]), updated_at=now)
            if updated != 1:
                error("VERSION_STALE_409", "报告发布冲突", 409)
            row.status, row.current, row.published_at = "RELEASED", True, now
            row.released_by = uuid_value(staff["id"])
            ensure_fhir_map(
                resource_type="DiagnosticReport", resource_id=str(row.pk),
                local_type="lab_report", local_id=row.pk,
                patient_id=row.patient_id, encounter_id=row.encounter_id,
            )
            auto_deliveries = auto_handle_report_criticals(row, staff=staff)
            events = [("ReportReleased", {
                "report_id": str(row.pk), "version": int(row.version),
                "specimen_id": str(row.specimen_id),
                "patient_id": str(row.patient_id),
            })]
            outbox = [("diagnostics.report.released", {
                "report_id": str(row.pk), "report_type": "lab",
                "order_id": str(row.order_id), "specimen_id": str(row.specimen_id),
                "version": int(row.version),
            })]
            for delivery, attempt in auto_deliveries:
                events.extend([
                    ("CriticalValueIdentified", {
                        "report_id": str(row.pk), "report_version": int(row.version),
                        "delivery_id": str(delivery.pk), "item_code": delivery.item_code,
                        "target_doctor_id": str(delivery.target_doctor_id or ""),
                    }),
                    ("CriticalValueDelivered", {
                        "delivery_id": str(delivery.pk), "attempt_id": str(attempt.pk),
                        "channel": attempt.channel, "status": delivery.status,
                        "target_doctor_id": str(delivery.target_doctor_id or ""),
                    }),
                ])
                outbox.append(("diagnostics.critical.deliver", {
                    "delivery_id": str(delivery.pk),
                    "target_doctor_id": str(delivery.target_doctor_id or ""),
                    "channel": attempt.channel, "ack_ref": attempt.ack_ref,
                    "report_id": str(row.pk), "report_version": int(row.version),
                }))
            emit_domain(
                staff=staff, stream_type="lab_report", stream_id=row.pk,
                action="LAB_REPORT_RELEASE", resource_type="lab_report", resource_id=row.pk,
                events=events, outbox=outbox,
                detail={"report_id": str(row.pk), "version": int(row.version),
                        "critical_deliveries": len(auto_deliveries)},
            )
            return lab_report_dto(row)

    return _run(staff, "release_lab_report", params, idempotency_key, run)


def amend_lab_report(
    report_id, result_json=None, change_reason="", actor=None, idempotency_key=""
):
    staff = staff_snapshot(actor)
    require_roles(staff, DIAG_WRITERS | {"sys_admin"}, code="FORBIDDEN_403")
    params = {"report_id": str(report_id), "result_json": result_json,
              "change_reason": str(change_reason or "")}

    def run():
        with transaction.atomic():
            key = uuid_value(report_id, code="REPORT_NOT_FOUND_404", status=404)
            pre = LabReport.objects.filter(pk=key).first()
            if pre is None:
                error("REPORT_NOT_FOUND_404", "检验报告不存在", 404)
            specimen = _lock_specimen(pre.specimen_id)
            related_ids = sorted(LabReport.objects.filter(specimen=specimen).values_list("pk", flat=True))
            locked = list(kernel.lock_rows(LabReport, related_ids))
            base = next((r for r in locked if r.pk == key), None)
            if base is None:
                error("REPORT_NOT_FOUND_404", "检验报告不存在", 404)
            if base.status not in ("RELEASED", "VERIFIED") or not base.current and base.status == "RELEASED":
                if base.status != "RELEASED":
                    error("DIAG_ILLEGAL_TRANSITION", "仅已发布报告可修订", 409,
                          {"status": base.status})
                error("DIAG_ILLEGAL_TRANSITION", "仅当前发布版本可修订", 409)
            if not base.current:
                error("DIAG_ILLEGAL_TRANSITION", "仅当前发布版可修订", 409)
            next_ver = max(int(r.version) for r in locked) + 1
            content = result_json if result_json is not None else (base.result_json or {})
            if not isinstance(content, dict):
                error("INVALID_REQUEST_422", "result_json 必须为 object", 422)
            now = db_now()
            row = LabReport.objects.create(
                specimen=specimen,
                order_id=base.order_id,
                patient_id=base.patient_id,
                encounter_id=base.encounter_id,
                version=next_ver,
                status="DRAFT",
                result_json=content,
                snapshot_hash=snapshot_hash(
                    content=content, version=next_ver, owner_key=str(specimen.pk),
                ),
                current=False,
                late_after_stop=False,
                source_message_id=getattr(base, "source_message_id", None),
                rule_version=base.rule_version,
                updated_at=now,
            )
            ensure_fhir_map(
                resource_type="DiagnosticReport", resource_id=str(row.pk),
                local_type="lab_report", local_id=row.pk,
                patient_id=row.patient_id, encounter_id=row.encounter_id,
            )
            emit_domain(
                staff=staff, stream_type="lab_report", stream_id=row.pk,
                action="LAB_REPORT_AMEND", resource_type="lab_report", resource_id=row.pk,
                events=[("ReportAmended", {
                    "report_id": str(row.pk), "previous_report_id": str(base.pk),
                    "version": next_ver, "change_reason": str(change_reason or "")[:20],
                })],
                detail={"report_id": str(row.pk), "previous_report_id": str(base.pk),
                        "version": next_ver},
            )
            return lab_report_dto(row)

    return _run(staff, "amend_lab_report", params, idempotency_key, run)


def get_lab_report(report_id, actor=None) -> dict:
    key = uuid_value(report_id, code="REPORT_NOT_FOUND_404", status=404)
    row = LabReport.objects.filter(pk=key).first()
    if row is None:
        error("REPORT_NOT_FOUND_404", "检验报告不存在", 404)
    return lab_report_dto(row)
