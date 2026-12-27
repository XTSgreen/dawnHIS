"""REST /api/v3/orders-med/ 认证、越权、幂等、If-Match、安全字段与隐私测试。"""

from __future__ import annotations

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing import facade as billing
from apps.billing.models import FeeCatalogItem
from apps.kernel.models import AuditLog, EventLog, OutboxEvent
from apps.orders_med import facade
from .helpers import (
    STRONG, key, make_active_order, make_batch, make_catalog, make_plans, setup_med,
)

BASE = "/api/v3/orders-med"


def _client(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def _call(client, method, path, data=None, *, key_value=None, if_match=None, password=None,
          expect=200):
    kwargs = {"format": "json"} if data is not None else {}
    if data is not None:
        kwargs["data"] = data
    if key_value is not None:
        kwargs["HTTP_IDEMPOTENCY_KEY"] = key_value
    if if_match is not None:
        kwargs["HTTP_IF_MATCH"] = str(if_match)
    if password is not None:
        kwargs["HTTP_X_REAUTH_PASSWORD"] = password
    response = getattr(client, method)(BASE + path, **kwargs)
    assert response.status_code == expect, (response.status_code, response.content)
    return response.json()


@pytest.mark.django_db(transaction=True)
def test_rest_orders_pharmacy_admin_auth_idempotency_if_match_and_privacy():
    ctx = setup_med("api")
    make_catalog("DRUG-API")
    make_batch("DRUG-API", ctx=ctx, batch_no="B1", on_hand="50")
    anon = APIClient()
    doc = _client(ctx["doc"])
    other = _client(ctx["other_doc"])
    nurse = _client(ctx["nurse"])
    pharm = _client(ctx["pharmacist"])
    body = {
        "encounter_id": ctx["encounter_id"], "drug_code": "DRUG-API", "dose": "10",
        "freq_code": "TEMP", "total_doses": 1,
    }
    assert anon.post(f"{BASE}/orders", body, format="json").status_code == 401
    _call(nurse, "post", "/orders", body, key_value="api-o-nurse", expect=403)
    _call(other, "post", "/orders", body, key_value="api-o-other", expect=403)
    draft = _call(doc, "post", "/orders", body, key_value="api-order", expect=201)
    assert draft["status"] == "DRAFT" and draft["version"] == 0
    replay = _call(doc, "post", "/orders", body, key_value="api-order", expect=201)
    assert replay["order_id"] == draft["order_id"]
    mismatch = _call(
        doc, "post", "/orders", {**body, "dose": "11"}, key_value="api-order", expect=409,
    )
    assert mismatch["code"] == "IDEMPOTENCY_MISMATCH_409"
    order_id = draft["order_id"]
    _call(doc, "post", f"/orders/{order_id}/verify", {}, key_value="api-v-nomat", expect=428)
    _call(
        other, "post", f"/orders/{order_id}/verify", {}, if_match=0,
        key_value="api-v-other", expect=403,
    )
    verified = _call(
        doc, "post", f"/orders/{order_id}/verify", {"opinion": "同意"}, if_match=0,
        key_value="api-verify", expect=200,
    )
    assert verified["status"] == "VERIFIED" and verified["version"] == 1
    replay_v = _call(
        doc, "post", f"/orders/{order_id}/verify", {"opinion": "同意"}, if_match=0,
        key_value="api-verify", expect=200,
    )
    assert replay_v["version"] == 1
    activated = _call(
        doc, "post", f"/orders/{order_id}/activate", {}, if_match=1,
        key_value="api-activate", expect=200,
    )
    assert activated["status"] == "ACTIVE" and activated["version"] == 2
    plans = _call(
        doc, "post", f"/orders/{order_id}/plans", {}, key_value="api-plans", expect=201,
    )
    plan_id = plans["plan_ids"][0]
    assert plans["plans"][0]["status"] == "READY"
    _call(nurse, "post", f"/orders/{order_id}/review", {"decision": "APPROVED"},
          if_match=2, key_value="api-rev-nurse", expect=403)
    reviewed = _call(
        pharm, "post", f"/orders/{order_id}/review", {"decision": "APPROVED"},
        if_match=2, key_value="api-review", expect=200,
    )
    assert reviewed["review_status"] == "APPROVED" and reviewed["version"] == 3
    _call(other, "get", f"/orders/{order_id}", expect=403)
    assert _call(doc, "get", f"/orders/{order_id}")["order_id"] == order_id
    assert anon.get(f"{BASE}/orders/{order_id}").status_code == 401
    # 发药 HTTP 入口统一经资金闸门编排：先入账目标药费
    from decimal import Decimal
    FeeCatalogItem.objects.create(
        code="DRUG-API", name="DRUG-API", charge_kind="DRUG",
        unit_price=Decimal("10.00"), is_active=True, version=1,
    )
    billing.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=order_id,
        charge_kind="DRUG", catalog_code="DRUG-API", qty="10",
        idempotency_key=key("api-charge"), actor=ctx["admin"],
    )
    dispensed = _call(
        pharm, "post", f"/orders/{order_id}/dispense", {"qty": "10"},
        key_value="api-dispense", expect=201,
    )
    assert dispensed["lines"][0]["batch_no"] == "B1"
    replay_d = _call(
        pharm, "post", f"/orders/{order_id}/dispense", {"qty": "10"},
        key_value="api-dispense", expect=201,
    )
    assert replay_d["dispense_id"] == dispensed["dispense_id"]
    _call(
        pharm, "post", f"/orders/{order_id}/dispense", {"qty": "5"},
        key_value="api-dispense", expect=409,
    )
    assert anon.get(f"{BASE}/dispenses/{dispensed['dispense_id']}").status_code == 401
    assert _call(pharm, "get", f"/dispenses/{dispensed['dispense_id']}")["lines"]
    admin_body = {
        "plan_id": plan_id, "order_id": order_id, "patient_no": ctx["mrn"],
        "batch_no": "B1", "dose_given": "10", "route": "PO",
    }
    bad_time = _call(
        nurse, "post", "/medication-administrations/execute",
        {**admin_body, "administered_at": timezone.now().isoformat()},
        key_value="api-admin-time", expect=422,
    )
    assert bad_time["code"] == "TIME_FIELD_FORBIDDEN_422"
    bad_retro = _call(
        nurse, "post", "/medication-administrations/execute",
        {**admin_body, "is_retrospective": True}, key_value="api-admin-retro", expect=422,
    )
    assert bad_retro["code"] == "TIME_FIELD_FORBIDDEN_422"
    executed = _call(
        nurse, "post", "/medication-administrations/execute", admin_body,
        key_value="api-admin", expect=201,
    )
    assert executed["status"] == "EXECUTED"
    replay_a = _call(
        nurse, "post", "/medication-administrations/execute", admin_body,
        key_value="api-admin", expect=201,
    )
    assert replay_a["mar_id"] == executed["mar_id"]
    assert _call(nurse, "get", f"/medication-administrations/{executed['mar_id']}")["mar_id"]
    # 响应/审计/事件/Outbox 不含患者隐私姓名
    secrets = [ctx["patient_name"], "患者隐私姓名"]
    dump = " ".join(str(item) for item in [draft, verified, reviewed, dispensed, executed])
    ledger_dump = " ".join([
        str(list(AuditLog.objects.values_list("detail_json", flat=True))),
        str(list(EventLog.objects.values_list("payload_json", flat=True))),
        str(list(OutboxEvent.objects.values_list("payload_json", flat=True))),
    ])
    for secret in secrets:
        assert secret not in dump
        assert secret not in ledger_dump


@pytest.mark.django_db(transaction=True)
def test_rest_skin_test_and_override_approval_security():
    ctx = setup_med("api2")
    make_catalog("DRUG-SK", requires_skin_test=True)
    order = make_active_order(ctx, "DRUG-SK", freq_code="TEMP", total_doses=1)
    plan = make_plans(ctx, order["order_id"])["plans"][0]
    nurse = _client(ctx["nurse"])
    nurse2 = _client(ctx["nurse2"])
    doc = _client(ctx["doc"])
    anon = APIClient()
    ordered = _call(
        nurse, "post", "/skin-tests/order", {"plan_id": plan["plan_id"]},
        key_value="api-skin-order", expect=201,
    )
    skin_id = ordered["skin_test_id"]
    gate_block = _call(
        nurse, "post", "/skin-tests/gate", {"plan_id": plan["plan_id"]},
        key_value="api-gate-block", expect=409,
    )
    assert gate_block["code"] == "SKIN_TEST_NOT_COMPLETED_409"
    recorded = _call(
        nurse, "post", f"/skin-tests/{skin_id}/record", {"result": "NEGATIVE"},
        key_value="api-skin-record", expect=200,
    )
    assert recorded["status"] == "ORDERED"
    first = _call(
        nurse, "post", f"/skin-tests/{skin_id}/dual-sign", {}, key_value="api-sign-a",
        password=STRONG, expect=200,
    )
    assert first["status"] == "ORDERED" and first["signer_slot"] == "A"
    second = _call(
        nurse2, "post", f"/skin-tests/{skin_id}/dual-sign", {}, key_value="api-sign-b",
        password=STRONG, expect=200,
    )
    assert second["status"] == "COMPLETED" and second["result"] == "NEGATIVE"
    gate_ok = _call(
        nurse, "post", "/skin-tests/gate", {"plan_id": plan["plan_id"]},
        key_value="api-gate-ok", expect=200,
    )
    assert gate_ok["allowed"] is True

    token_body = {
        "patient_id": order["patient_id"], "encounter_id": order["encounter_id"],
        "order_id": order["order_id"], "plan_id": plan["plan_id"],
        "override_type": "WINDOW_OVERRIDE", "reason_code": "CLINICAL_NECESSITY",
        "requester_id": str(ctx["nurse"].pk), "ttl_seconds": 300,
    }
    bad_field = _call(
        doc, "post", "/override-approvals", {**token_body, "approver_id": str(ctx["doc"].pk)},
        key_value="api-ov-bad", password=STRONG, expect=400,
    )
    assert bad_field["code"] == "OVERRIDE_INPUT_INVALID_400"
    _call(
        nurse, "post", "/override-approvals", token_body, key_value="api-ov-nurse",
        password=STRONG, expect=403,
    )
    _call(
        doc, "post", "/override-approvals", token_body, key_value="api-ov-badpw",
        password="wrong", expect=403,
    )
    issued = _call(
        doc, "post", "/override-approvals", token_body, key_value="api-ov-ok",
        password=STRONG, expect=201,
    )
    assert issued["status"] == "ISSUED" and issued["approval_token"]
    replay = _call(
        doc, "post", "/override-approvals", token_body, key_value="api-ov-ok",
        password=STRONG, expect=201,
    )
    assert replay["approval_no"] == issued["approval_no"]
    assert "approval_token" not in replay
    detail = _call(doc, "get", f"/override-approvals/{issued['approval_no']}", expect=200)
    assert detail["status"] == "ISSUED"
    assert anon.get(f"{BASE}/override-approvals/{issued['approval_no']}").status_code == 401
    assert facade.get_override_approval(
        issued["approval_no"], actor=ctx["doc"],
    )["approval_no"] == issued["approval_no"]
