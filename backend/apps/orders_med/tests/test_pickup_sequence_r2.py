"""当日取药号按顺序单调递增回归测试。"""

from __future__ import annotations

import pytest

from apps.orders_med import facade
from apps.orders_med.models import PharmacyDispense
from .helpers import make_catalog, make_dispensed_order, setup_med


@pytest.mark.django_db(transaction=True)
def test_pickup_identity_is_daily_monotonic_sequence():
    ctx = setup_med("pick")
    make_catalog("DRUG-PICK-A")
    make_catalog("DRUG-PICK-B")
    first = make_dispensed_order(ctx, "DRUG-PICK-A", dose="10", total_doses=1)
    second = make_dispensed_order(ctx, "DRUG-PICK-B", dose="10", total_doses=1)
    assert first["dispense"]["display_seq"] == 1
    assert first["dispense"]["pickup_no"] == "P00001"
    assert second["dispense"]["display_seq"] == 2
    assert second["dispense"]["pickup_no"] == "P00002"
    row = PharmacyDispense.objects.get(pk=first["dispense"]["dispense_id"])
    assert row.pickup_seq == 1 and row.pickup_no == "P00001"
    replayed = facade.get_dispense(row.pk, actor=ctx["pharmacist"])
    assert replayed["display_seq"] == 1 and replayed["pickup_no"] == "P00001"
