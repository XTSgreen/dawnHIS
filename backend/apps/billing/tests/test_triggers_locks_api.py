"""全局锁序、模块边界、触发器与 REST API 鉴权/越权测试。"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from django.db import DatabaseError, connection, transaction
from rest_framework.test import APIClient

from apps.billing import facade
from apps.billing.models import ChargeItem, RefundTransaction
from apps.kernel import facade as kernel
from apps.kernel.locking import LockOrderViolationError
from .helpers import key, make_catalog, setup_billing

BASE = "/api/v3/billing"


def _client(user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user)
    return client


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_lock_order_guard_and_charge_item_immutability():
    ctx = setup_billing("lk")
    make_catalog("DRUG-LK", "100.00", "DRUG")
    charge = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
        charge_kind="DRUG", catalog_code="DRUG-LK", qty="1",
        idempotency_key="lk-charge", actor=ctx["admin"],
    )
    req = facade.request_refund(
        charge_item_id=charge["charge_item_id"], amount="10.00",
        breakdown={"self_pay": "10.00"}, refund_idempotency_key="lk-ref",
        actor=ctx["admin"],
    )
    # L11 RefundTransaction 后再锁 L10 ChargeItem 属逆序，必须毒化事务
    with pytest.raises(LockOrderViolationError) as exc:
        with transaction.atomic():
            kernel.lock_one(RefundTransaction, req["refund_id"])
            kernel.lock_one(ChargeItem, charge["charge_item_id"])
    assert exc.value.code == "lock_order_violation"
    with transaction.atomic():
        kernel.lock_one(ChargeItem, charge["charge_item_id"])
        kernel.lock_one(RefundTransaction, req["refund_id"])
    # 已 POSTED 费用关键金额/数量/目录字段不可改、不可删
    table = ChargeItem._meta.db_table
    row = ChargeItem.objects.get(pk=charge["charge_item_id"])
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'UPDATE "{table}" SET amount = 1 WHERE id = %s', [row.pk.hex],
    )
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'UPDATE "{table}" SET qty = 9 WHERE id = %s', [row.pk.hex],
    )
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'UPDATE "{table}" SET catalog_code = \'X\' WHERE id = %s', [row.pk.hex],
    )
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'DELETE FROM "{table}" WHERE id = %s', [row.pk.hex],
    )


@pytest.mark.django_db(transaction=True)
def test_billing_rest_api_auth_scope_and_idempotency():
    ctx = setup_billing("api")
    make_catalog("DRUG-API", "20.00", "DRUG")
    anon = _client()
    assert anon.get(f"{BASE}/charges").status_code == 401
    researcher = _client(ctx["researcher"])
    order_id = str(uuid4())
    body = {
        "encounter_id": ctx["encounter_id"], "source_type": "ORDER",
        "source_id": order_id, "charge_kind": "DRUG",
        "catalog_code": "DRUG-API", "qty": "2",
    }
    response = researcher.post(
        f"{BASE}/charges", body, format="json", HTTP_IDEMPOTENCY_KEY="api-res",
    )
    assert response.status_code == 403
    admin = _client(ctx["admin"])
    created = admin.post(
        f"{BASE}/charges", body, format="json", HTTP_IDEMPOTENCY_KEY="api-charge-1",
    )
    assert created.status_code == 201, created.content
    charge_id = created.json()["charge_item_id"]
    replay = admin.post(
        f"{BASE}/charges", body, format="json", HTTP_IDEMPOTENCY_KEY="api-charge-1",
    )
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    detail = admin.get(f"{BASE}/charges/{charge_id}")
    assert detail.status_code == 200 and detail.json()["amount"] == "40.00"
    # 跨科室/患者访问拒绝
    other_doc = _client(ctx["other_doc"])
    assert other_doc.get(f"{BASE}/charges/{charge_id}").status_code == 403
    assert other_doc.get(
        f"{BASE}/encounters/{ctx['encounter_id']}/financial-state"
    ).status_code == 403
    # 预交金 REST：入账、防透支、余额
    credit = admin.post(
        f"{BASE}/deposits",
        {"patient_id": ctx["patient_id"], "encounter_id": ctx["encounter_id"],
         "amount": "100.00", "channel": "CASH"},
        format="json", HTTP_IDEMPOTENCY_KEY="api-dep-1",
    )
    assert credit.status_code == 201, credit.content
    account_id = credit.json()["account_id"]
    debit = admin.post(
        f"{BASE}/deposits/debit",
        {"account_id": account_id, "encounter_id": ctx["encounter_id"], "amount": "25.00"},
        format="json", HTTP_IDEMPOTENCY_KEY="api-deb-1",
    )
    assert debit.status_code == 201 and debit.json()["balance_after"] == "75.00"
    over = admin.post(
        f"{BASE}/deposits/debit",
        {"account_id": account_id, "encounter_id": ctx["encounter_id"], "amount": "999.00"},
        format="json", HTTP_IDEMPOTENCY_KEY="api-deb-over",
    )
    assert over.status_code == 409 and over.json()["code"] == "BILL_DEPOSIT_OVERDRAFT"
    bal = admin.get(f"{BASE}/deposits/balance?account_id={account_id}")
    assert bal.status_code == 200 and bal.json()["balance"] == "75.00"
    # 医保结算 REST 与执行核验鉴权
    settlement = admin.post(
        f"{BASE}/insurance/settlements",
        {"encounter_id": ctx["encounter_id"], "settle_no": "API-ST-1",
         "external_request_no": "API-EXT-1", "total_amount": "40.00",
         "fund_pay": "30.00", "self_pay": "10.00"},
        format="json",
    )
    assert settlement.status_code == 201, settlement.content
    recon_bad = admin.post(
        f"{BASE}/insurance/settlements/API-ST-1/reconcile",
        {"total_amount": "40.00", "fund_pay": "30.00", "self_pay": "10.00"},
        format="json",
    )
    assert recon_bad.status_code == 409 and recon_bad.json()["code"] == "INS_ILLEGAL_TRANSITION"
    exec_denied = researcher.post(
        f"{BASE}/execution/verify",
        {"order_id": str(uuid4()), "execution_type": "MEDICATION"},
        format="json",
    )
    assert exec_denied.status_code == 403
    # 班次与日结 REST
    shift = admin.post(
        f"{BASE}/shifts/open", {"opening_float": "10.00"}, format="json",
        HTTP_IDEMPOTENCY_KEY="api-shift-open",
    )
    assert shift.status_code == 201, shift.content
    shift_id = shift.json()["shift_id"]
    closed = admin.post(
        f"{BASE}/shifts/{shift_id}/close",
        {"counted_cash": "10.00"}, format="json",
        HTTP_IDEMPOTENCY_KEY="api-shift-close",
    )
    assert closed.status_code == 200 and len(closed.json()["checksum"]) == 64
    day = closed.json()["business_date"]
    daily = admin.post(
        f"{BASE}/daily-close", {"business_date": day, "institution_id": "HOSP"},
        format="json",
    )
    assert daily.status_code == 201, daily.content
    fetch = admin.get(f"{BASE}/daily-close/{day}")
    assert fetch.status_code == 200 and fetch.json()["checksum"] == daily.json()["checksum"]
    # 收费员不可跨收费员操作他人班次
    other_shift = admin.post(
        f"{BASE}/shifts/open", {"cashier_id": str(ctx["director"].pk), "opening_float": "0.00"},
        format="json", HTTP_IDEMPOTENCY_KEY="api-shift-other",
    )
    assert other_shift.status_code == 201
    denied = _client(ctx["cashier"]).post(
        f"{BASE}/shifts/{other_shift.json()['shift_id']}/close",
        {"counted_cash": "0.00"}, format="json",
    )
    assert denied.status_code == 403


def test_billing_module_ast_boundaries_and_line_limit():
    module_dir = Path(__file__).resolve().parents[1]
    forbidden = [
        "apps.kernel.models", "apps.patient_resource.models", "apps.orders_med.models",
        "apps.diagnostics.models", "apps.emr", "apps.realtime",
    ]
    violations = []
    for path in module_dir.rglob("*.py"):
        rel = path.relative_to(module_dir)
        if "tests" in rel.parts or "migrations" in rel.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            if token in text:
                violations.append(f"{rel}:{token}")
        if len(text.splitlines()) > 450:
            violations.append(f"{rel}:line_limit={len(text.splitlines())}")
    assert violations == []
