"""医保对账优先采信受信渠道验签金额、禁止手工金额覆盖回归测试。"""

from __future__ import annotations

import pytest

from apps.billing import facade
from apps.billing.models import InsuranceSettlement, SettlementReconciliation
from apps.billing.services.channel_adapter import StaticChannelAdapter
from .helpers import setup_billing


@pytest.mark.django_db(transaction=True)
def test_reconcile_uses_verified_channel_amount_over_manual_entry():
    ctx = setup_billing("cr3")
    facade.submit_settlement(
        encounter_id=ctx["encounter_id"], settle_no="ST-CR3",
        external_request_no="EXT-CR3", total_amount="100.00",
        fund_pay="60.00", personal_account_pay="25.00", self_pay="15.00",
        actor=ctx["cashier"],
    )
    accepted = StaticChannelAdapter(insurance=lambda s, p: {
        "status": "ACCEPTED", "channel_trade_no": "CH-CR3", "amount": "100.00",
    })
    facade.handle_callback(
        settle_no="ST-CR3", status="ACCEPTED", callback_no="CB-CR3",
        adapter=accepted, actor=ctx["cashier"],
    )
    assert InsuranceSettlement.objects.get(settle_no="ST-CR3").status == "ACCEPTED"
    mismatch = StaticChannelAdapter(insurance=lambda s, p: {
        "status": "SUCCESS", "channel_trade_no": "CH-CR3", "amount": "80.00",
    })
    with pytest.raises(facade.DomainError) as exc:
        facade.reconcile_settlement(
            settle_no="ST-CR3", actual_amount="100.00", batch_no="B-CR3",
            actor=ctx["cashier"], adapter=mismatch,
        )
    assert exc.value.code == "INS_RECONCILE_VARIANCE"
    assert InsuranceSettlement.objects.get(settle_no="ST-CR3").status == "ACCEPTED"
    rec = SettlementReconciliation.objects.get(settle_no="ST-CR3", batch_no="B-CR3")
    assert rec.result == "VARIANCE" and str(rec.actual_amount) == "80.00"
