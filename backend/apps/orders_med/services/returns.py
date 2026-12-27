"""精确批次退药、验收与回补/报废服务。"""

from __future__ import annotations

from decimal import Decimal

from django.utils import timezone

from apps.kernel import facade as kernel

from ..models import (
    ClinicalOrder, DispenseReturn, DrugInventoryBatch, PharmacyDispense,
    PharmacyDispenseLine, ReturnReceipt,
)
from .common import (
    CLINICAL, PHARMACISTS, PHYSICIANS, cas_update, command, db_now, decimal_value, encounter_dto,
    error, expect_version, lock_row, require_care_relation, require_roles, row_or_404, text_value,
    utc_iso, uuid_value,
)
from .pharmacy import _append_ledger


def return_dto(row: DispenseReturn) -> dict:
    receipt = ReturnReceipt.objects.filter(return_row=row).first()
    return {
        "return_id": str(row.pk), "dispense_line_id": str(row.dispense_line_id),
        "dispense_id": str(row.dispense_id), "order_id": str(row.order_id),
        "patient_id": str(row.patient_id), "batch_id": str(row.batch_id),
        "warehouse_id": row.warehouse_id, "drug_code": row.drug_code,
        "requested_qty": str(row.requested_qty),
        "received_qty": str(row.received_qty) if row.received_qty is not None else None,
        "reason_code": row.reason_code, "description": row.description,
        "status": row.status, "version": int(row.version),
        "receipt": {
            "receipt_id": str(receipt.pk), "quality_disposition": receipt.quality_disposition,
            "inspected_by": str(receipt.inspected_by), "received_at": utc_iso(receipt.received_at),
            "discrepancy_json": receipt.discrepancy_json,
        } if receipt else None,
    }


def _lock_chain_for_line(dispense_line_id):
    line = row_or_404(PharmacyDispenseLine, dispense_line_id,
                      code="DISPENSE_LINE_NOT_FOUND_404", message="原发药明细不存在")
    dispense = row_or_404(PharmacyDispense, line.dispense_id)
    order = lock_row(ClinicalOrder, dispense.order_id)
    batch = lock_row(DrugInventoryBatch, line.batch_id)
    dispense = lock_row(PharmacyDispense, dispense.pk)
    line = PharmacyDispenseLine.objects.filter(pk=line.pk).first()
    return order, batch, dispense, line


def _lock_chain_for_return(return_id):
    row = row_or_404(DispenseReturn, return_id, code="RETURN_NOT_FOUND_404", message="退药单不存在")
    order = lock_row(ClinicalOrder, row.order_id)
    batch = lock_row(DrugInventoryBatch, row.batch_id)
    dispense = lock_row(PharmacyDispense, row.dispense_id)
    row = DispenseReturn.objects.filter(pk=row.pk).first()
    return order, batch, dispense, row


def _active_returned_qty(line: PharmacyDispenseLine, exclude_pk=None) -> Decimal:
    rows = DispenseReturn.objects.filter(dispense_line=line).exclude(
        status__in=("CANCELLED", "REJECTED"),
    )
    if exclude_pk is not None:
        rows = rows.exclude(pk=exclude_pk)
    total = Decimal("0")
    for item in rows:
        if item.status == "REQUESTED" and item.received_qty is None:
            total += item.requested_qty
        else:
            total += item.received_qty if item.received_qty is not None else item.requested_qty
    return total


@command
def request_dispense_return(ctx, dispense_line_id, requested_qty=None, qty=None,
                            reason_code="PATIENT_REFUSED", description=""):
    require_roles(ctx, CLINICAL | PHARMACISTS, code="RETURN_FORBIDDEN_403")
    amount = decimal_value(requested_qty if requested_qty is not None else qty,
                           field="退药数量", places="0.0001")
    if amount <= 0:
        error("RETURN_QTY_INVALID_422", "退药数量必须大于 0", 422)
    order, batch, dispense, line = _lock_chain_for_line(dispense_line_id)
    encounter = encounter_dto(order.encounter_id)
    if ctx.role in PHYSICIANS:
        require_care_relation(ctx, encounter, roles=PHYSICIANS, code="RETURN_FORBIDDEN_403")
    used = _active_returned_qty(line)
    if used + amount > line.qty:
        error("RETURN_EXCEEDS_DISPENSED_409", "累计退药量超过原实发量", 409)
    now = db_now()
    row = DispenseReturn.objects.create(
        dispense_line=line, dispense=dispense, order=order, patient_id=dispense.patient_id,
        batch=batch, warehouse_id=line.warehouse_id, drug_code=line.drug_code,
        requested_qty=amount, received_qty=None,
        reason_code=text_value(reason_code or "PATIENT_REFUSED", field="退药原因", max_length=64),
        description=str(description or ""), status="REQUESTED",
        idempotency_key=ctx.key[:128],
    )
    ctx.emit("pharmacy_return", row.pk, "MedicationReturnRequested", return_id=row.pk,
             dispense_line_id=line.pk, order_id=order.pk, batch_id=batch.pk,
             qty=str(amount), reason_code=row.reason_code)
    ctx.commit("REQUEST_DISPENSE_RETURN", resource_type="dispense_return", resource_id=row.pk,
               detail={"dispense_line_id": str(line.pk), "qty": str(amount)})
    return return_dto(row)


@command
def receive_return(ctx, return_id, received_qty, quality_disposition, inspected_by=None,
                   expected_version=None, discrepancy_json=None):
    require_roles(ctx, PHARMACISTS, code="RETURN_RECEIVE_FORBIDDEN_403")
    order, batch, dispense, row = _lock_chain_for_return(return_id)
    if row.status != "REQUESTED":
        error("RETURN_ALREADY_RECEIVED_409", "退药单已验收或已终态", 409)
    expect_version(row, expected_version, code="RETURN_STALE_409")
    amount = decimal_value(received_qty, field="实收数量", places="0.0001")
    if amount <= 0:
        error("RETURN_QTY_INVALID_422", "实收数量必须大于 0", 422)
    if amount > row.requested_qty:
        error("RETURN_QTY_MISMATCH_409", "实收数量超过申请数量", 409)
    disposition = kernel.registry.vocabularies.normalize_return_disposition(quality_disposition)
    if disposition not in ("RESTOCKABLE", "SCRAP"):
        error("RETURN_DISPOSITION_INVALID_422", "质量处置无效", 422)
    inspector = uuid_value(inspected_by) if inspected_by else ctx.actor_id
    now = db_now()
    discrepancy = discrepancy_json if isinstance(discrepancy_json, dict) else {}
    if amount != row.requested_qty:
        discrepancy = {**discrepancy, "requested_qty": str(row.requested_qty),
                       "received_qty": str(amount)}
    receipt = ReturnReceipt.objects.create(
        return_row=row, received_qty=amount, quality_disposition=disposition,
        inspected_by=inspector, discrepancy_json=discrepancy, received_at=now,
    )
    cas_update(row, expected_version=expected_version, code="RETURN_STALE_409",
               received_qty=amount, status="RECEIVED")
    ctx.emit("pharmacy_return", row.pk, "MedicationReturnReceived", return_id=row.pk,
             dispense_line_id=row.dispense_line_id, qty=str(amount),
             quality_disposition=disposition)
    ctx.commit("RECEIVE_RETURN", resource_type="dispense_return", resource_id=row.pk,
               detail={"receipt_id": str(receipt.pk), "disposition": disposition})
    result = return_dto(row)
    result["receipt_id"] = str(receipt.pk)
    return result


@command
def restock_return(ctx, return_id, target_disposition=None, expected_version=None):
    require_roles(ctx, PHARMACISTS, code="RETURN_RESTOCK_FORBIDDEN_403")
    order, batch, dispense, row = _lock_chain_for_return(return_id)
    if row.status != "RECEIVED":
        error("RETURN_NOT_RECEIVED_409", "退药尚未验收，不能回补/报废", 409)
    expect_version(row, expected_version, code="RETURN_STALE_409")
    receipt = ReturnReceipt.objects.filter(return_row=row).first()
    if receipt is None:
        error("RETURN_NOT_RECEIVED_409", "缺少验收记录", 409)
    disposition = receipt.quality_disposition
    requested_disposition = (
        kernel.registry.vocabularies.normalize_return_disposition(target_disposition)
        if str(target_disposition or "").strip() else None
    )
    if requested_disposition is not None and requested_disposition not in ("RESTOCKABLE", "SCRAP"):
        error("RETURN_DISPOSITION_INVALID_422", "处置方式无效", 422)
    now = db_now()
    qty = receipt.received_qty
    if disposition == "RESTOCKABLE":
        today = timezone.localdate()
        if (batch.status in ("RECALLED", "QUARANTINE", "EXPIRED")
                or batch.expiry_date < today):
            error("RESTOCK_BLOCKED_RECALLED_409", "召回/隔离/过期批次禁止回补可售库存", 409)
        if batch.status not in ("AVAILABLE", "DEPLETED"):
            error("RESTOCK_BLOCKED_RECALLED_409", "批次状态不允许回补", 409)
        new_on_hand = batch.on_hand + qty
        new_status = "AVAILABLE" if batch.status == "DEPLETED" else batch.status
        cas_update(batch, code="BATCH_CONFLICT_409", on_hand=new_on_hand, status=new_status)
        ledger = _append_ledger(
            batch, delta=qty, balance_after=new_on_hand, event_type="RETURN_RESTOCK",
            ref_type="DISPENSE_RETURN", ref_id=row.pk, line_key="RESTOCK", now=now,
        )
        final_status = "RESTOCKED"
        event_type = "MedicationReturnRestocked"
    else:
        ledger = _append_ledger(
            batch, delta=Decimal("0"), balance_after=batch.on_hand, event_type="RETURN_SCRAP",
            ref_type="DISPENSE_RETURN", ref_id=row.pk, line_key="SCRAP", now=now,
        )
        final_status = "SCRAPPED"
        event_type = "MedicationReturnScrapped"
    cas_update(row, expected_version=expected_version, code="RETURN_STALE_409", status=final_status)
    ctx.emit("pharmacy_return", row.pk, event_type, return_id=row.pk,
             dispense_line_id=row.dispense_line_id, batch_id=batch.pk, qty=str(qty),
             warehouse_id=batch.warehouse_id, ledger_id=ledger.pk)
    ctx.commit("RESTOCK_RETURN" if final_status == "RESTOCKED" else "SCRAP_RETURN",
               resource_type="dispense_return", resource_id=row.pk,
               detail={"status": final_status, "ledger_id": str(ledger.pk), "qty": str(qty)})
    result = return_dto(row)
    result.update({
        "batch_on_hand": str(batch.on_hand), "batch_status": batch.status,
        "ledger_id": str(ledger.pk),
    })
    return result


@command
def cancel_return(ctx, return_id, reason="", expected_version=None):
    require_roles(ctx, CLINICAL | PHARMACISTS, code="RETURN_FORBIDDEN_403")
    order, batch, dispense, row = _lock_chain_for_return(return_id)
    if row.status != "REQUESTED":
        error("RETURN_ALREADY_FINAL_409", "退药单已验收或已终态，不可取消", 409)
    expect_version(row, expected_version, code="RETURN_STALE_409")
    cas_update(row, expected_version=expected_version, code="RETURN_STALE_409", status="CANCELLED")
    ctx.emit("pharmacy_return", row.pk, "MedicationReturnCancelled", return_id=row.pk,
             reason=str(reason or ""))
    ctx.commit("CANCEL_RETURN", resource_type="dispense_return", resource_id=row.pk,
               detail={"reason": str(reason or "")})
    return return_dto(row)


def get_return(return_id, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | PHARMACISTS | {"sys_admin", "ops_director", "sec_auditor"}:
        error("FORBIDDEN_403", "无权查看退药单", 403)
    row = row_or_404(DispenseReturn, return_id, code="RETURN_NOT_FOUND_404", message="退药单不存在")
    return return_dto(row)


def list_returns(dispense_line_id=None, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | PHARMACISTS | {"sys_admin", "ops_director", "sec_auditor"}:
        error("FORBIDDEN_403", "无权查看退药单", 403)
    rows = DispenseReturn.objects.all().order_by("created_at")
    if dispense_line_id is not None:
        line = row_or_404(PharmacyDispenseLine, dispense_line_id,
                          code="DISPENSE_LINE_NOT_FOUND_404", message="原发药明细不存在")
        rows = rows.filter(dispense_line=line)
    return {"count": rows.count(), "returns": [return_dto(item) for item in rows]}
