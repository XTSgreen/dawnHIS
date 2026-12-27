"""全量发药省略 qty 时资金闸门按医嘱待发数量校验覆盖回归测试。"""

from __future__ import annotations

import pytest

from apps.billing import facade as billing
from apps.gateway.services.dispense_orchestrator import dispense_with_billing_gate
from apps.gateway.tests.test_gateway_integration import _prepare_dispense_case
from apps.orders_med.models import PharmacyDispense
from dawn_his.exceptions import DomainError


@pytest.mark.django_db(transaction=True)
def test_full_dispense_without_qty_uses_order_remaining_for_gate():
    bad = _prepare_dispense_case("qtybad", charge_qty="1")
    billing.settle_charge(
        bad["charge"]["charge_item_id"], actor=bad["admin"],
        idempotency_key="qtybad-settle",
    )
    with pytest.raises(DomainError) as exc:
        dispense_with_billing_gate(
            bad["pharmacist"], bad["order"]["order_id"], warehouse_id="OPD_PHARM",
            idempotency_key="qtybad-dispense",
        )
    assert exc.value.code == "BILL_DISPENSE_AMOUNT_UNCOVERED"
    assert exc.value.status_code == 409
    bad["batch"].refresh_from_db()
    assert bad["batch"].on_hand == 100
    assert PharmacyDispense.objects.filter(order_id=bad["order"]["order_id"]).count() == 0

    ok = _prepare_dispense_case("qtyok")
    billing.settle_charge(
        ok["charge"]["charge_item_id"], actor=ok["admin"],
        idempotency_key="qtyok-settle",
    )
    result = dispense_with_billing_gate(
        ok["pharmacist"], ok["order"]["order_id"], warehouse_id="OPD_PHARM",
        idempotency_key="qtyok-dispense",
    )
    assert result["billing_gate"]["allowed"] is True
    assert result["total_qty"] == "10.0000"
    ok["batch"].refresh_from_db()
    assert ok["batch"].on_hand == 90


@pytest.mark.django_db(transaction=True)
def test_partial_then_supplemental_full_dispense_without_qty_matches_gate_remaining():
    case = _prepare_dispense_case("qtyresume")
    billing.settle_charge(
        case["charge"]["charge_item_id"], actor=case["admin"],
        idempotency_key="qtyresume-settle",
    )
    first = dispense_with_billing_gate(
        case["pharmacist"], case["order"]["order_id"], warehouse_id="OPD_PHARM",
        qty="3", partial=True, idempotency_key="qtyresume-partial",
    )
    assert first["total_qty"] == "3.0000"
    second = dispense_with_billing_gate(
        case["pharmacist"], case["order"]["order_id"], warehouse_id="OPD_PHARM",
        idempotency_key="qtyresume-full",
    )
    assert second["billing_gate"]["allowed"] is True
    assert second["total_qty"] == "7.0000"
    case["batch"].refresh_from_db()
    assert case["batch"].on_hand == 90
