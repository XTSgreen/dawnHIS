"""标本拒收、重采、消耗、处置与取消服务。"""

from __future__ import annotations

from uuid import uuid4

from django.db import IntegrityError, transaction

from ..models import Specimen
from .common import (
    CLINICAL, DIAG_WRITERS, NURSES, TECHNICIANS,
    db_now, emit_domain, error, require_active_order, require_roles, staff_snapshot,
)
from .specimen_common import (
    active_binding_order, assert_specimen_write_access, binding_audit, cas_specimen,
    check_version, lock_specimen, run_specimen_command, specimen_dto,
)


def reject_specimen(
    specimen_id,
    reason_code=None,
    reason_text="",
    expected_version=None,
    actor=None,
    idempotency_key="",
):
    staff = staff_snapshot(actor)
    require_roles(staff, NURSES | TECHNICIANS, code="FORBIDDEN_403")
    params = {
        "specimen_id": str(specimen_id), "reason_code": reason_code,
        "reason_text": str(reason_text or ""),
    }

    def run():
        with transaction.atomic():
            row = lock_specimen(specimen_id)
            assert_specimen_write_access(
                actor, patient_id=row.patient_id, encounter_id=row.encounter_id,
                action="REJECT", object_id=row.pk,
            )
            if row.status != "RECEIVED":
                error("SPEC_ILLEGAL_TRANSITION", "仅 RECEIVED 标本可拒收", 409,
                      {"status": row.status})
            check_version(row, expected_version)
            code_text = str(reason_code or "").strip().upper()
            if not code_text:
                error("SPEC_REJECT_REASON_REQUIRED", "拒收必须填写原因码", 422)
            if len(code_text) > 64:
                error("INVALID_REQUEST_422", "拒收原因码过长", 422)
            now = db_now()
            cas_specimen(
                row, guards={"status": "RECEIVED"}, status="REJECTED",
                reject_reason_code=code_text,
                reject_reason_text=str(reason_text or ""),
            )
            binding_audit(
                row, "REJECT", staff["id"],
                {"reason_code": code_text, "reason_present": bool(reason_text)}, now,
            )
            emit_domain(
                staff=staff, stream_type="specimen", stream_id=row.pk,
                action="SPECIMEN_REJECT", resource_type="specimen", resource_id=row.pk,
                events=[("SpecimenRejected", {
                    "specimen_id": str(row.pk), "reason_code": code_text,
                    "status": row.status, "version": int(row.version),
                })],
                outbox=[("diagnostics.specimen.rejected", {
                    "specimen_id": str(row.pk), "order_id": str(row.order_id),
                    "reason_code": code_text,
                })],
                detail={"specimen_id": str(row.pk), "reason_code": code_text},
            )
            return specimen_dto(row)

    return run_specimen_command(staff, "reject_specimen", params, idempotency_key, run)


def recollect_specimen(
    replaced_specimen_id,
    new_barcode=None,
    reason_code="RECOLLECT",
    item_codes=None,
    actor=None,
    idempotency_key="",
):
    staff = staff_snapshot(actor)
    require_roles(staff, DIAG_WRITERS, code="FORBIDDEN_403")
    params = {
        "replaced_specimen_id": str(replaced_specimen_id), "new_barcode": new_barcode,
        "reason_code": str(reason_code or ""),
    }

    def run():
        with transaction.atomic():
            original = lock_specimen(replaced_specimen_id)
            assert_specimen_write_access(
                actor, patient_id=original.patient_id, encounter_id=original.encounter_id,
                action="RECOLLECT", object_id=original.pk,
            )
            if original.status not in ("REJECTED", "COLLECTED"):
                error("SPEC_ILLEGAL_TRANSITION", "仅 REJECTED/COLLECTED 原标本可重采", 409,
                      {"status": original.status})
            if Specimen.objects.filter(replaced_specimen=original).exists():
                error("SPEC_RECOLLECT_DUP", "原标本已重采，禁止重复提交", 409)
            order = require_active_order(original.order_id)
            if (
                str(order["patient_id"]) != str(original.patient_id)
                or str(order["encounter_id"]) != str(original.encounter_id)
            ):
                error("SPEC_PATIENT_MISMATCH", "原标本绑定与医嘱归属不一致", 409)
            text = str(new_barcode or f"REC-{uuid4().hex[:12].upper()}").strip()
            if not text or len(text) > 128:
                error("INVALID_REQUEST_422", "新条码无效", 422)
            if Specimen.objects.filter(barcode=text).exists():
                error("SPEC_BARCODE_DUP", "标本条码已存在", 409)
            try:
                with transaction.atomic():
                    new_row = Specimen.objects.create(
                        barcode=text,
                        order_id=original.order_id,
                        patient_id=original.patient_id,
                        encounter_id=original.encounter_id,
                        status="APPLIED",
                        replaced_specimen=original,
                        recollect_seq=int(original.recollect_seq or 0) + 1,
                        item_codes=list(item_codes or original.item_codes or []),
                        container_type=original.container_type,
                    )
            except IntegrityError as exc:
                text_err = str(exc).lower()
                if "replaced" in text_err or "unique" in text_err:
                    error("SPEC_RECOLLECT_DUP", "原标本已重采或条码冲突", 409)
                error("SPEC_BARCODE_DUP", "标本条码已存在", 409)
            now = db_now()
            binding_audit(new_row, "RECOLLECT", staff["id"], {
                "replaced_specimen_id": str(original.pk),
                "reason_code": str(reason_code or ""),
            }, now)
            binding_audit(original, "RECOLLECT_LINKED", staff["id"], {
                "new_specimen_id": str(new_row.pk),
                "reason_code": str(reason_code or ""),
            }, now)
            emit_domain(
                staff=staff, stream_type="specimen", stream_id=new_row.pk,
                action="SPECIMEN_RECOLLECT", resource_type="specimen", resource_id=new_row.pk,
                events=[("SpecimenRecollected", {
                    "specimen_id": str(new_row.pk),
                    "replaced_specimen_id": str(original.pk),
                    "order_id": str(new_row.order_id), "status": new_row.status,
                })],
                detail={"specimen_id": str(new_row.pk), "replaced_specimen_id": str(original.pk)},
            )
            return specimen_dto(new_row)

    return run_specimen_command(staff, "recollect_specimen", params, idempotency_key, run)


def consume_specimen(
    specimen_id, expected_version=None, actor=None, idempotency_key=""
):
    staff = staff_snapshot(actor)
    require_roles(staff, NURSES | TECHNICIANS, code="FORBIDDEN_403")
    params = {"specimen_id": str(specimen_id), "expected_version": expected_version}

    def run():
        with transaction.atomic():
            row = lock_specimen(specimen_id)
            assert_specimen_write_access(
                actor, patient_id=row.patient_id, encounter_id=row.encounter_id,
                action="CONSUME", object_id=row.pk,
            )
            if row.status != "RECEIVED":
                error("SPEC_ILLEGAL_TRANSITION", "仅 RECEIVED 标本可消耗", 409,
                      {"status": row.status})
            check_version(row, expected_version)
            cas_specimen(row, guards={"status": "RECEIVED"}, status="CONSUMED")
            binding_audit(row, "CONSUME", staff["id"], {}, db_now())
            emit_domain(
                staff=staff, stream_type="specimen", stream_id=row.pk,
                action="SPECIMEN_CONSUME", resource_type="specimen", resource_id=row.pk,
                events=[("SpecimenConsumed", {
                    "specimen_id": str(row.pk), "status": row.status,
                    "version": int(row.version),
                })],
                detail={"specimen_id": str(row.pk), "status": row.status},
            )
            return specimen_dto(row)

    return run_specimen_command(staff, "consume_specimen", params, idempotency_key, run)


def dispose_specimen(
    specimen_id, expected_version=None, actor=None, idempotency_key=""
):
    staff = staff_snapshot(actor)
    require_roles(staff, NURSES | TECHNICIANS | {"sys_admin"}, code="FORBIDDEN_403")
    params = {"specimen_id": str(specimen_id), "expected_version": expected_version}

    def run():
        with transaction.atomic():
            row = lock_specimen(specimen_id)
            assert_specimen_write_access(
                actor, patient_id=row.patient_id, encounter_id=row.encounter_id,
                action="DISPOSE", object_id=row.pk,
            )
            if row.status != "CONSUMED":
                error("SPEC_ILLEGAL_TRANSITION", "仅 CONSUMED 标本可处置", 409,
                      {"status": row.status})
            check_version(row, expected_version)
            now = db_now()
            cas_specimen(row, guards={"status": "CONSUMED"}, status="DISPOSED", disposed_at=now)
            binding_audit(row, "DISPOSE", staff["id"], {}, now)
            emit_domain(
                staff=staff, stream_type="specimen", stream_id=row.pk,
                action="SPECIMEN_DISPOSE", resource_type="specimen", resource_id=row.pk,
                events=[("SpecimenDisposed", {
                    "specimen_id": str(row.pk), "status": row.status,
                    "version": int(row.version),
                })],
                detail={"specimen_id": str(row.pk), "status": row.status},
            )
            return specimen_dto(row)

    return run_specimen_command(staff, "dispose_specimen", params, idempotency_key, run)


def cancel_specimen(
    specimen_id, reason="", expected_version=None, actor=None, idempotency_key=""
):
    staff = staff_snapshot(actor)
    require_roles(staff, CLINICAL | TECHNICIANS | {"sys_admin"}, code="FORBIDDEN_403")
    params = {"specimen_id": str(specimen_id), "reason": str(reason or "")}

    def run():
        with transaction.atomic():
            row = lock_specimen(specimen_id)
            assert_specimen_write_access(
                actor, patient_id=row.patient_id, encounter_id=row.encounter_id,
                action="CANCEL", object_id=row.pk,
            )
            if row.status not in ("REQUESTED", "APPLIED"):
                error("SPEC_ILLEGAL_TRANSITION", "仅待采集标本可取消", 409,
                      {"status": row.status})
            check_version(row, expected_version)
            cas_specimen(row, guards={"status__in": ("REQUESTED", "APPLIED")}, status="CANCELLED")
            binding_audit(row, "CANCEL", staff["id"], {"reason": str(reason or "")}, db_now())
            emit_domain(
                staff=staff, stream_type="specimen", stream_id=row.pk,
                action="SPECIMEN_CANCEL", resource_type="specimen", resource_id=row.pk,
                events=[("SpecimenCancelled", {
                    "specimen_id": str(row.pk), "status": row.status,
                    "version": int(row.version),
                })],
                detail={"specimen_id": str(row.pk), "status": row.status},
            )
            return specimen_dto(row)

    return run_specimen_command(staff, "cancel_specimen", params, idempotency_key, run)
