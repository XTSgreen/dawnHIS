"""召回退回处置、费用调整 Outbox 回执与 100% 覆盖关闭。"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

from django.db import transaction

from ..models import (
    ClinicalOrder, DispenseReturn, DrugInventoryBatch, DrugRecallAffectedDispense,
    DrugRecallNotice, DrugRecallOrder, PharmacyDispense, PharmacyDispenseLine,
    RecallFeeAdjustmentRequest, RecallReturnTask, ReturnReceipt,
)
from .common import (
    CLINICAL, PHARMACISTS, RECALL_ROLES, cas_update, command, db_now, decimal_value, error,
    expect_version, lock_row, require_roles, row_or_404, text_value, utc_iso, uuid_value,
)
from .pharmacy import _append_ledger
from .recall_common import (
    RECALL_ISSUED_STATES, affected_refs as affected_refs_query, coverage_done,
    get_recall_probe, recall_dto,
)

@command
def execute_recall_return(ctx, recall_id, dispense_line_id, qty, disposition="QUARANTINE",
                          reason=""):
    require_roles(ctx, PHARMACISTS | {"sys_admin", "ops_director"}, code="RECALL_FORBIDDEN_403")
    amount = decimal_value(qty, field="召回退回数量", places="0.0001")
    if amount <= 0:
        error("RECALL_RETURN_INVALID_422", "召回退回数量必须大于 0", 422)
    action = str(disposition or "").strip().upper()
    if action not in ("QUARANTINE", "SCRAP"):
        error("RECALL_RETURN_INVALID_422", "召回退回只允许隔离或报废，禁止回补可售", 422)
    probe = get_recall_probe(recall_id)
    if probe.status == "DRAFT":
        error("RECALL_NOT_ISSUED_409", "召回单未下发", 409)
    if probe.status in ("CLOSED", "CANCELLED"):
        error("RECALL_TERMINAL_409", "召回单已终态", 409)
    affected_probe = DrugRecallAffectedDispense.objects.filter(
        recall_id=probe.pk, dispense_line_id=uuid_value(dispense_line_id),
    ).first()
    if affected_probe is None:
        error("RECALL_RETURN_INVALID_422", "发药行不在本次召回影响清单内", 422)
    now = db_now()
    with transaction.atomic():
        order = lock_row(ClinicalOrder, affected_probe.order_id)
        batch = lock_row(DrugInventoryBatch, probe.batch_id)
        dispense = lock_row(PharmacyDispense, affected_probe.dispense_id)
        recall = lock_row(DrugRecallOrder, probe.pk)
        if recall.status not in RECALL_ISSUED_STATES:
            error("RECALL_TERMINAL_409", "召回单状态不允许退回处置", 409)
        affected = DrugRecallAffectedDispense.objects.filter(pk=affected_probe.pk).first()
        line = PharmacyDispenseLine.objects.filter(pk=affected.dispense_line_id).first()
        if line.batch_id != recall.batch_id:
            error("RECALL_RETURN_INVALID_422", "退回批次与召回批次不一致", 422)
        if batch.status != "RECALLED":
            error("RECALL_BATCH_QUARANTINED_409", "召回批次未处于隔离状态", 409)
        remaining = affected.dispensed_qty - affected.returned_qty - affected.administered_qty
        if amount > remaining:
            error("RECALL_RETURN_EXCEEDS_409", "召回退回数量超过可回收数量", 409)
        ret = DispenseReturn.objects.create(
            dispense_line=line, dispense=dispense, order=order,
            patient_id=dispense.patient_id, batch=batch, warehouse_id=line.warehouse_id,
            drug_code=line.drug_code, requested_qty=amount, received_qty=amount,
            reason_code="DRUG_RECALL", description=f"{action}:{reason or ''}", status="SCRAPPED",
            idempotency_key=ctx.key[:128], version=1,
        )
        ReturnReceipt.objects.create(
            return_row=ret, received_qty=amount, quality_disposition="SCRAP",
            inspected_by=ctx.actor_id,
            discrepancy_json={"recall_id": str(recall.pk), "recall_disposition": action},
            received_at=now,
        )
        ledger = _append_ledger(
            batch, delta=Decimal("0"), balance_after=batch.on_hand,
            event_type=f"RECALL_RETURN_{action}", ref_type="RECALL_RETURN",
            ref_id=ret.pk, line_key="RECALL", now=now,
        )
        new_returned = affected.returned_qty + amount
        done_all = (new_returned + affected.administered_qty) >= affected.dispensed_qty
        cas_update(
            affected, expected_version=affected.version, code="RECALL_STALE_409",
            returned_qty=new_returned,
            status="RETURNED" if done_all else "RETURNING", disposition=action,
        )
        task = RecallReturnTask.objects.filter(recall=recall, dispense_line=line).first()
        if task is None:
            task = RecallReturnTask.objects.create(
                recall=recall, affected_dispense=affected, dispense_line=line, qty=amount,
                status="QUARANTINED" if action == "QUARANTINE" else "SCRAPPED",
                dispense_return=ret, idempotency_key=ctx.key[:128], version=1,
            )
        else:
            task.qty = task.qty + amount
            task.status = "QUARANTINED" if action == "QUARANTINE" else "SCRAPPED"
            task.dispense_return = ret
            task.version = int(task.version) + 1
            task.updated_at = now
            task.save(update_fields=["qty", "status", "dispense_return", "version", "updated_at"])
        done = coverage_done(recall)
        next_status = recall.status if recall.status in ("RECOVERING", "RECONCILED") else "RECOVERING"
        cas_update(recall, expected_version=recall.version, code="RECALL_STALE_409",
                   coverage_done=done, status=next_status)
        ctx.emit("drug_recall", recall.pk, "RecallReturnProcessed", recall_id=recall.pk,
                 dispense_line_id=line.pk, return_id=ret.pk, qty=str(amount),
                 disposition=action, coverage_done=done, coverage_total=int(recall.coverage_total))
        ctx.commit("EXECUTE_RECALL_RETURN", resource_type="drug_recall", resource_id=recall.pk,
                   detail={"return_id": str(ret.pk), "action": action, "qty": str(amount)})
    return {
        "return_id": str(ret.pk), "recall_id": str(recall.pk), "task_id": str(task.pk),
        "dispense_line_id": str(line.pk), "qty": str(amount), "disposition": action,
        "status": "QUARANTINED" if action == "QUARANTINE" else "SCRAPPED",
        "ledger_id": str(ledger.pk), "coverage_done": int(recall.coverage_done),
        "coverage_total": int(recall.coverage_total), "batch_on_hand": str(batch.on_hand),
    }


@command
def request_recall_fee_adjustment(ctx, recall_id, requested_amount, affected_refs=None):
    require_roles(ctx, RECALL_ROLES, code="RECALL_FORBIDDEN_403")
    recall = lock_row(DrugRecallOrder, recall_id)
    if recall.status == "DRAFT":
        error("RECALL_NOT_ISSUED_409", "召回单未下发", 409)
    if recall.status in ("CLOSED", "CANCELLED"):
        error("RECALL_TERMINAL_409", "召回单已终态", 409)
    amount = decimal_value(requested_amount, field="费用调整金额", places="0.01")
    if amount < 0:
        error("RECALL_FEE_AMOUNT_INVALID_422", "调整金额不得为负", 422)
    if coverage_done(recall) != int(recall.coverage_total):
        error("RECALL_SCOPE_INCOMPLETE_409", "影响清单未 100% 覆盖，禁止申请费用调整", 409)
    if RecallFeeAdjustmentRequest.objects.filter(
        recall=recall, status__in=("REQUESTED", "SENT", "ACKED"),
    ).exists():
        error("RECALL_ADJUSTMENT_DUPLICATE_409", "已存在费用调整请求", 409)
    refs = list(affected_refs) if isinstance(affected_refs, list) else [
        str(item.pk) for item in affected_refs_query(recall)
    ]
    request = RecallFeeAdjustmentRequest.objects.create(
        recall=recall, affected_refs=refs, requested_amount=amount, status="REQUESTED",
        idempotency_key=ctx.key[:128], version=1,
    )
    ctx.emit("drug_recall", recall.pk, "RecallFeeAdjustmentRequested",
             recall_id=recall.pk, adjustment_request_id=request.pk,
             requested_amount=str(amount), affected_refs=refs)
    _event_ids, outbox_ids = ctx.commit(
        "REQUEST_RECALL_FEE_ADJUSTMENT", resource_type="recall_fee_adjustment",
        resource_id=request.pk,
        detail={"recall_id": str(recall.pk), "amount": str(amount)},
    )
    if outbox_ids:
        RecallFeeAdjustmentRequest.objects.filter(pk=request.pk).update(
            outbox_event_id=uuid_value(outbox_ids[0]), version=int(request.version) + 1,
        )
        request.refresh_from_db()
    return {
        "adjustment_request_id": str(request.pk), "recall_id": str(recall.pk),
        "status": request.status, "requested_amount": str(request.requested_amount),
        "affected_refs": request.affected_refs,
        "outbox_event_id": str(request.outbox_event_id) if request.outbox_event_id else None,
        "version": int(request.version),
    }


@command
def ack_recall_fee_adjustment(ctx, adjustment_request_id, ack_ref=""):
    require_roles(ctx, {"sys_admin", "ops_director"} | RECALL_ROLES, code="RECALL_FORBIDDEN_403")
    request = row_or_404(
        RecallFeeAdjustmentRequest, adjustment_request_id,
        code="RECALL_ADJUSTMENT_NOT_FOUND_404", message="费用调整请求不存在",
    )
    recall = lock_row(DrugRecallOrder, request.recall_id)
    request = RecallFeeAdjustmentRequest.objects.filter(pk=request.pk).first()
    if request.status == "ACKED":
        return {
            "adjustment_request_id": str(request.pk), "status": "ACKED",
            "ack_ref": request.ack_ref, "version": int(request.version), "idempotent": True,
        }
    if request.status not in ("REQUESTED", "SENT"):
        error("RECALL_ADJUSTMENT_NOT_ACKABLE_409", "费用调整请求状态不可确认", 409)
    ref = text_value(ack_ref or f"ACK-{uuid4().hex[:12]}", field="回执引用", max_length=128)
    cas_update(request, code="RECALL_STALE_409", status="ACKED", ack_ref=ref)
    ctx.emit("drug_recall", recall.pk, "RecallFeeAdjustmentAcked",
             recall_id=recall.pk, adjustment_request_id=request.pk, ack_ref=ref)
    ctx.commit("ACK_RECALL_FEE_ADJUSTMENT", resource_type="recall_fee_adjustment",
               resource_id=request.pk, detail={"ack_ref": ref})
    return {
        "adjustment_request_id": str(request.pk), "status": "ACKED",
        "ack_ref": ref, "version": int(request.version), "idempotent": False,
    }


@command
def close_drug_recall(ctx, recall_id, expected_version=None):
    require_roles(ctx, RECALL_ROLES, code="RECALL_FORBIDDEN_403")
    probe = get_recall_probe(recall_id)
    with transaction.atomic():
        batch = lock_row(DrugInventoryBatch, probe.batch_id)
        recall = lock_row(DrugRecallOrder, probe.pk)
        if recall.status == "DRAFT":
            error("RECALL_NOT_ISSUED_409", "召回单未下发，禁止关闭", 409)
        if recall.status == "CLOSED":
            error("RECALL_ALREADY_CLOSED_409", "召回单已关闭", 409)
        if recall.status == "CANCELLED":
            error("RECALL_TERMINAL_409", "召回单已取消", 409)
        expect_version(recall, expected_version, code="RECALL_STALE_409")
        done = coverage_done(recall)
        if done != int(recall.coverage_total):
            error("RECALL_COVERAGE_INCOMPLETE_409", "召回覆盖率未达 100%，禁止关闭", 409)
        unacked = DrugRecallNotice.objects.filter(recall=recall).exclude(status="ACKED")
        if unacked.exists():
            error("RECALL_NOTICE_UNACKED_409", "存在未回执召回通知，禁止关闭", 409)
        if RecallFeeAdjustmentRequest.objects.filter(recall=recall).exclude(status="ACKED").exists():
            error("RECALL_ADJUSTMENT_UNACKED_409", "费用调整请求未获回执，禁止关闭", 409)
        now = db_now()
        cas_update(recall, expected_version=expected_version, code="RECALL_STALE_409",
                   status="CLOSED", coverage_done=done, closed_at=now)
        ctx.emit("drug_recall", recall.pk, "DrugRecallClosed", recall_id=recall.pk,
                 recall_no=recall.recall_no, coverage_done=done,
                 coverage_total=int(recall.coverage_total))
        ctx.commit("CLOSE_DRUG_RECALL", resource_type="drug_recall", resource_id=recall.pk,
                   detail={"coverage_done": done, "coverage_total": int(recall.coverage_total)})
    result = recall_dto(recall)
    result["coverage_summary"] = {
        "coverage_done": done, "coverage_total": int(recall.coverage_total),
        "batch_id": str(batch.pk), "batch_status": batch.status,
        "notices": DrugRecallNotice.objects.filter(recall=recall).count(),
        "adjustments": RecallFeeAdjustmentRequest.objects.filter(recall=recall).count(),
    }
    return result


def get_drug_recall(recall_id, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | RECALL_ROLES | {"sec_auditor"}:
        error("FORBIDDEN_403", "无权查看召回单", 403)
    recall = row_or_404(DrugRecallOrder, recall_id, code="RECALL_NOT_FOUND_404", message="召回单不存在")
    result = recall_dto(recall)
    result["affected"] = [
        {
            "affected_id": str(item.pk), "dispense_line_id": str(item.dispense_line_id),
            "dispensed_qty": str(item.dispensed_qty), "returned_qty": str(item.returned_qty),
            "administered_qty": str(item.administered_qty), "status": item.status,
            "disposition": item.disposition,
        }
        for item in affected_refs_query(recall)
    ]
    result["notices"] = [
        {"notice_id": str(item.pk), "notice_no": item.notice_no, "status": item.status,
         "recipient_type": item.recipient_type, "recipient_ref": item.recipient_ref}
        for item in recall.notices.order_by("created_at")
    ]
    result["fee_adjustments"] = [
        {"adjustment_request_id": str(item.pk), "status": item.status,
         "requested_amount": str(item.requested_amount), "ack_ref": item.ack_ref,
         "outbox_event_id": str(item.outbox_event_id) if item.outbox_event_id else None}
        for item in recall.fee_adjustments.order_by("created_at")
    ]
    return result


def list_drug_recalls(batch_id=None, drug_code=None, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | RECALL_ROLES | {"sec_auditor"}:
        error("FORBIDDEN_403", "无权查看召回单", 403)
    rows = DrugRecallOrder.objects.all().order_by("-created_at")
    if batch_id is not None:
        rows = rows.filter(batch_id=uuid_value(batch_id))
    if drug_code is not None:
        rows = rows.filter(drug_code=str(drug_code))
    return {"count": rows.count(), "recalls": [recall_dto(item) for item in rows]}
