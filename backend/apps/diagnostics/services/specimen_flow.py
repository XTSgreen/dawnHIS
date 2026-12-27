"""标本申请、采集、交接与签收服务。"""

from __future__ import annotations

from uuid import uuid4

from django.db import IntegrityError, transaction

from ..models import Specimen, SpecimenHandover
from .common import (
    CLINICAL, DIAG_WRITERS, NURSES, PHYSICIANS, TECHNICIANS,
    db_now, emit_domain, encounter_dto, error, patient_min, require_active_order,
    require_order_by_id, require_roles, staff_snapshot, uuid_value,
)
from .specimen_common import (
    active_binding_order, assert_specimen_write_access, binding_audit, cas_specimen,
    check_version, lock_specimen, run_specimen_command, specimen_dto,
)


def apply_specimen(
    order_id,
    patient_id=None,
    encounter_id=None,
    item_codes=None,
    barcode=None,
    container_type="",
    actor=None,
    idempotency_key="",
):
    staff = staff_snapshot(actor)
    require_roles(staff, DIAG_WRITERS | {"sys_admin"}, code="FORBIDDEN_403")
    patient_id = None if patient_id is None or (isinstance(patient_id, str) and not patient_id.strip()) else patient_id
    encounter_id = None if encounter_id is None or (isinstance(encounter_id, str) and not encounter_id.strip()) else encounter_id
    params = {
        "order_id": str(order_id), "patient_id": str(patient_id or ""),
        "encounter_id": str(encounter_id or ""), "item_codes": list(item_codes or []),
        "barcode": barcode, "container_type": container_type,
    }

    def run():
        with transaction.atomic():
            order = require_active_order(order_id)
            if patient_id is not None and str(patient_id) != str(order["patient_id"]):
                error("SPEC_PATIENT_MISMATCH", "患者与医嘱归属不一致", 409)
            if encounter_id is not None and str(encounter_id) != str(order["encounter_id"]):
                error("SPEC_PATIENT_MISMATCH", "就诊与医嘱归属不一致", 409)
            patient = patient_min(order["patient_id"])
            encounter = encounter_dto(order["encounter_id"])
            if str(encounter.get("patient_id")) != str(patient["patient_id"]):
                error("SPEC_PATIENT_MISMATCH", "就诊与患者归属不一致", 409)
            assert_specimen_write_access(
                actor, patient_id=order["patient_id"], encounter_id=order["encounter_id"],
                action="CREATE",
            )
            text = str(barcode or f"SPEC-{uuid4().hex[:12].upper()}").strip()
            if not text or len(text) > 128:
                error("INVALID_REQUEST_422", "标本条码无效", 422)
            if Specimen.objects.filter(barcode=text).exists():
                error("SPEC_BARCODE_DUP", "标本条码已存在", 409)
            now = db_now()
            try:
                with transaction.atomic():
                    row = Specimen.objects.create(
                        barcode=text,
                        order_id=order["order_id"],
                        patient_id=order["patient_id"],
                        encounter_id=order["encounter_id"],
                        status="APPLIED",
                        item_codes=list(item_codes or []),
                        container_type=str(container_type or ""),
                    )
            except IntegrityError as exc:
                error("SPEC_BARCODE_DUP", "标本条码已存在", 409, {"detail": str(exc)})
            binding_audit(row, "APPLY", staff["id"], {"order_id": order["order_id"]}, now)
            emit_domain(
                staff=staff, stream_type="specimen", stream_id=row.pk,
                action="SPECIMEN_APPLY", resource_type="specimen", resource_id=row.pk,
                events=[("SpecimenApplied", {
                    "specimen_id": str(row.pk), "order_id": str(row.order_id),
                    "patient_id": str(row.patient_id), "encounter_id": str(row.encounter_id),
                    "status": row.status, "version": int(row.version),
                })],
                outbox=[("diagnostics.specimen.applied", {
                    "specimen_id": str(row.pk), "order_id": str(row.order_id),
                    "barcode": row.barcode,
                })],
                detail={"specimen_id": str(row.pk), "order_id": str(row.order_id)},
            )
            return specimen_dto(row)

    return run_specimen_command(staff, "apply_specimen", params, idempotency_key, run)


def collect_specimen(
    specimen_id,
    barcode=None,
    collector_id=None,
    container_type=None,
    collected_at=None,
    expected_version=None,
    actor=None,
    idempotency_key="",
):
    staff = staff_snapshot(actor)
    require_roles(
        staff, NURSES | TECHNICIANS, code="SPEC_COLLECTOR_UNAUTHORIZED",
        message="采集岗位或资质不足",
    )
    params = {
        "specimen_id": str(specimen_id), "barcode": barcode,
        "container_type": container_type, "collected_at": str(collected_at or ""),
        "expected_version": expected_version,
    }

    def run():
        with transaction.atomic():
            row = lock_specimen(specimen_id)
            assert_specimen_write_access(
                actor, patient_id=row.patient_id, encounter_id=row.encounter_id,
                action="COLLECT", object_id=row.pk,
            )
            if row.status not in ("REQUESTED", "APPLIED"):
                error("SPEC_ILLEGAL_TRANSITION", "仅待采集标本可采集", 409,
                      {"status": row.status})
            check_version(row, expected_version)
            active_binding_order(row)
            text = str(barcode if barcode is not None else row.barcode).strip()
            if not text:
                error("INVALID_REQUEST_422", "采集条码不能为空", 422)
            if Specimen.objects.filter(barcode=text).exclude(pk=row.pk).exists():
                error("SPEC_BARCODE_DUP", "标本条码已存在", 409)
            now = db_now()
            try:
                cas_specimen(
                    row, guards={"status__in": ("REQUESTED", "APPLIED")}, barcode=text, status="COLLECTED",
                    collector_id=uuid_value(collector_id or staff["id"]),
                    container_type=str(container_type if container_type is not None else row.container_type),
                    collected_at=collected_at or now,
                )
            except IntegrityError as exc:
                error("SPEC_BARCODE_DUP", "标本条码已存在", 409, {"detail": str(exc)})
            binding_audit(
                row, "COLLECT", staff["id"],
                {"barcode": text, "collector_id": str(collector_id or staff["id"])}, now,
            )
            emit_domain(
                staff=staff, stream_type="specimen", stream_id=row.pk,
                action="SPECIMEN_COLLECT", resource_type="specimen", resource_id=row.pk,
                events=[("SpecimenCollected", {
                    "specimen_id": str(row.pk), "barcode": row.barcode,
                    "status": row.status, "version": int(row.version),
                })],
                outbox=[("diagnostics.specimen.collected", {
                    "specimen_id": str(row.pk), "barcode": row.barcode,
                    "order_id": str(row.order_id), "patient_id": str(row.patient_id),
                })],
                detail={"specimen_id": str(row.pk), "status": row.status},
            )
            return specimen_dto(row)

    return run_specimen_command(staff, "collect_specimen", params, idempotency_key, run)


def handover_specimen(
    specimen_id,
    to_user_id=None,
    transport_note="",
    at=None,
    expected_version=None,
    actor=None,
    idempotency_key="",
):
    staff = staff_snapshot(actor)
    require_roles(staff, PHYSICIANS | NURSES | TECHNICIANS, code="FORBIDDEN_403")
    params = {
        "specimen_id": str(specimen_id), "to_user_id": str(to_user_id or ""),
        "transport_note": str(transport_note or ""), "at": str(at or ""),
    }

    def run():
        with transaction.atomic():
            row = lock_specimen(specimen_id)
            assert_specimen_write_access(
                actor, patient_id=row.patient_id, encounter_id=row.encounter_id,
                action="HANDOVER", object_id=row.pk,
            )
            if row.status != "COLLECTED":
                error("SPEC_ILLEGAL_TRANSITION", "仅 COLLECTED 标本可交接运送", 409,
                      {"status": row.status})
            check_version(row, expected_version)
            now = db_now()
            cas_specimen(row, guards={"status": "COLLECTED"}, status="IN_TRANSIT")
            handover = SpecimenHandover.objects.create(
                specimen=row,
                from_user_id=uuid_value(staff["id"]),
                to_user_id=uuid_value(to_user_id) if to_user_id else None,
                at=at or now,
                transport_note=str(transport_note or ""),
                version=0,
                updated_at=now,
            )
            binding_audit(row, "HANDOVER", staff["id"], {
                "handover_id": str(handover.pk), "to_user_id": str(to_user_id or ""),
            }, now)
            emit_domain(
                staff=staff, stream_type="specimen", stream_id=row.pk,
                action="SPECIMEN_HANDOVER", resource_type="specimen", resource_id=row.pk,
                events=[("SpecimenInTransit", {
                    "specimen_id": str(row.pk), "handover_id": str(handover.pk),
                    "status": row.status, "version": int(row.version),
                })],
                detail={"specimen_id": str(row.pk), "handover_id": str(handover.pk)},
            )
            return specimen_dto(row)

    return run_specimen_command(staff, "handover_specimen", params, idempotency_key, run)


def receive_specimen(
    specimen_id,
    barcode=None,
    receiver_id=None,
    received_at=None,
    expected_version=None,
    actor=None,
    idempotency_key="",
):
    staff = staff_snapshot(actor)
    require_roles(staff, NURSES | TECHNICIANS | PHYSICIANS, code="FORBIDDEN_403")
    params = {
        "specimen_id": str(specimen_id), "barcode": barcode,
        "receiver_id": str(receiver_id or ""), "expected_version": expected_version,
    }

    def run():
        with transaction.atomic():
            row = lock_specimen(specimen_id)
            assert_specimen_write_access(
                actor, patient_id=row.patient_id, encounter_id=row.encounter_id,
                action="RECEIVE", object_id=row.pk,
            )
            if row.status != "IN_TRANSIT":
                error("SPEC_ILLEGAL_TRANSITION", "仅 IN_TRANSIT 标本可签收", 409,
                      {"status": row.status})
            check_version(row, expected_version)
            if barcode is not None and str(barcode).strip() != row.barcode:
                error("SPEC_PATIENT_MISMATCH", "签收扫码条码与标本绑定不一致", 409,
                      {"expected_barcode": row.barcode})
            order = require_order_by_id(row.order_id, code="SPEC_ORDER_NOT_ACTIVE")
            if (
                str(order["patient_id"]) != str(row.patient_id)
                or str(order["encounter_id"]) != str(row.encounter_id)
            ):
                error("SPEC_PATIENT_MISMATCH", "标本绑定与医嘱归属不一致", 409)
            now = db_now()
            cas_specimen(
                row, guards={"status": "IN_TRANSIT"}, status="RECEIVED",
                receiver_id=uuid_value(receiver_id or staff["id"]),
                received_at=received_at or now,
            )
            binding_audit(row, "RECEIVE", staff["id"], {"barcode": row.barcode}, now)
            emit_domain(
                staff=staff, stream_type="specimen", stream_id=row.pk,
                action="SPECIMEN_RECEIVE", resource_type="specimen", resource_id=row.pk,
                events=[("SpecimenReceived", {
                    "specimen_id": str(row.pk), "status": row.status,
                    "version": int(row.version),
                })],
                outbox=[("diagnostics.specimen.received", {
                    "specimen_id": str(row.pk), "order_id": str(row.order_id),
                    "barcode": row.barcode,
                })],
                detail={"specimen_id": str(row.pk), "status": row.status},
            )
            return specimen_dto(row)

    return run_specimen_command(staff, "receive_specimen", params, idempotency_key, run)
