"""标本服务公共 DTO、锁、CAS 与绑定审计工具。"""

from __future__ import annotations

from django.db import transaction

from apps.kernel import facade as kernel

from ..models import Specimen, SpecimenBindingAudit
from .common import (
    canonical_json, db_now, digest, error, require_active_order, run_idempotent,
    sha256_text, staff_snapshot, utc_iso, uuid_value,
)


def specimen_dto(row: Specimen) -> dict:
    return {
        "specimen_id": str(row.pk),
        "id": str(row.pk),
        "barcode": row.barcode,
        "order_id": str(row.order_id),
        "patient_id": str(row.patient_id),
        "encounter_id": str(row.encounter_id),
        "status": row.status,
        "replaced_specimen_id": str(row.replaced_specimen_id) if row.replaced_specimen_id else None,
        "recollect_seq": int(row.recollect_seq),
        "item_codes": list(row.item_codes or []),
        "container_type": row.container_type,
        "collector_id": str(row.collector_id) if row.collector_id else None,
        "receiver_id": str(row.receiver_id) if row.receiver_id else None,
        "collected_at": utc_iso(row.collected_at),
        "received_at": utc_iso(row.received_at),
        "disposed_at": utc_iso(row.disposed_at),
        "reject_reason_code": row.reject_reason_code,
        "reject_reason_text": row.reject_reason_text,
        "version": int(row.version),
        "created_at": utc_iso(row.created_at),
    }


def lock_specimen(specimen_id) -> Specimen:
    key = uuid_value(specimen_id, code="SPEC_NOT_FOUND", status=404)
    if not Specimen.objects.filter(pk=key).exists():
        error("SPEC_NOT_FOUND", "标本不存在", 404)
    return kernel.lock_one(Specimen, key)


def binding_audit(row: Specimen, action: str, actor_id, detail: dict | None = None, at=None):
    payload = detail or {}
    return SpecimenBindingAudit.objects.create(
        specimen=row,
        action=action,
        actor_id=uuid_value(actor_id, code="AUTH_REQUIRED", status=401),
        payload_hash=sha256_text(canonical_json(payload) + "|" + str(row.barcode)),
        detail=payload,
        at=at or db_now(),
    )


def check_version(row: Specimen, expected_version):
    if expected_version is None:
        return
    if type(expected_version) is not int or expected_version < 0:
        error("INVALID_REQUEST_422", "expected_version 无效", 422)
    if int(row.version) != int(expected_version):
        error("VERSION_STALE_409", "标本版本已变化", 409)


def cas_specimen(row: Specimen, *, guards: dict | None = None, **updates):
    version = int(row.version)
    updates["version"] = version + 1
    updates["updated_at"] = db_now()
    updated = Specimen.objects.filter(
        pk=row.pk, version=version, **(guards or {})
    ).update(**updates)
    if updated != 1:
        error("VERSION_STALE_409", "标本状态或版本已变化", 409)
    for name, value in updates.items():
        setattr(row, name, value)
    return row


def run_specimen_command(staff: dict, action: str, params: dict, key: str, fn):
    request_hash = digest([action, params], purpose="diag-request")
    receipt_key = "diag:" + digest([action, staff["id"], str(key)], purpose="diag-receipt")[:56]
    return run_idempotent(receipt_key, request_hash, fn)


def assert_specimen_write_access(
    actor, *, patient_id, encounter_id, action: str, object_id=None,
):
    """锁定标本后、状态迁移前统一校验就诊归属/岗位写权限。"""
    staff = staff_snapshot(actor)
    if staff.get("role") == "sys_admin":
        return
    from .access_guard import enforce_decision, evaluate_clinical_object_access

    decision = evaluate_clinical_object_access(
        actor, "specimen", action, patient_id=str(patient_id),
        encounter_id=str(encounter_id),
        object_id=str(object_id) if object_id is not None else None,
        audit=False,
    )
    enforce_decision(decision)


def active_binding_order(row: Specimen) -> dict:
    order = require_active_order(row.order_id)
    if (
        str(order["patient_id"]) != str(row.patient_id)
        or str(order["encounter_id"]) != str(row.encounter_id)
    ):
        error("SPEC_PATIENT_MISMATCH", "标本绑定与医嘱归属不一致", 409)
    return order
