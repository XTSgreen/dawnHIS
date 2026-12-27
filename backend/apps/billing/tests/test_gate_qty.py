"""资金闸门不得因 qty=None 跳过数量覆盖校验回归测试。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from apps.billing import facade
from .helpers import key, make_catalog, setup_billing


@pytest.mark.django_db(transaction=True)
def test_gate_without_quantity_rejects_when_order_qty_unresolvable():
    ctx = setup_billing("gq")
    order_id = uuid4()
    make_catalog("DRUG-Q", "10.00", "DRUG")
    facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=order_id,
        charge_kind="DRUG", catalog_code="DRUG-Q", qty="1",
        idempotency_key=key("gq-charge"), actor=ctx["admin"],
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.assert_order_dispense_billing_eligible(order_id)
    assert exc.value.code == "BILL_DISPENSE_QTY_REQUIRED"
    assert exc.value.status_code == 409
    allowed = facade.assert_order_dispense_billing_eligible(order_id, dispense_qty="1")
    assert allowed["allowed"] is True
