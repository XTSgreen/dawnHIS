"""渠道退款、部分退独立幂等、404 禁伪造与退费禁发药闸门测试。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from apps.billing import facade
from apps.billing.services.channel_adapter import StaticChannelAdapter
from apps.billing.models import ChargeItem, RefundFreeze, RefundTransaction
from .helpers import key, make_catalog, setup_billing


def _charge(ctx, order_id, code="DRUG-A", qty="1", amount="100.00", key_suffix="c"):
    make_catalog(code, amount, "DRUG")
    return facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=order_id,
        charge_kind="DRUG", catalog_code=code, qty=qty,
        idempotency_key=key(key_suffix), actor=ctx["admin"],
    )


@pytest.mark.django_db(transaction=True)
def test_partial_refund_idempotency_overrefund_and_unknown_not_local_ref():
    ctx = setup_billing("rf")
    order_id = uuid4()
    charge = _charge(ctx, order_id, code="DRUG-R", amount="100.00")
    # 目标药费有效 -> 闸门放行
    allow = facade.assert_order_dispense_billing_eligible(order_id, dispense_qty="1")
    assert allow["allowed"] is True
    assert charge["charge_item_id"] in allow["matched_items"]

    first = facade.request_refund(
        charge_item_id=charge["charge_item_id"], amount="30.00",
        breakdown={"self_pay": "30.00"}, reason="部分退",
        refund_idempotency_key="refund-key-1", actor=ctx["admin"],
    )
    assert first["status"] == "REQUESTED"
    assert first["freeze_state"] == "FROZEN"
    replay = facade.request_refund(
        charge_item_id=charge["charge_item_id"], amount="30.00",
        breakdown={"self_pay": "30.00"}, reason="部分退",
        refund_idempotency_key="refund-key-1", actor=ctx["admin"],
    )
    assert replay["refund_id"] == first["refund_id"] and replay["replayed"] is True
    with pytest.raises(facade.DomainError) as exc:
        facade.request_refund(
            charge_item_id=charge["charge_item_id"], amount="31.00",
            breakdown={"self_pay": "31.00"},
            refund_idempotency_key="refund-key-1", actor=ctx["admin"],
        )
    assert exc.value.code == "BILL_REFUND_KEY_REUSED"
    with pytest.raises(facade.DomainError) as exc:
        facade.request_refund(
            charge_item_id=charge["charge_item_id"], amount="10.00",
            breakdown={"self_pay": "10.00"}, actor=ctx["admin"], idempotency_key="",
        )
    assert exc.value.code == "BILL_REFUND_KEY_REQUIRED"
    with pytest.raises(facade.DomainError) as exc:
        facade.request_refund(
            charge_item_id=charge["charge_item_id"], amount="80.00",
            breakdown={"self_pay": "80.00"}, refund_idempotency_key="refund-key-over",
            actor=ctx["admin"],
        )
    assert exc.value.code == "BILL_REFUND_EXCEEDS_PAYABLE"
    with pytest.raises(facade.DomainError) as exc:
        facade.request_refund(
            charge_item_id=charge["charge_item_id"], amount="10.00",
            breakdown={"self_pay": "8.00"}, refund_idempotency_key="refund-key-bd",
            actor=ctx["admin"],
        )
    assert exc.value.code == "BILL_REFUND_BREAKDOWN_INVALID"

    # 无适配器/凭据不可伪造 SUBMITTED 或渠道结果
    with pytest.raises(facade.DomainError) as exc:
        facade.submit_refund(
            refund_id=first["refund_id"], provider_status="SUCCESS",
            channel_refund_no="CH-FAKE", actor=ctx["admin"],
        )
    assert exc.value.code == "BILL_CHANNEL_CREDENTIAL_REQUIRED"
    # 提交并收到 404/UNKNOWN：保持 UNKNOWN，严禁 LOCAL-REF 本地成功凭证
    submitted = facade.submit_refund(
        refund_id=first["refund_id"], actor=ctx["admin"],
        adapter=StaticChannelAdapter(refund_submit=lambda r, p: {
            "status": "ACCEPTED", "channel_refund_no": "CH-REF-001",
        }),
    )
    assert submitted["status"] == "SUBMITTED"
    with pytest.raises(facade.DomainError) as exc:
        facade.query_refund(
            refund_id=first["refund_id"], actor=ctx["admin"],
            adapter=StaticChannelAdapter(refund_query=lambda r, p: {
                "status": "UNKNOWN", "channel_refund_no": "CH-REF-001",
            }),
        )
    assert exc.value.code == "BILL_EXTERNAL_UNKNOWN" and exc.value.status_code == 202
    row = RefundTransaction.objects.get(pk=first["refund_id"])
    assert row.status == "UNKNOWN" and row.status != "SUCCESS"
    assert not row.channel_refund_no or "LOCAL-REF" not in row.channel_refund_no
    assert RefundFreeze.objects.get(refund=row).status == "FROZEN"
    with pytest.raises(facade.DomainError) as exc:
        facade.query_refund(
            refund_id=first["refund_id"], actor=ctx["admin"],
            adapter=StaticChannelAdapter(refund_query=lambda r, p: {
                "status": "SUCCESS", "channel_refund_no": "LOCAL-REF-FAKE",
            }),
        )
    assert exc.value.code == "BILL_REFUND_LOCAL_VOUCHER_FORBIDDEN"
    row.refresh_from_db()
    assert row.status == "UNKNOWN"

    # 权威成功结果：SUCCESS、冻结核销、不反写原 ChargeItem 状态
    success = facade.query_refund(
        refund_id=first["refund_id"], actor=ctx["admin"],
        adapter=StaticChannelAdapter(refund_query=lambda r, p: {
            "status": "SUCCESS", "channel_refund_no": "CH-REF-001", "amount": "30.00",
        }),
    )
    assert success["status"] == "SUCCESS"
    assert success["freeze_state"] == "CAPTURED"
    original = ChargeItem.objects.get(pk=charge["charge_item_id"])
    assert original.status == "POSTED"
    state = facade.get_state(ctx["encounter_id"], actor=ctx["admin"])
    assert state["total_refund"] == "30.00"
    assert state["has_refunded_drug_items"] is True

    # SUCCESS 后不可回退；冻结不可释放；不可超退剩余 70
    again = facade.query_refund(
        refund_id=first["refund_id"], actor=ctx["admin"],
    )
    assert again["status"] == "SUCCESS"
    with pytest.raises(facade.DomainError) as exc:
        facade.freeze_release(refund_id=first["refund_id"], actor=ctx["admin"])
    assert exc.value.code == "BILL_REFUND_TERMINAL_SUCCESS"
    with pytest.raises(facade.DomainError) as exc:
        facade.request_refund(
            charge_item_id=charge["charge_item_id"], amount="70.01",
            breakdown={"self_pay": "70.01"}, refund_idempotency_key="refund-key-big",
            actor=ctx["admin"],
        )
    assert exc.value.code == "BILL_REFUND_EXCEEDS_PAYABLE"


@pytest.mark.django_db(transaction=True)
def test_refund_dispense_gate_blocks_refunded_and_unrelated_item_substitution():
    ctx = setup_billing("gt")
    order_id = uuid4()
    target = _charge(ctx, order_id, code="DRUG-G", amount="100.00")
    # 无关的其他有效费用（其他订单 + 其他 kind）绝不参与匹配
    unrelated_order = uuid4()
    make_catalog("SERVICE-X", "200.00", "SERVICE")
    facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=unrelated_order,
        charge_kind="SERVICE", catalog_code="SERVICE-X", qty="1",
        idempotency_key=key("svc-unrelated"), actor=ctx["admin"],
    )
    facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
        charge_kind="SERVICE", catalog_code="SERVICE-X", qty="1",
        idempotency_key=key("svc"), actor=ctx["admin"],
    )
    ref = facade.request_refund(
        charge_item_id=target["charge_item_id"], amount="100.00",
        breakdown={"self_pay": "100.00"}, refund_idempotency_key="full-refund",
        actor=ctx["admin"],
    )
    facade.submit_refund(
        refund_id=ref["refund_id"], actor=ctx["admin"],
        adapter=StaticChannelAdapter(refund_submit=lambda r, p: {
            "status": "ACCEPTED", "channel_refund_no": "CH-FULL-1",
        }),
    )
    facade.query_refund(
        refund_id=ref["refund_id"], actor=ctx["admin"],
        adapter=StaticChannelAdapter(refund_query=lambda r, p: {
            "status": "SUCCESS", "channel_refund_no": "CH-FULL-1", "amount": "100.00",
        }),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.assert_order_dispense_billing_eligible(order_id)
    assert exc.value.code == "BILL_DISPENSE_BLOCKED_REFUNDED"
    assert exc.value.status_code == 409
    # 目标缺失：即使存在其他有效费用也拒绝，绝不顶替
    with pytest.raises(facade.DomainError) as exc:
        facade.assert_order_dispense_billing_eligible(uuid4())
    assert exc.value.code == "BILL_DISPENSE_UNPAID"


@pytest.mark.django_db(transaction=True)
def test_failed_refund_keeps_failed_and_unknown_gate_blocks_partial():
    ctx = setup_billing("rf2")
    order_id = uuid4()
    charge = _charge(ctx, order_id, code="DRUG-F", amount="100.00")
    req = facade.request_refund(
        charge_item_id=charge["charge_item_id"], amount="40.00",
        breakdown={"self_pay": "40.00"}, refund_idempotency_key="k-fail",
        actor=ctx["admin"],
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.submit_refund(
            refund_id=req["refund_id"], actor=ctx["admin"],
            adapter=StaticChannelAdapter(refund_submit=lambda r, p: {
                "status": "FAILED", "provider_status": "FAILED",
            }),
        )
    assert exc.value.code == "BILL_EXTERNAL_UNKNOWN" and exc.value.status_code == 202
    row = RefundTransaction.objects.get(pk=req["refund_id"])
    assert row.status == "FAILED"
    assert RefundFreeze.objects.get(refund=row).status == "RELEASED"
    with pytest.raises(facade.DomainError) as exc:
        facade.query_refund(
            refund_id=req["refund_id"], actor=ctx["admin"],
            adapter=StaticChannelAdapter(refund_query=lambda r, p: {
                "status": "SUCCESS", "channel_refund_no": "CH-NEW", "amount": "40.00",
            }),
        )
    assert exc.value.code == "BILL_REFUND_FAILED_NO_RETRY"
    # 另一笔部分退成功后再发药：冻结/部分退按闸门规则阻断
    second = facade.request_refund(
        charge_item_id=charge["charge_item_id"], amount="20.00",
        breakdown={"self_pay": "20.00"}, refund_idempotency_key="k-part",
        actor=ctx["admin"],
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.assert_order_dispense_billing_eligible(
            order_id, drug_lines=[{"order_line_id": None, "amount": "10.00", "qty": "1"}],
        )
    assert exc.value.code == "BILL_DISPENSE_BLOCKED_REFUNDED"
    # 解冻释放后可重试
    facade.freeze_release(refund_id=second["refund_id"], reason="渠道失败释放",
                          actor=ctx["admin"])
    state = facade.get_state(ctx["encounter_id"], actor=ctx["admin"])
    assert state["total_refund"] == "0.00"
    assert state["total_charge"] == "100.00"
