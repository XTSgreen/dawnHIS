"""临床按患者查费用不越科，以及一键结算班次、实收与重算同事务闭环回归测试。"""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from apps.billing import facade
from apps.billing.models import ChargeItem
from apps.patient_resource import facade as pr
from .helpers import key, make_catalog, setup_billing


@pytest.mark.django_db(transaction=True)
def test_clinical_patient_charge_list_is_scoped_to_authorized_encounters():
    ctx = setup_billing("b5scope")
    make_catalog("SVC-B5SCOPE", "40.00", "SERVICE")
    other_enc = pr.create_encounter(
        ctx["patient_id"], "OPD", mode="OUTPATIENT", attending_id=ctx["other_doc"].pk,
        actor=ctx["admin"], idempotency_key=key("b5-scope-enc2"),
    )
    ed_charge = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
        charge_kind="SERVICE", catalog_code="SVC-B5SCOPE", qty="1",
        idempotency_key=key("b5-scope-ed"), actor=ctx["admin"],
    )
    opd_charge = facade.post_charge(
        encounter_id=other_enc["encounter_id"], source_type="ORDER", source_id=uuid4(),
        charge_kind="SERVICE", catalog_code="SVC-B5SCOPE", qty="1",
        idempotency_key=key("b5-scope-opd"), actor=ctx["admin"],
    )

    ed_result = facade.list_charges(patient_id=ctx["patient_id"], actor=ctx["doc"])
    assert ed_result["count"] == 1
    assert [row["charge_item_id"] for row in ed_result["items"]] == [ed_charge["charge_item_id"]]
    assert all(row["encounter_id"] == ctx["encounter_id"] for row in ed_result["items"])

    opd_result = facade.list_charges(patient_id=ctx["patient_id"], actor=ctx["other_doc"])
    assert opd_result["count"] == 1
    assert [row["charge_item_id"] for row in opd_result["items"]] == [opd_charge["charge_item_id"]]
    assert all(row["encounter_id"] == other_enc["encounter_id"] for row in opd_result["items"])

    finance = facade.list_charges(patient_id=ctx["patient_id"], actor=ctx["cashier"])
    assert finance["count"] == 2


@pytest.mark.django_db(transaction=True)
def test_settle_charge_binds_open_shift_records_income_and_zeros_outstanding():
    ctx = setup_billing("b5settle")
    opened = facade.open_shift(
        cashier_id=ctx["cashier"].pk, opening_float="0.00",
        idempotency_key=key("b5-shift-open"), actor=ctx["cashier"],
    )
    make_catalog("SVC-B5SET", "35.00", "SERVICE")
    charge = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
        charge_kind="SERVICE", catalog_code="SVC-B5SET", qty="1",
        idempotency_key=key("b5-settle-charge"), actor=ctx["admin"],
    )
    row = ChargeItem.objects.get(pk=charge["charge_item_id"])
    assert row.shift_id is None
    before = facade.get_state(ctx["encounter_id"], actor=ctx["cashier"])
    assert before["total_charge"] == "35.00" and before["outstanding"] == "35.00"

    settled = facade.settle_charge(
        charge["charge_item_id"], actor=ctx["cashier"], idempotency_key=key("b5-settle"),
    )
    row.refresh_from_db()
    assert row.status == "SETTLED"
    assert row.shift_id == UUID(opened["shift_id"])
    assert settled["status"] == "SETTLED"
    assert settled["shift_id"] == opened["shift_id"]
    assert settled["state"]["outstanding"] == "0.00"
    assert settled["state"]["status"] == "SETTLED"
    after = facade.get_state(ctx["encounter_id"], actor=ctx["cashier"])
    assert after["total_charge"] == "35.00"
    assert after["outstanding"] == "0.00"
    assert after["patient_payable"] == "0.00"
    assert after["status"] == "SETTLED"

    closed = facade.close_shift(
        shift_id=opened["shift_id"], counted_cash="35.00",
        idempotency_key=key("b5-shift-close"), actor=ctx["cashier"],
    )
    assert closed["totals"]["charge_total"] == "35.00"
    assert closed["totals"]["expected_cash"] == "35.00"
    assert Decimal(closed["totals"]["variance_amount"]) == Decimal("0.00")


@pytest.mark.django_db(transaction=True)
def test_front_desk_settle_without_open_shift_returns_409_bill_shift_required():
    ctx = setup_billing("b5noshift")
    make_catalog("SVC-B5NS", "20.00", "SERVICE")
    charge = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
        charge_kind="SERVICE", catalog_code="SVC-B5NS", qty="1",
        idempotency_key=key("b5-noshift-charge"), actor=ctx["admin"],
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.settle_charge(
            charge["charge_item_id"], actor=ctx["cashier"],
            idempotency_key=key("b5-noshift-settle"),
        )
    assert exc.value.code == "BILL_SHIFT_REQUIRED"
    assert exc.value.status_code == 409
    row = ChargeItem.objects.get(pk=charge["charge_item_id"])
    assert row.status == "POSTED" and row.shift_id is None
