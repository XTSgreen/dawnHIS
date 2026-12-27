"""医嘱执行确认证据核验：真实 MAR/发药、标本状态与拒收硬阻断测试。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from apps.billing import facade
from apps.billing.services.channel_adapter import StaticChannelAdapter
from apps.billing.models import ExecutionEvidenceCheck
from apps.orders_med import facade as orders
from .helpers import (
    key, make_applied_specimen, make_catalog, make_collected_specimen,
    make_dispensed_order, make_order, make_rejected_specimen, setup_billing,
)


@pytest.mark.django_db(transaction=True)
def test_medication_execution_requires_real_mar_or_dispense_evidence():
    ctx = setup_billing("ex1")
    empty_order = make_order(ctx, drug_code="DRUG-E1")
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_order_execution_evidence(
            empty_order["order_id"], execution_type="MEDICATION", actor=ctx["nurse"],
        )
    assert exc.value.code == "BILL_EXECUTION_EVIDENCE_MISSING"
    assert ExecutionEvidenceCheck.objects.filter(
        order_id=empty_order["order_id"], decision="DENY"
    ).exists()
    # 停嘱后拒绝
    stopped = orders.discontinue_order(
        empty_order["order_id"], reason_code="CLINICAL_CHANGE",
        expected_version=orders.get_order(empty_order["order_id"], actor=ctx["doc"])["version"],
        actor=ctx["doc"], idempotency_key=key("stop"),
    )
    assert stopped["status"] == "DISCONTINUED"
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_order_execution_evidence(
            empty_order["order_id"], execution_type="MEDICATION", actor=ctx["nurse"],
        )
    assert exc.value.code == "BILL_ORDER_STOPPED"

    dispensed = make_dispensed_order(ctx, drug_code="DRUG-E2")
    ok = facade.verify_order_execution_evidence(
        dispensed["order"]["order_id"], execution_type="MEDICATION",
        actor=ctx["nurse"], idempotency_key="exec-med-1",
    )
    assert ok["allowed"] is True and ok["decision"] == "ALLOW"
    replay = facade.verify_order_execution_evidence(
        dispensed["order"]["order_id"], execution_type="MEDICATION",
        actor=ctx["nurse"], idempotency_key="exec-med-1",
    )
    assert replay["check_id"] == ok["check_id"] and replay["replayed"] is True
    assert ExecutionEvidenceCheck.objects.filter(pk=ok["check_id"], decision="ALLOW").exists()


@pytest.mark.django_db(transaction=True)
def test_lab_execution_rejects_rejected_specimen_and_missing_evidence():
    ctx = setup_billing("ex2")
    order = make_order(ctx, drug_code="DRUG-L1")
    order_id = order["order_id"]
    # 尚无标本 -> 缺失证据
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_order_execution_evidence(
            order_id, execution_type="LAB", actor=ctx["tech"],
        )
    assert exc.value.code == "BILL_EXECUTION_EVIDENCE_MISSING"
    # 仅申请未采集 -> 仍缺真实采集证据
    make_applied_specimen(ctx, order_id=order_id)
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_order_execution_evidence(
            order_id, execution_type="LAB", actor=ctx["tech"],
        )
    assert exc.value.code == "BILL_EXECUTION_EVIDENCE_MISSING"
    # 已拒收标本 -> 硬阻断 BILL_SPECIMEN_REJECTED（即使有重采替代/其他有效标本）
    rejected = make_rejected_specimen(ctx, order_id=order_id)
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_order_execution_evidence(
            order_id, execution_type="LAB", specimen_id=rejected["specimen_id"],
            actor=ctx["tech"],
        )
    assert exc.value.code == "BILL_SPECIMEN_REJECTED" and exc.value.status_code == 409
    with pytest.raises(facade.DomainError) as exc:
        facade.assert_specimen_not_rejected(
            order_id, specimen_id=rejected["specimen_id"], actor=ctx["tech"],
        )
    assert exc.value.code == "BILL_SPECIMEN_REJECTED"
    assert ExecutionEvidenceCheck.objects.filter(
        order_id=order_id, reason_code="BILL_SPECIMEN_REJECTED"
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_collected_specimen_allows_lab_and_funding_gate_blocks_refunded_charge():
    ctx = setup_billing("ex3")
    order = make_order(ctx, drug_code="DRUG-L2")
    order_id = order["order_id"]
    spec = make_collected_specimen(ctx, order_id=order_id)
    ok = facade.verify_order_execution_evidence(
        order_id, execution_type="LAB", specimen_id=spec["specimen_id"],
        actor=ctx["tech"], idempotency_key="lab-ok-1",
    )
    assert ok["allowed"] is True and ok["specimen_status"] == "COLLECTED"

    # 需计费执行：目标药费全额退款后资金闸门阻断
    make_catalog("DRUG-L2", "50.00", "DRUG")
    charge = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=order_id,
        charge_kind="DRUG", catalog_code="DRUG-L2", qty="1",
        idempotency_key=key("charge"), actor=ctx["admin"],
    )
    refund = facade.request_refund(
        charge_item_id=charge["charge_item_id"], amount="50.00",
        breakdown={"self_pay": "50.00"}, refund_idempotency_key="ex-full",
        actor=ctx["admin"],
    )
    facade.submit_refund(
        refund_id=refund["refund_id"], actor=ctx["admin"],
        adapter=StaticChannelAdapter(refund_submit=lambda r, p: {
            "status": "ACCEPTED", "channel_refund_no": "CH-EX-1",
        }),
    )
    facade.query_refund(
        refund_id=refund["refund_id"], actor=ctx["admin"],
        adapter=StaticChannelAdapter(refund_query=lambda r, p: {
            "status": "SUCCESS", "channel_refund_no": "CH-EX-1", "amount": "50.00",
        }),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_order_execution_evidence(
            order_id, execution_type="MEDICATION", actor=ctx["nurse"],
            require_funding=True,
        )
    assert exc.value.code == "BILL_EXECUTION_EVIDENCE_MISSING"
