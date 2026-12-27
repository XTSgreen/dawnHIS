"""药品批号召回闭环：定向追踪、隔离、通知回执、退回处置、费用调整与关闭。"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db import DatabaseError, connection, transaction

from apps.kernel.models import OutboxEvent
from apps.orders_med import facade
from apps.orders_med.models import (
    DrugInventoryBatch, DrugRecallAffectedDispense, DrugRecallNotice, DrugRecallOrder,
    InventoryLedger, RecallFeeAdjustmentRequest, RecallNoticeReceipt, RecallReturnTask,
)
from .helpers import (
    key, make_active_order, make_batch, make_catalog, make_dispensed_order, review_approved,
    setup_med,
)


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_recall_full_closed_loop_and_no_restock_of_recalled_batch():
    ctx = setup_med("rc")
    make_catalog("DRUG-R")
    batch = make_batch("DRUG-R", ctx=ctx, batch_no="B1", on_hand="50")
    data = make_dispensed_order(
        ctx, "DRUG-R", dose="10", total_doses=2, order_kwargs={"freq_code": "TEMP"},
        batches=[batch],
    )
    order = data["order"]
    line = data["lines"][0]
    batch.refresh_from_db()
    assert batch.on_hand == Decimal("30")
    admin = facade.execute_medication_administration(
        data["plan"]["plan_id"], order_id=order["order_id"], patient_no=ctx["mrn"],
        batch_no="B1", dose_given="10", route="PO", actor=ctx["nurse"],
        idempotency_key=key("rc-admin"),
    )
    assert admin["status"] == "EXECUTED"

    with pytest.raises(facade.DomainError) as exc:
        facade.create_drug_recall(
            batch_no="B1", recall_level="LEVEL_1", actor=ctx["admin"],
            idempotency_key=key("rc-no-code"),
        )
    assert exc.value.code == "RECALL_SCOPE_INVALID_422"
    with pytest.raises(facade.DomainError) as exc:
        facade.create_drug_recall(
            drug_code="DRUG-R", batch_no="NO-SUCH", actor=ctx["admin"],
            idempotency_key=key("rc-bad-batch"),
        )
    assert exc.value.code == "RECALL_BATCH_NOT_FOUND_404"
    with pytest.raises(facade.DomainError) as exc:
        facade.create_drug_recall(
            drug_code="DRUG-R", batch_no="B1", actor=ctx["nurse"],
            idempotency_key=key("rc-forbidden"),
        )
    assert exc.value.code == "RECALL_FORBIDDEN_403"
    recall = facade.create_drug_recall(
        drug_code="DRUG-R", batch_no="B1", recall_level="LEVEL_1",
        reason_code="QUALITY_DEFECT", source_ref="QA-2026-001", actor=ctx["admin"],
        idempotency_key="rc-create",
    )
    assert recall["status"] == "DRAFT" and recall["affected_estimate"] == 1
    with pytest.raises(facade.DomainError) as exc:
        facade.create_drug_recall(
            drug_code="DRUG-R", batch_no="B1", actor=ctx["admin"],
            idempotency_key=key("rc-dup"),
        )
    assert exc.value.code == "RECALL_DUPLICATE_OPEN_409"
    issued = facade.issue_drug_recall(
        recall["recall_id"], expected_version=recall["version"], actor=ctx["pharmacist"],
        idempotency_key="rc-issue",
    )
    assert issued["status"] == "ISSUED" and issued["coverage_total"] == 2
    assert issued["coverage_done"] == 1
    batch.refresh_from_db()
    assert batch.status == "RECALLED" and batch.on_hand == Decimal("30")
    affected = DrugRecallAffectedDispense.objects.get(recall_id=recall["recall_id"])
    assert affected.dispensed_qty == Decimal("20")
    assert affected.administered_qty == Decimal("10")
    assert affected.returned_qty == Decimal("0") and affected.status == "OPEN"
    quarantine_ledger = InventoryLedger.objects.filter(
        ref_type="DRUG_RECALL_ORDER", ref_id=recall["recall_id"],
    ).first()
    assert quarantine_ledger is not None and quarantine_ledger.delta == Decimal("0")
    with pytest.raises(facade.DomainError) as exc:
        facade.issue_drug_recall(
            recall["recall_id"], expected_version=issued["version"], actor=ctx["pharmacist"],
            idempotency_key=key("rc-issue-again"),
        )
    assert exc.value.code == "RECALL_ALREADY_ISSUED_409"
    # 下发后 FEFO 发药不得使用召回批次
    stopped = facade.discontinue_order(
        order["order_id"], expected_version=order["version"], actor=ctx["doc"],
        idempotency_key=key("rc-stop-order"),
    )
    assert stopped["status"] == "DISCONTINUED"
    make_catalog("DRUG-R2")
    make_batch("DRUG-R2", ctx=ctx, batch_no="B2", on_hand="10", status="RECALLED")
    order2 = make_active_order(ctx, "DRUG-R2")
    review_approved(ctx, order2["order_id"], expected_version=order2["version"])
    with pytest.raises(facade.DomainError) as exc:
        facade.dispense_order(
            order2["order_id"], qty="10", actor=ctx["pharmacist"], idempotency_key=key("rc-disp"),
        )
    assert exc.value.code == "OUT_OF_STOCK_409"

    notice = facade.dispatch_recall_notice(
        recall["recall_id"], "DEPARTMENT", "ED", channel="IN_APP", actor=ctx["pharmacist"],
        idempotency_key="rc-notice",
    )
    assert notice["status"] == "SENT" and notice["ack_token"]
    with pytest.raises(facade.DomainError) as exc:
        facade.dispatch_recall_notice(
            recall["recall_id"], "DEPARTMENT", "ED", channel="IN_APP", actor=ctx["pharmacist"],
            idempotency_key=key("rc-notice-dup"),
        )
    assert exc.value.code == "RECALL_NOTICE_DUPLICATE_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.ack_recall_notice(
            notice["notice_id"], recipient_ref="OTHER", ack_token="wrong-token",
            actor=ctx["nurse"], idempotency_key=key("rc-ack-bad"),
        )
    assert exc.value.code == "RECALL_ACK_FORBIDDEN_403"
    acked = facade.ack_recall_notice(
        notice["notice_id"], recipient_ref="ED", ack_token=notice["ack_token"],
        actor=ctx["nurse"], idempotency_key="rc-ack",
    )
    assert acked["receipt_status"] == "ACKED" and acked["status"] == "ACKED"
    replay_ack = facade.ack_recall_notice(
        notice["notice_id"], recipient_ref="ED", ack_token=notice["ack_token"],
        actor=ctx["nurse"], idempotency_key=key("rc-ack-replay"),
    )
    assert replay_ack["receipt_id"] == acked["receipt_id"] and replay_ack["idempotent"] is True
    receipt_table = RecallNoticeReceipt._meta.db_table
    assert "om_" in _raw_error(
        f'UPDATE "{receipt_table}" SET receipt_status = %s WHERE id = %s',
        ["FAILED", acked["receipt_id"].replace("-", "")],
    )
    assert "om_" in _raw_error(
        f'DELETE FROM "{receipt_table}" WHERE id = %s', [acked["receipt_id"].replace("-", "")],
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.request_recall_fee_adjustment(
            recall["recall_id"], "88.00", actor=ctx["admin"], idempotency_key=key("rc-fee-early"),
        )
    assert exc.value.code == "RECALL_SCOPE_INCOMPLETE_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_recall_return(
            recall["recall_id"], line["line_id"], "10", disposition="RESTOCKABLE",
            actor=ctx["pharmacist"], idempotency_key=key("rc-bad-disp"),
        )
    assert exc.value.code == "RECALL_RETURN_INVALID_422"
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_recall_return(
            recall["recall_id"], line["line_id"], "11", disposition="SCRAP",
            actor=ctx["pharmacist"], idempotency_key=key("rc-over"),
        )
    assert exc.value.code == "RECALL_RETURN_EXCEEDS_409"
    returned = facade.execute_recall_return(
        recall["recall_id"], line["line_id"], "10", disposition="SCRAP",
        actor=ctx["pharmacist"], idempotency_key="rc-return",
    )
    assert returned["status"] == "SCRAPPED" and returned["coverage_done"] == 2
    assert returned["coverage_total"] == 2 and returned["batch_on_hand"] == "30.0000"
    batch.refresh_from_db()
    assert batch.on_hand == Decimal("30") and batch.status == "RECALLED"
    affected.refresh_from_db()
    assert affected.returned_qty == Decimal("10") and affected.status == "RETURNED"
    assert affected.disposition == "SCRAP"
    task = RecallReturnTask.objects.get(recall_id=recall["recall_id"])
    assert task.status == "SCRAPPED" and str(task.dispense_return_id) == returned["return_id"]
    fee = facade.request_recall_fee_adjustment(
        recall["recall_id"], "120.50", actor=ctx["admin"], idempotency_key="rc-fee",
    )
    assert fee["status"] == "REQUESTED" and fee["outbox_event_id"]
    event = OutboxEvent.objects.get(pk=OutboxEvent.objects.get(pk=fee["outbox_event_id"]).pk)
    assert event.topic == "RecallFeeAdjustmentRequested"
    assert RecallFeeAdjustmentRequest.objects.count() == 1
    with pytest.raises(facade.DomainError) as exc:
        facade.request_recall_fee_adjustment(
            recall["recall_id"], "120.50", actor=ctx["admin"], idempotency_key=key("rc-fee-dup"),
        )
    assert exc.value.code == "RECALL_ADJUSTMENT_DUPLICATE_409"
    current = facade.get_drug_recall(recall["recall_id"], actor=ctx["admin"])
    with pytest.raises(facade.DomainError) as exc:
        facade.close_drug_recall(
            recall["recall_id"], expected_version=current["version"], actor=ctx["admin"],
            idempotency_key=key("rc-close-unack"),
        )
    assert exc.value.code == "RECALL_ADJUSTMENT_UNACKED_409"
    fee_ack = facade.ack_recall_fee_adjustment(
        fee["adjustment_request_id"], ack_ref="BILL-ACK-001", actor=ctx["admin"],
        idempotency_key=key("rc-fee-ack"),
    )
    assert fee_ack["status"] == "ACKED" and fee_ack["ack_ref"] == "BILL-ACK-001"
    current = facade.get_drug_recall(recall["recall_id"], actor=ctx["admin"])
    with pytest.raises(facade.DomainError) as exc:
        facade.close_drug_recall(
            recall["recall_id"], expected_version=999, actor=ctx["admin"],
            idempotency_key=key("rc-close-stale"),
        )
    assert exc.value.code == "RECALL_STALE_409"
    closed = facade.close_drug_recall(
        recall["recall_id"], expected_version=current["version"], actor=ctx["admin"],
        idempotency_key="rc-close",
    )
    assert closed["status"] == "CLOSED" and closed["coverage_summary"]["coverage_done"] == 2
    batch.refresh_from_db()
    assert batch.status == "RECALLED"
    with pytest.raises(facade.DomainError) as exc:
        facade.close_drug_recall(
            recall["recall_id"], expected_version=closed["version"], actor=ctx["admin"],
            idempotency_key=key("rc-close-again"),
        )
    assert exc.value.code == "RECALL_ALREADY_CLOSED_409"
    rtable = DrugRecallOrder._meta.db_table
    assert "om_" in _raw_error(
        f'UPDATE "{rtable}" SET recall_no = %s WHERE id = %s',
        ["RCL-TAMPERED", recall["recall_id"].replace("-", "")],
    )
    assert "om_" in _raw_error(
        f'DELETE FROM "{rtable}" WHERE id = %s', [recall["recall_id"].replace("-", "")],
    )


@pytest.mark.django_db(transaction=True)
def test_recall_notice_unacked_close_and_restock_recalled_blocked():
    ctx = setup_med("rn")
    make_catalog("DRUG-N")
    batch = make_batch("DRUG-N", ctx=ctx, batch_no="BN1", on_hand="20")
    recall = facade.create_drug_recall(
        drug_code="DRUG-N", batch_no="BN1", actor=ctx["admin"], idempotency_key=key("rn-create"),
    )
    issued = facade.issue_drug_recall(
        recall["recall_id"], expected_version=recall["version"], actor=ctx["pharmacist"],
        idempotency_key=key("rn-issue"),
    )
    assert issued["coverage_total"] == 1 and issued["coverage_done"] == 1
    notice = facade.dispatch_recall_notice(
        recall["recall_id"], "PHARMACY", "OPD_PHARM", actor=ctx["pharmacist"],
        idempotency_key=key("rn-notice"),
    )
    current = facade.get_drug_recall(recall["recall_id"], actor=ctx["admin"])
    with pytest.raises(facade.DomainError) as exc:
        facade.close_drug_recall(
            recall["recall_id"], expected_version=current["version"], actor=ctx["admin"],
            idempotency_key=key("rn-close-unacked"),
        )
    assert exc.value.code == "RECALL_NOTICE_UNACKED_409"
    facade.ack_recall_notice(
        notice["notice_id"], recipient_ref="OPD_PHARM", ack_token=notice["ack_token"],
        actor=ctx["pharmacist"], idempotency_key=key("rn-ack"),
    )
    current = facade.get_drug_recall(recall["recall_id"], actor=ctx["admin"])
    closed = facade.close_drug_recall(
        recall["recall_id"], expected_version=current["version"], actor=ctx["admin"],
        idempotency_key=key("rn-close"),
    )
    assert closed["status"] == "CLOSED"

    # 正常已发药批次被召回后，普通退药回补必须被阻止
    make_catalog("DRUG-M")
    data = make_dispensed_order(
        ctx, "DRUG-M", dose="10", total_doses=1,
        batches=[make_batch("DRUG-M", ctx=ctx, batch_no="BM1", on_hand="40")],
    )
    m_batch = data["batch"]
    m_batch.refresh_from_db()
    assert m_batch.on_hand == Decimal("30")
    m_recall = facade.create_drug_recall(
        drug_code="DRUG-M", batch_no="BM1", actor=ctx["admin"], idempotency_key=key("m-create"),
    )
    facade.issue_drug_recall(
        m_recall["recall_id"], expected_version=m_recall["version"], actor=ctx["pharmacist"],
        idempotency_key=key("m-issue"),
    )
    line = data["lines"][0]
    ret = facade.request_dispense_return(
        line["line_id"], requested_qty="2", actor=ctx["nurse"], idempotency_key=key("m-ret"),
    )
    recv = facade.receive_return(
        ret["return_id"], received_qty="2", quality_disposition="RESTOCKABLE",
        expected_version=ret["version"], actor=ctx["pharmacist"], idempotency_key=key("m-recv"),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.restock_return(
            recv["return_id"], expected_version=recv["version"], actor=ctx["pharmacist"],
            idempotency_key=key("m-restock"),
        )
    assert exc.value.code == "RESTOCK_BLOCKED_RECALLED_409"
    m_batch.refresh_from_db()
    assert m_batch.on_hand == Decimal("30") and m_batch.status == "RECALLED"
