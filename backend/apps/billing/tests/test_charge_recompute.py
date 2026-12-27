"""目录计价、来源唯一、幂等与就诊财务统一重算测试。"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest

from apps.billing import facade
from apps.billing.models import ChargeItem, EncounterFinancialState
from .helpers import key, make_catalog, setup_billing


@pytest.mark.django_db(transaction=True)
def test_catalog_pricing_idempotency_and_unified_recompute():
    ctx = setup_billing("ch")
    make_catalog("DRUG-A", "12.50", "DRUG")
    make_catalog("SERVICE-A", "12.50", "SERVICE")
    make_catalog("SERVICE-OFF", "20.00", "SERVICE", is_active=False)

    quote = facade.price(catalog_code="DRUG-A", qty="3", actor=ctx["admin"])
    assert quote["unit_price"] == "12.50"
    assert quote["amount"] == "37.50"
    with pytest.raises(facade.DomainError) as exc:
        facade.price(catalog_code="UNKNOWN", qty="1")
    assert exc.value.code == "BILL_CATALOG_NOT_FOUND" and exc.value.status_code == 422
    with pytest.raises(facade.DomainError) as exc:
        facade.price(catalog_code="SERVICE-OFF", qty="1")
    assert exc.value.code == "BILL_CATALOG_NOT_FOUND"
    with pytest.raises(facade.DomainError) as exc:
        facade.price(catalog_code="DRUG-A", qty="1", unit_price="999.00")
    assert exc.value.code == "BILL_CATALOG_PRICE_CONFLICT"

    order_id = uuid4()
    posted = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=order_id,
        charge_kind="DRUG", catalog_code="DRUG-A", qty="2",
        idempotency_key="charge-k1", actor=ctx["admin"], unit_price="12.50",
    )
    assert posted["status"] == "POSTED"
    assert posted["amount"] == "25.00"
    assert posted["unit_price"] == "12.50"
    state = EncounterFinancialState.objects.get(encounter_id=ctx["encounter_id"])
    assert state.total_charge == Decimal("25.00")
    assert state.calc_version == 1 and state.version == 1
    replay = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=order_id,
        charge_kind="DRUG", catalog_code="DRUG-A", qty="2",
        idempotency_key="charge-k1", actor=ctx["admin"],
    )
    assert replay["charge_item_id"] == posted["charge_item_id"]
    assert replay["replayed"] is True
    assert ChargeItem.objects.filter(encounter_id=ctx["encounter_id"]).count() == 1
    with pytest.raises(facade.DomainError) as exc:
        facade.post_charge(
            encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=order_id,
            charge_kind="DRUG", catalog_code="DRUG-A", qty="3",
            idempotency_key="charge-k1", actor=ctx["admin"],
        )
    assert exc.value.code == "BILL_DUPLICATE_CHARGE"
    with pytest.raises(facade.DomainError) as exc:
        facade.post_charge(
            encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=order_id,
            charge_kind="DRUG", catalog_code="DRUG-A", qty="2",
            idempotency_key="charge-k2", actor=ctx["admin"],
        )
    assert exc.value.code == "BILL_DUPLICATE_CHARGE"

    # 统一重算：新增费用项即触发全量重算，版本递增
    second = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
        charge_kind="SERVICE", catalog_code="SERVICE-A", qty="1",
        idempotency_key="charge-k3", actor=ctx["admin"],
    )
    assert second["status"] == "POSTED"
    state.refresh_from_db()
    assert state.total_charge == Decimal("37.50")
    assert state.calc_version == 2
    state_dto = facade.get_state(ctx["encounter_id"], actor=ctx["admin"])
    assert state_dto["total_charge"] == "37.50"

    # PENDING 可作废并重新全量重算
    pending = ChargeItem.objects.create(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
        charge_kind="MATERIAL", catalog_code="DRUG-A", qty=Decimal("1.0000"),
        unit_price=Decimal("5.00"), amount=Decimal("5.00"), status="PENDING",
        idempotency_key=key("pending"), version=1, request_hash="",
    )
    voided = facade.void_charge(pending.pk, reason="录入错误", actor=ctx["admin"])
    assert voided["status"] == "VOID"
    state.refresh_from_db()
    assert state.total_charge == Decimal("37.50")
    assert state.calc_version >= 3
    with pytest.raises(facade.DomainError) as exc:
        facade.void_charge(pending.pk, actor=ctx["admin"])
    assert exc.value.code == "BILL_ITEM_ALREADY_VOID"
    with pytest.raises(facade.DomainError) as exc:
        facade.void_charge(posted["charge_item_id"], actor=ctx["admin"])
    assert exc.value.code == "BILL_VOID_FORBIDDEN"

    # 跨就诊越权拒绝
    with pytest.raises(facade.DomainError) as exc:
        facade.post_charge(
            encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
            charge_kind="SERVICE", catalog_code="DRUG-A", qty="1",
            idempotency_key=key("cross"), actor=ctx["other_doc"],
        )
    assert exc.value.code == "BILL_SCOPE_DENIED"
