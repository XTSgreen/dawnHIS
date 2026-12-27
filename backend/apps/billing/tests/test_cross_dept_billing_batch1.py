"""收费员跨临床科室收费/退费/医保/预交金、自动班次与目录校验回归测试。"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from apps.billing import facade
from apps.billing.models import ChargeItem, FeeCatalogItem
from apps.patient_resource import facade as pr
from .helpers import key, make_department, make_user, register_patient, setup_billing

BASE = "/api/v3/billing"


def _prepare_cross_dept(ctx, prefix):
    fin = make_department("FIN", "财务收费科")
    card = make_department("CARD", "心内科")
    cashier = make_user(f"{prefix}_cashier", "front_desk", fin)
    auditor = make_user(f"{prefix}_auditor", "sec_auditor", fin)
    doc = make_user(f"{prefix}_doc", "outpatient_doc", card)
    patient = register_patient(ctx["admin"], f"{prefix.upper()}P001", f"{prefix}患者", "CARD")
    encounter = pr.create_encounter(
        patient["patient_id"], "CARD", mode="OUTPATIENT", attending_id=doc.pk,
        actor=ctx["admin"], idempotency_key=key(f"{prefix}-enc"),
    )
    FeeCatalogItem.objects.create(
        code=f"SVC-{prefix.upper()}", name="跨科诊察", charge_kind="SERVICE",
        unit="次", unit_price=Decimal("30.00"), is_active=True, version=1,
    )
    return cashier, auditor, doc, patient, encounter


@pytest.mark.django_db(transaction=True)
def test_front_desk_cross_department_billing_auto_shift_and_auditor_read():
    ctx = setup_billing("xfd")
    cashier, auditor, _doc, patient, encounter = _prepare_cross_dept(ctx, "xc")
    encounter_id = encounter["encounter_id"]
    opened = facade.open_shift(
        cashier_id=cashier.pk, opening_float="10.00",
        actor=cashier, idempotency_key="xfd-shift-open",
    )
    posted = facade.post_charge(
        encounter_id=encounter_id, source_type="ORDER", source_id=uuid4(),
        catalog_code="SVC-XC", charge_kind="SERVICE", qty="1",
        idempotency_key="xfd-charge", actor=cashier,
    )
    assert posted["status"] == "POSTED"
    row = ChargeItem.objects.get(pk=posted["charge_item_id"])
    assert str(row.shift_id) == opened["shift_id"]

    with pytest.raises(facade.DomainError) as exc:
        facade.post_charge(
            encounter_id=encounter_id, source_type="ORDER", source_id=uuid4(),
            catalog_code="SVC-XC", charge_kind="DRUG", qty="1",
            idempotency_key="xfd-charge-mismatch", actor=cashier,
        )
    assert exc.value.code == "BILL_CHARGE_KIND_MISMATCH" and exc.value.status_code == 422

    settled = facade.settle_charge(
        posted["charge_item_id"], actor=cashier, idempotency_key="xfd-settle",
    )
    assert settled["status"] == "SETTLED"
    assert facade.get_state(encounter_id, actor=cashier)["total_charge"] == "30.00"
    assert facade.get_state(encounter_id, actor=auditor)["total_charge"] == "30.00"
    assert facade.get_charge(posted["charge_item_id"], actor=auditor)["amount"] == "30.00"
    assert facade.list_charges(actor=auditor)["count"] >= 1

    refund = facade.request_refund(
        charge_item_id=posted["charge_item_id"], amount="10.00",
        breakdown={"self_pay": "10.00"}, refund_idempotency_key="xfd-refund",
        actor=cashier,
    )
    assert refund["shift_id"] == opened["shift_id"]
    eligibility = facade.validate_eligibility(
        encounter_id=encounter_id, patient_id=patient["patient_id"],
        insurance_no="INS-XFD", actor=cashier,
    )
    assert eligibility["eligible"] is True
    deposit = facade.credit(
        patient_id=patient["patient_id"], encounter_id=encounter_id,
        amount="100.00", channel="CASH", actor=cashier,
        idempotency_key="xfd-deposit",
    )
    assert deposit["balance_after"] == "100.00"
    assert facade.balance(
        patient_id=patient["patient_id"], actor=auditor,
    )["balance"] == "100.00"

    with pytest.raises(facade.DomainError) as exc:
        facade.post_charge(
            encounter_id=encounter_id, source_type="ORDER", source_id=uuid4(),
            catalog_code="SVC-XC", charge_kind="SERVICE", qty="1",
            idempotency_key="xfd-auditor-write", actor=auditor,
        )
    assert exc.value.status_code == 403

    client = APIClient()
    client.force_authenticate(user=cashier)
    catalog = client.get(f"{BASE}/catalog")
    assert catalog.status_code == 200
    svc = next(item for item in catalog.json()["items"] if item["code"] == "SVC-XC")
    assert svc["unit"] == "次"

    sealed = facade.seal_daily_close(
        business_date="2026-12-22", institution_id="XFD", actor=ctx["admin"],
    )
    assert sealed["business_date"] == "2026-12-22"
    assert client.get(f"{BASE}/daily-close/2026-12-22").status_code == 200
    client.force_authenticate(user=auditor)
    assert client.get(f"{BASE}/daily-close").status_code == 200
    client.force_authenticate(user=ctx["researcher"])
    assert client.get(f"{BASE}/daily-close").status_code == 403
