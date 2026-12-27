"""药品批次召回：创建、下发即时隔离、通知下发与回执。"""

from __future__ import annotations

import secrets
from decimal import Decimal
from uuid import uuid4

from django.db import transaction

from apps.kernel import facade as kernel

from ..models import (
    DispenseReturn, DrugInventoryBatch, DrugRecallAffectedDispense, DrugRecallBatchScope,
    DrugRecallNotice, DrugRecallOrder, MedicationAdministration, PharmacyDispense,
    PharmacyDispenseLine, RecallInventoryAction, RecallNoticeReceipt,
)
from .common import (
    CLINICAL, RECALL_ROLES, cas_update, command, db_now, error, expect_version, lock_row,
    require_roles, row_or_404, sha256_text, text_value, utc_iso, uuid_value,
)
from .pharmacy import _append_ledger
from .recall_common import (
    RECALL_OPEN_STATES, coverage_done, get_recall_probe, recall_dto,
)

@command
def create_drug_recall(ctx, drug_code=None, batch_no=None, batch_id=None, recall_level="LEVEL_1",
                       reason_code="QUALITY_DEFECT", source_ref="", warehouse_id=None):
    require_roles(ctx, RECALL_ROLES, code="RECALL_FORBIDDEN_403")
    if batch_id is not None:
        batch = row_or_404(DrugInventoryBatch, batch_id, code="RECALL_BATCH_NOT_FOUND_404",
                           message="召回批次不存在")
        if drug_code is not None and str(drug_code) != batch.drug_code:
            error("RECALL_SCOPE_INVALID_422", "批次与药码不匹配", 422)
        if warehouse_id not in (None, "") and str(warehouse_id) != str(batch.warehouse_id):
            error("RECALL_SCOPE_INVALID_422", "批次与库房不匹配", 422)
        code = batch.drug_code
    else:
        if not drug_code or not batch_no:
            error("RECALL_SCOPE_INVALID_422", "召回范围必须精确指定药码与批号或批次ID", 422)
        matches_qs = DrugInventoryBatch.objects.filter(drug_code=str(drug_code), batch_no=str(batch_no))
        if warehouse_id not in (None, ""):
            matches_qs = matches_qs.filter(warehouse_id=str(warehouse_id))
        matches = list(matches_qs.order_by("pk"))
        if not matches:
            error("RECALL_BATCH_NOT_FOUND_404", "未找到精确批次", 404)
        if len(matches) > 1:
            error("RECALL_SCOPE_INVALID_422", "模糊批号命中多个批次，拒绝召回", 422)
        batch = matches[0]
        code = batch.drug_code
    batch = lock_row(DrugInventoryBatch, batch.pk)
    if DrugRecallOrder.objects.filter(batch=batch, status__in=RECALL_OPEN_STATES).exists():
        error("RECALL_DUPLICATE_OPEN_409", "该批次已存在活动召回单", 409)
    now = db_now()
    affected_estimate = (
        PharmacyDispenseLine.objects.filter(
            batch=batch, dispense__status__in=("DISPENSED", "PARTIALLY_RETURNED"),
        ).count()
    )
    recall = DrugRecallOrder.objects.create(
        recall_no=f"RCL-{uuid4().hex[:12].upper()}", drug_code=code, batch=batch,
        recall_level=text_value(recall_level or "LEVEL_1", field="召回级别", max_length=16),
        reason_code=text_value(reason_code or "QUALITY_DEFECT", field="召回原因", max_length=64),
        source_ref=str(source_ref or ""), status="DRAFT", coverage_total=0, coverage_done=0,
        version=1,
    )
    ctx.emit("drug_recall", recall.pk, "DrugRecallCreated", recall_id=recall.pk,
             batch_id=batch.pk, drug_code=code, recall_level=recall.recall_level)
    ctx.commit("CREATE_DRUG_RECALL", resource_type="drug_recall", resource_id=recall.pk,
               detail={"batch_id": str(batch.pk), "reason_code": recall.reason_code})
    result = recall_dto(recall)
    result["affected_estimate"] = affected_estimate
    return result


@command
def issue_drug_recall(ctx, recall_id, expected_version=None):
    require_roles(ctx, RECALL_ROLES, code="RECALL_FORBIDDEN_403")
    probe = get_recall_probe(recall_id)
    now = db_now()
    with transaction.atomic():
        batch = lock_row(DrugInventoryBatch, probe.batch_id)
        line_rows = list(
            PharmacyDispenseLine.objects.filter(
                batch_id=probe.batch_id,
                dispense__status__in=("DISPENSED", "PARTIALLY_RETURNED"),
            ).values("id", "dispense_id", "dispense__order_id", "dispense__encounter_id",
                     "dispense__patient_id", "qty")
        )
        dispense_ids = sorted({row["dispense_id"] for row in line_rows}, key=str)
        if dispense_ids:
            kernel.lock_rows(PharmacyDispense, dispense_ids)
        recall = lock_row(DrugRecallOrder, probe.pk)
        if recall.status != "DRAFT":
            error("RECALL_ALREADY_ISSUED_409", "召回单已下发或已终态", 409)
        expect_version(recall, expected_version, code="RECALL_STALE_409")
        old_status = batch.status
        cas_update(batch, code="RECALL_STALE_409", status="RECALLED")
        DrugRecallBatchScope.objects.create(
            recall=recall, batch=batch, warehouse_id=batch.warehouse_id,
            status_snapshot=old_status, on_hand_snapshot=batch.on_hand,
            reserved_snapshot=batch.reserved, affected_qty=batch.on_hand,
            disposition="QUARANTINE", version=1,
        )
        if batch.on_hand > 0:
            RecallInventoryAction.objects.create(
                recall=recall, batch=batch, warehouse_id=batch.warehouse_id,
                action_type="QUARANTINE", qty=batch.on_hand, status="DONE",
                operator_id=ctx.actor_id, performed_at=now,
            )
        _append_ledger(
            batch, delta=Decimal("0"), balance_after=batch.on_hand,
            event_type="RECALL_QUARANTINE", ref_type="DRUG_RECALL_ORDER",
            ref_id=recall.pk, line_key=f"QUARANTINE:{batch.pk}", now=now,
        )
        affected_count = 0
        for row in line_rows:
            if DrugRecallAffectedDispense.objects.filter(
                recall=recall, dispense_line_id=row["id"],
            ).exists():
                continue
            returns = DispenseReturn.objects.filter(
                dispense_line_id=row["id"],
                status__in=("RECEIVED", "RESTOCKED", "SCRAPPED"),
            ).values_list("received_qty", flat=True)
            returned = sum((qty or Decimal("0") for qty in returns), Decimal("0"))
            mars = list(
                MedicationAdministration.objects.filter(
                    order_id=row["dispense__order_id"], batch_id=batch.pk,
                    status__in=("EXECUTED", "RETROSPECTIVE"),
                ).order_by("administered_at")
            )
            administered = sum((mar.dose_given for mar in mars), Decimal("0"))
            plan_id = mars[0].plan_id if mars else None
            DrugRecallAffectedDispense.objects.create(
                recall=recall, dispense_id=row["dispense_id"], dispense_line_id=row["id"],
                order_id=row["dispense__order_id"], plan_id=plan_id,
                encounter_id=row["dispense__encounter_id"], patient_id=row["dispense__patient_id"],
                dispensed_qty=row["qty"], returned_qty=returned,
                administered_qty=administered, disposition="PENDING", status="OPEN", version=1,
            )
            affected_count += 1
        total = 1 + affected_count
        cas_update(recall, expected_version=expected_version, code="RECALL_STALE_409",
                   status="ISSUED", issued_at=now, coverage_total=total, coverage_done=1)
        ctx.emit("drug_recall", recall.pk, "DrugRecallIssued", recall_id=recall.pk,
                 recall_no=recall.recall_no, batch_id=batch.pk, drug_code=recall.drug_code,
                 coverage_total=total, batch_status="RECALLED")
        ctx.commit("ISSUE_DRUG_RECALL", resource_type="drug_recall", resource_id=recall.pk,
                   detail={"coverage_total": total, "affected_count": affected_count})
    result = recall_dto(recall)
    result.update({
        "isolated_batches": [{
            "batch_id": str(batch.pk), "batch_no": batch.batch_no,
            "warehouse_id": batch.warehouse_id, "status": batch.status,
        }],
        "affected_count": affected_count, "affected_estimate": affected_count,
    })
    return result


@command
def dispatch_recall_notice(ctx, recall_id, recipient_type, recipient_ref, channel="IN_APP"):
    require_roles(ctx, RECALL_ROLES, code="RECALL_FORBIDDEN_403")
    recall = lock_row(DrugRecallOrder, recall_id)
    if recall.status == "DRAFT":
        error("RECALL_NOT_ISSUED_409", "召回单未下发，禁止发送通知", 409)
    if recall.status in ("CANCELLED", "CLOSED"):
        error("RECALL_TERMINAL_409", "召回单已终态", 409)
    rtype = text_value(recipient_type, field="接收对象类型", max_length=32)
    rref = text_value(recipient_ref, field="接收对象引用", max_length=128)
    ch = text_value(channel or "IN_APP", field="通知渠道", max_length=32)
    if DrugRecallNotice.objects.filter(
        recall=recall, recipient_type=rtype, recipient_ref=rref, channel=ch,
    ).exists():
        error("RECALL_NOTICE_DUPLICATE_409", "该对象通知已存在", 409)
    now = db_now()
    raw_token = secrets.token_urlsafe(24)
    notice = DrugRecallNotice.objects.create(
        recall=recall, notice_no=f"NTC-{uuid4().hex[:12].upper()}", recipient_type=rtype,
        recipient_ref=rref, channel=ch, status="SENT", ack_token_hash=sha256_text(raw_token),
        sent_at=now, version=1,
    )
    if recall.status == "ISSUED":
        cas_update(recall, expected_version=recall.version, code="RECALL_STALE_409",
                   status="NOTIFYING")
    ctx.emit("drug_recall", recall.pk, "DrugRecallNoticeSent", recall_id=recall.pk,
             notice_id=notice.pk, drug_code=recall.drug_code,
             batch_no=recall.batch.batch_no, recall_level=recall.recall_level,
             action="ISOLATE_AND_RETURN")
    ctx.commit("DISPATCH_RECALL_NOTICE", resource_type="drug_recall_notice", resource_id=notice.pk,
               detail={"recall_id": str(recall.pk), "recipient_type": rtype})
    return {
        "notice_id": str(notice.pk), "notice_no": notice.notice_no, "recall_id": str(recall.pk),
        "recipient_type": rtype, "recipient_ref": rref, "channel": ch,
        "status": "SENT", "sent_at": utc_iso(now), "ack_token": raw_token,
    }


@command
def ack_recall_notice(ctx, notice_id, recipient_ref=None, receipt_status="ACKED",
                      ack_token=None):
    require_roles(ctx, CLINICAL | RECALL_ROLES, code="RECALL_ACK_FORBIDDEN_403")
    probe = row_or_404(DrugRecallNotice, notice_id, code="RECALL_NOTICE_NOT_FOUND_404",
                       message="召回通知不存在")
    now = db_now()
    with transaction.atomic():
        recall = lock_row(DrugRecallOrder, probe.recall_id)
        notice = DrugRecallNotice.objects.filter(pk=probe.pk).first()
        ref = str(recipient_ref or ctx.actor_id)
        token_ok = bool(ack_token) and sha256_text(str(ack_token)) == notice.ack_token_hash
        actor_ok = str(ref) == str(ctx.actor_id) and str(notice.recipient_ref) == str(ref)
        if not (token_ok or actor_ok):
            error("RECALL_ACK_FORBIDDEN_403", "无权确认该召回通知", 403)
        status = str(receipt_status or "ACKED").strip().upper()
        if status not in ("ACKED", "DELIVERED", "SENT", "FAILED"):
            error("RECALL_ACK_INVALID_422", "回执动作无效", 422)
        existing = RecallNoticeReceipt.objects.filter(
            notice=notice, recipient_ref=ref, receipt_status=status,
        ).first()
        if existing is not None:
            return {
                "receipt_id": str(existing.pk), "notice_id": str(notice.pk),
                "receipt_status": existing.receipt_status, "received_at": utc_iso(existing.received_at),
                "status": notice.status, "idempotent": True,
            }
        receipt = RecallNoticeReceipt.objects.create(
            notice=notice, recipient_ref=ref, receipt_status=status,
            ack_token_hash=notice.ack_token_hash,
            payload_hash=sha256_text(f"{notice.notice_no}:{notice.recipient_ref}:{status}"),
            received_at=now,
        )
        updates = {}
        if status == "ACKED":
            updates = {"status": "ACKED", "acked_at": now}
        elif status == "DELIVERED":
            updates = {"status": "DELIVERED"}
        elif status == "FAILED":
            updates = {"status": "FAILED"}
        if updates:
            cas_update(notice, code="RECALL_NOTICE_STALE_409", **updates)
        if status == "ACKED" and recall.status == "NOTIFYING":
            cas_update(recall, expected_version=recall.version, code="RECALL_STALE_409",
                       status="RECOVERING")
        ctx.emit("drug_recall", notice.pk, "RecallNoticeAcked", recall_id=recall.pk,
                 notice_id=notice.pk, receipt_id=receipt.pk, receipt_status=status)
        ctx.commit("ACK_RECALL_NOTICE", resource_type="drug_recall_notice", resource_id=notice.pk,
                   detail={"receipt_id": str(receipt.pk), "receipt_status": status})
    return {
        "receipt_id": str(receipt.pk), "notice_id": str(notice.pk), "recall_id": str(recall.pk),
        "receipt_status": status, "received_at": utc_iso(now), "status": notice.status,
        "idempotent": False,
    }


