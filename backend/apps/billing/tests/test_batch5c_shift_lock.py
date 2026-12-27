"""收费班次行锁与状态校验回归测试。"""

from __future__ import annotations

from uuid import uuid4

import pytest
from django.db import connection

import apps.billing.services.charge as charge_service
from apps.billing import facade
from apps.billing.models import ChargeItem
from .helpers import key, make_catalog, setup_billing


@pytest.mark.django_db(transaction=True)
def test_post_charge_rejects_closed_shift_with_409_and_no_charge():
    ctx = setup_billing("b5cshift")
    opened = facade.open_shift(
        cashier_id=ctx["cashier"].pk, opening_float="0.00",
        idempotency_key=key("b5c-open"), actor=ctx["cashier"],
    )
    closed = facade.close_shift(
        shift_id=opened["shift_id"], counted_cash="0.00",
        idempotency_key=key("b5c-close"), actor=ctx["cashier"],
    )
    assert closed["status"] == "CLOSED"
    make_catalog("SVC-B5C", "20.00", "SERVICE")
    with pytest.raises(facade.DomainError) as exc:
        facade.post_charge(
            encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
            charge_kind="SERVICE", catalog_code="SVC-B5C", qty="1",
            shift_id=opened["shift_id"],
            idempotency_key=key("b5c-closed"), actor=ctx["cashier"],
        )
    assert exc.value.code == "BILL_SHIFT_NOT_OPEN"
    assert exc.value.status_code == 409
    assert not ChargeItem.objects.filter(
        source_type="ORDER", charge_kind="SERVICE", catalog_code="SVC-B5C",
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_post_charge_locks_and_rechecks_shift_inside_atomic(monkeypatch):
    ctx = setup_billing("b5clock")
    opened = facade.open_shift(
        cashier_id=ctx["cashier"].pk, opening_float="0.00",
        idempotency_key=key("b5cl-open"), actor=ctx["cashier"],
    )
    make_catalog("SVC-B5CL", "30.00", "SERVICE")
    original = charge_service._resolve_charge_shift_id
    seen = {}

    def spy(actor, explicit=None):
        seen["in_atomic"] = connection.in_atomic_block
        seen["explicit"] = explicit
        return original(actor, explicit)

    monkeypatch.setattr(charge_service, "_resolve_charge_shift_id", spy)
    result = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
        charge_kind="SERVICE", catalog_code="SVC-B5CL", qty="1",
        shift_id=opened["shift_id"],
        idempotency_key=key("b5cl-charge"), actor=ctx["cashier"],
    )
    assert seen["in_atomic"] is True
    assert seen["explicit"] == opened["shift_id"]
    row = ChargeItem.objects.get(pk=result["charge_item_id"])
    assert str(row.shift_id) == opened["shift_id"]


@pytest.mark.django_db(transaction=True)
def test_front_desk_post_charge_without_open_shift_after_close_returns_409():
    ctx = setup_billing("b5cnoopen")
    opened = facade.open_shift(
        cashier_id=ctx["cashier"].pk, opening_float="0.00",
        idempotency_key=key("b5cn-open"), actor=ctx["cashier"],
    )
    closed = facade.close_shift(
        shift_id=opened["shift_id"], counted_cash="0.00",
        idempotency_key=key("b5cn-close"), actor=ctx["cashier"],
    )
    assert closed["status"] == "CLOSED"
    make_catalog("SVC-B5CNO", "20.00", "SERVICE")
    with pytest.raises(facade.DomainError) as exc:
        facade.post_charge(
            encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
            charge_kind="SERVICE", catalog_code="SVC-B5CNO", qty="1",
            idempotency_key=key("b5cn-charge"), actor=ctx["cashier"],
        )
    assert exc.value.code == "BILL_SHIFT_REQUIRED"
    assert exc.value.status_code == 409
    assert not ChargeItem.objects.filter(
        source_type="ORDER", charge_kind="SERVICE", catalog_code="SVC-B5CNO",
    ).exists()
