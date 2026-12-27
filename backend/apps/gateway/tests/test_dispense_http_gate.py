"""旧直连发药 HTTP 入口强制资金闸门与部分发药编排回归测试。"""

from __future__ import annotations

import pytest
from rest_framework.test import APIClient

from apps.billing import facade as billing
from apps.gateway.tests.test_gateway_integration import _auth, _prepare_dispense_case
from apps.orders_med.models import PharmacyDispense

pytestmark = pytest.mark.django_db(transaction=True)


def test_legacy_dispense_http_routes_use_billing_gate_and_partial():
    ok = _prepare_dispense_case("httpok")
    refund = billing.request_refund(
        charge_item_id=ok["charge"]["charge_item_id"], amount="50.00",
        breakdown={"self_pay": "50.00"}, reason="冻结测试",
        refund_idempotency_key="http-freeze", actor=ok["admin"],
    )
    client = APIClient()
    client.force_authenticate(ok["pharmacist"])
    blocked = client.post(
        f"/api/v3/orders-med/orders/{ok['order']['order_id']}/dispense",
        {"qty": "10"}, format="json", HTTP_IDEMPOTENCY_KEY="http-dispense-1",
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "BILL_DISPENSE_BLOCKED_REFUNDED"
    assert PharmacyDispense.objects.filter(order_id=ok["order"]["order_id"]).count() == 0
    ok["batch"].refresh_from_db()
    assert ok["batch"].on_hand == 100

    billing.freeze_release(
        refund_id=refund["refund_id"], reason="释放后重试", actor=ok["admin"],
    )
    done = client.post(
        f"/api/v3/orders-med/orders/{ok['order']['order_id']}/dispense",
        {"qty": "1"}, format="json", HTTP_IDEMPOTENCY_KEY="http-dispense-2",
    )
    assert done.status_code == 201 and done.json()["billing_gate"]["allowed"] is True

    partial = _prepare_dispense_case("httppart")
    resp = client.post(
        f"/api/v3/orders-med/orders/{partial['order']['order_id']}/partial-dispense",
        {"qty": "1"}, format="json", HTTP_IDEMPOTENCY_KEY="http-partial-1",
    )
    assert resp.status_code == 201
    assert resp.json()["billing_gate"]["allowed"] is True
    assert PharmacyDispense.objects.filter(order_id=partial["order"]["order_id"]).count() == 1
