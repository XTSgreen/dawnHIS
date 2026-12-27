"""医保/退费渠道 HMAC 凭据、防重放与缺结果待确认回归测试。"""

from __future__ import annotations

import pytest
from django.test import override_settings

from apps.billing import facade
from apps.billing.models import InsuranceSettlement
from apps.billing.services.channel_adapter import sign_channel_payload
from .helpers import key, make_catalog, setup_billing

SECRET = "channel-hmac-secret-for-test"


def _signed(payload):
    return {**payload, **sign_channel_payload(SECRET, payload)}


@override_settings(BILLING_CHANNEL_HMAC_SECRET=SECRET)
@pytest.mark.django_db(transaction=True)
def test_signed_insurance_callback_reconcile_and_refund_progression():
    ctx = setup_billing("chg")
    facade.submit_settlement(
        encounter_id=ctx["encounter_id"], settle_no="ST-HMAC-1",
        external_request_no="EXT-HMAC-1", total_amount="80.00",
        fund_pay="60.00", self_pay="20.00", actor=ctx["cashier"],
    )
    callback_payload = {
        "settle_no": "ST-HMAC-1", "status": "ACCEPTED", "callback_no": "CB-HMAC-1",
        "channel_trade_no": "TRADE-HMAC-1", "amount": "80.00",
    }
    signed_callback = _signed(callback_payload)
    accepted = facade.handle_callback(**signed_callback, actor=ctx["cashier"])
    assert accepted["status"] == "ACCEPTED"
    # 重放同一签名被拒绝
    with pytest.raises(facade.DomainError) as exc:
        facade.handle_callback(**signed_callback, actor=ctx["cashier"])
    assert exc.value.code == "BILL_CHANNEL_CREDENTIAL_REQUIRED"

    # 渠道未返回金额不得封为 RECONCILED
    pending_payload = {
        "settle_no": "ST-HMAC-1", "status": "SUCCESS",
        "channel_trade_no": "TRADE-HMAC-1",
    }
    with pytest.raises(facade.DomainError) as exc:
        facade.reconcile_settlement(**_signed(pending_payload), actor=ctx["cashier"])
    assert exc.value.code == "INS_RECONCILE_PENDING_CONFIRM"
    assert InsuranceSettlement.objects.get(settle_no="ST-HMAC-1").status == "ACCEPTED"

    reconcile_payload = {
        "settle_no": "ST-HMAC-1", "status": "SUCCESS", "batch_no": "B-HMAC-1",
        "channel_trade_no": "TRADE-HMAC-1", "actual_amount": "80.00",
    }
    reconciled = facade.reconcile_settlement(
        **_signed(reconcile_payload), actor=ctx["cashier"],
    )
    assert reconciled["status"] == "RECONCILED"

    make_catalog("DRUG-HMAC", "50.00", "DRUG")
    from uuid import uuid4
    charge = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
        charge_kind="DRUG", catalog_code="DRUG-HMAC", qty="1",
        idempotency_key=key("chg-charge"), actor=ctx["admin"],
    )
    refund = facade.request_refund(
        charge_item_id=charge["charge_item_id"], amount="50.00",
        breakdown={"self_pay": "50.00"}, refund_idempotency_key=key("chg-refund"),
        actor=ctx["admin"],
    )
    submit_payload = {
        "refund_id": refund["refund_id"], "status": "ACCEPTED",
        "channel_refund_no": "CH-HMAC-1",
    }
    submitted = facade.submit_refund(**_signed(submit_payload), actor=ctx["admin"])
    assert submitted["status"] == "SUBMITTED"
    query_payload = {
        "refund_id": refund["refund_id"], "status": "SUCCESS",
        "channel_refund_no": "CH-HMAC-1", "amount": "50.00",
    }
    success = facade.query_refund(**_signed(query_payload), actor=ctx["admin"])
    assert success["status"] == "SUCCESS"
