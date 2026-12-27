"""锁序注入反例、核心触发器不可变与跨模块直写静态扫描测试。"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from django.db import DatabaseError, connection, transaction

from apps.kernel import facade as kernel
from apps.kernel.locking import LockOrderViolationError
from apps.orders_med import facade
from apps.orders_med.models import (
    ClinicalOrder, DrugInventoryBatch, InventoryLedger, MedAdminEventLink, MedicationAdministration,
    OrderExecutionPlan, OrderSafetySnapshot,
)
from .helpers import key, make_batch, make_catalog, make_dispensed_order, setup_med


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_lock_order_inversion_is_rejected_and_valid_order_succeeds():
    ctx = setup_med("lk")
    make_catalog("DRUG-L")
    order = make_dispensed_order(
        ctx, "DRUG-L", dose="10", total_doses=1, order_kwargs={"freq_code": "TEMP"},
    )
    order_uuid = UUID(order["order"]["order_id"])
    plan_uuid = UUID(order["plan"]["plan_id"])
    batch = make_batch("DRUG-L", ctx=ctx, batch_no="L-B1", on_hand="10")
    with pytest.raises(LockOrderViolationError) as exc:
        with transaction.atomic():
            kernel.lock_rows(DrugInventoryBatch, [batch.pk])
            kernel.lock_one(ClinicalOrder, order_uuid)
    assert exc.value.code == "lock_order_violation"
    with transaction.atomic():
        kernel.lock_one(ClinicalOrder, order_uuid)
        kernel.lock_one(OrderExecutionPlan, plan_uuid)
        kernel.lock_one(DrugInventoryBatch, batch.pk)
    with pytest.raises(facade.DomainError) as exc:
        kernel.lock_one(ClinicalOrder, order_uuid)
    assert exc.value.code == "transaction_required"


@pytest.mark.django_db(transaction=True)
def test_trigger_immutability_and_no_cross_module_direct_writes():
    ctx = setup_med("tg")
    make_catalog("DRUG-G")
    data = make_dispensed_order(
        ctx, "DRUG-G", dose="10", total_doses=1, order_kwargs={"freq_code": "TEMP"},
    )
    order = data["order"]
    result = facade.execute_medication_administration(
        data["plan"]["plan_id"], order_id=order["order_id"], patient_no=ctx["mrn"],
        batch_no="B1", dose_given="10", route="PO", actor=ctx["nurse"],
        idempotency_key=key("tg-admin"),
    )
    mar = MedicationAdministration.objects.get(pk=result["mar_id"])
    link = MedAdminEventLink.objects.get(mar=mar)
    ledger = InventoryLedger.objects.first()
    snapshot = OrderSafetySnapshot.objects.filter(order_id=order["order_id"]).first()
    order_row = ClinicalOrder.objects.get(pk=order["order_id"])
    order_table = ClinicalOrder._meta.db_table
    assert "om_" in _raw_error(
        f'UPDATE "{order_table}" SET dose = 99 WHERE id = %s', [order_row.pk.hex],
    )
    snap_table = OrderSafetySnapshot._meta.db_table
    assert "om_" in _raw_error(
        f'UPDATE "{snap_table}" SET result_level = %s WHERE id = %s',
        ["HARD_STOP", snapshot.pk.hex],
    )
    ledger_table = InventoryLedger._meta.db_table
    assert "om_" in _raw_error(
        f'UPDATE "{ledger_table}" SET delta = 1 WHERE id = %s', [ledger.pk.hex],
    )
    mar_table = MedicationAdministration._meta.db_table
    assert "om_" in _raw_error(
        f'UPDATE "{mar_table}" SET dose_given = 1 WHERE id = %s', [mar.pk.hex],
    )
    link_table = MedAdminEventLink._meta.db_table
    assert "om_" in _raw_error(
        f'UPDATE "{link_table}" SET event_id = %s WHERE id = %s',
        ["00000000000000000000000000000000", link.pk.hex],
    )
    assert "om_" in _raw_error(f'DELETE FROM "{link_table}" WHERE id = %s', [link.pk.hex])

    module_dir = Path(__file__).resolve().parents[1]
    violations = []
    for path in module_dir.rglob("*.py"):
        rel = path.relative_to(module_dir)
        if "tests" in rel.parts or "migrations" in rel.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if "RealtimeEvent" in text:
            violations.append(f"{rel}:RealtimeEvent")
        if "ChargeItem" in text:
            violations.append(f"{rel}:ChargeItem")
        if "apps.realtime" in text or "apps.billing" in text or "apps.diagnostics" in text:
            violations.append(f"{rel}:forbidden_import")
        if "apps.kernel.models" in text or "apps.patient_resource.models" in text:
            violations.append(f"{rel}:private_models_import")
    assert violations == []
