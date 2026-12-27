"""审方、分库隔离、FEFO 发药、精确批号退药与库存触发器测试。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.orders_med import facade
from apps.orders_med.models import (
    DispenseReturn, DrugInventoryBatch, InventoryLedger, PharmacyDispenseLine,
)
from apps.kernel.models import AuditLog, EventLog, OutboxEvent
from .helpers import (
    key, make_active_order, make_batch, make_catalog, make_dispensed_order, make_plans,
    review_approved, setup_med,
)


def _today():
    return timezone.localdate()


@pytest.mark.django_db(transaction=True)
def test_review_fefo_warehouse_isolation_and_dispense_limits():
    ctx = setup_med("ph")
    make_catalog("DRUG-A")
    order = make_active_order(ctx, "DRUG-A", dose="10", total_doses=2)
    assert order["authorized_qty"] == "20.0000"
    with pytest.raises(facade.DomainError) as exc:
        facade.review_order(
            order["order_id"], decision="APPROVED", expected_version=order["version"],
            actor=ctx["nurse"], idempotency_key=key("rev-nurse"),
        )
    assert exc.value.code == "REVIEW_FORBIDDEN_403"
    reviewed = review_approved(ctx, order["order_id"], expected_version=order["version"])
    assert reviewed["review_status"] == "APPROVED"
    expired = make_batch(
        "DRUG-A", batch_no="B-EXP", expiry_date=_today() - timedelta(days=1),
        on_hand="50",
    )
    ipd_batch = make_batch(
        "DRUG-A", warehouse_id="IPD_PHARM", batch_no="B-IPD",
        expiry_date=_today() + timedelta(days=5), on_hand="100",
    )
    late = make_batch(
        "DRUG-A", batch_no="B-LATE", expiry_date=_today() + timedelta(days=20), on_hand="20",
    )
    early = make_batch(
        "DRUG-A", batch_no="B-EARLY", expiry_date=_today() + timedelta(days=10), on_hand="6",
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.dispense_order(
            order["order_id"], qty="10", warehouse_id="IPD_PHARM", actor=ctx["pharmacist"],
            idempotency_key=key("wrong-wh"),
        )
    assert exc.value.code == "WAREHOUSE_SCOPE_DENIED_403"
    dispensed = facade.dispense_order(
        order["order_id"], qty="10", actor=ctx["pharmacist"], idempotency_key="ph-disp-1",
    )
    assert dispensed["warehouse_id"] == "OPD_PHARM"
    lines = dispensed["lines"]
    assert len(lines) == 2
    assert [line["batch_no"] for line in lines] == ["B-EARLY", "B-LATE"]
    assert [line["fefo_rank"] for line in lines] == [1, 2]
    assert [line["qty"] for line in lines] == ["6.0000", "4.0000"]
    early.refresh_from_db()
    late.refresh_from_db()
    expired.refresh_from_db()
    ipd_batch.refresh_from_db()
    assert early.on_hand == Decimal("0") and early.status == "DEPLETED"
    assert late.on_hand == Decimal("16")
    assert expired.on_hand == Decimal("50") and ipd_batch.on_hand == Decimal("100")
    ledger_rows = list(InventoryLedger.objects.order_by("occurred_at", "created_at"))
    assert len(ledger_rows) == 2
    assert [str(row.delta) for row in ledger_rows] == ["-6.0000", "-4.0000"]
    assert [str(row.balance_after) for row in ledger_rows] == ["0.0000", "16.0000"]
    assert EventLog.objects.filter(event_type="MedicationDispensed").count() == 1
    assert OutboxEvent.objects.filter(topic="MedicationDispensed").count() == 1
    replay = facade.dispense_order(
        order["order_id"], qty="10", actor=ctx["pharmacist"], idempotency_key="ph-disp-1",
    )
    assert replay["dispense_id"] == dispensed["dispense_id"]
    assert InventoryLedger.objects.count() == 2
    with pytest.raises(facade.DomainError) as exc:
        facade.dispense_order(
            order["order_id"], qty="5", actor=ctx["pharmacist"], idempotency_key="ph-disp-1",
        )
    assert exc.value.code == "IDEMPOTENCY_MISMATCH_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.dispense_order(
            order["order_id"], qty="15", actor=ctx["pharmacist"], idempotency_key=key("over"),
        )
    assert exc.value.code == "DISPENSE_EXCEEDS_ORDER_409"
    facade.partial_dispense(
        order["order_id"], qty="5", actor=ctx["pharmacist"], idempotency_key=key("partial"),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.dispense_order(
            order["order_id"], qty="6", actor=ctx["pharmacist"], idempotency_key=key("over2"),
        )
    assert exc.value.code == "DISPENSE_EXCEEDS_ORDER_409"
    facade.dispense_order(
        order["order_id"], qty="5", actor=ctx["pharmacist"], idempotency_key=key("final"),
    )
    # 未发药 / 过期批号 / 空库存
    make_catalog("DRUG-OOS")
    oos_order = make_active_order(ctx, "DRUG-OOS")
    review_approved(ctx, oos_order["order_id"], expected_version=oos_order["version"])
    with pytest.raises(facade.DomainError) as exc:
        facade.dispense_order(
            oos_order["order_id"], qty="10", actor=ctx["pharmacist"], idempotency_key=key("oos"),
        )
    assert exc.value.code == "OUT_OF_STOCK_409"
    make_batch(
        "DRUG-OOS", batch_no="OOS-EXP", expiry_date=_today() - timedelta(days=2), on_hand="30",
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.dispense_order(
            oos_order["order_id"], qty="10", actor=ctx["pharmacist"], idempotency_key=key("exp"),
        )
    assert exc.value.code == "BATCH_EXPIRED_409"
    # 住院只允许 IPD_PHARM
    ip_ctx = setup_med("ip", mode="INPATIENT")
    make_catalog("DRUG-IP")
    ip_order = make_active_order(ip_ctx, "DRUG-IP")
    review_approved(ip_ctx, ip_order["order_id"], expected_version=ip_order["version"])
    make_batch("DRUG-IP", warehouse_id="OPD_PHARM", batch_no="IP-OPD", on_hand="20")
    with pytest.raises(facade.DomainError) as exc:
        facade.dispense_order(
            ip_order["order_id"], qty="10", actor=ip_ctx["pharmacist"], idempotency_key=key("ip-oos"),
        )
    assert exc.value.code == "OUT_OF_STOCK_409"
    make_batch("DRUG-IP", warehouse_id="IPD_PHARM", batch_no="IP-OK", on_hand="20")
    ip_disp = facade.dispense_order(
        ip_order["order_id"], qty="10", actor=ip_ctx["pharmacist"], idempotency_key=key("ip-ok"),
    )
    assert ip_disp["warehouse_id"] == "IPD_PHARM"


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_precise_return_restock_scrap_cumulative_and_immutability():
    ctx = setup_med("rt")
    make_catalog("DRUG-R")
    result = make_dispensed_order(ctx, "DRUG-R", dose="10", total_doses=2)
    line = result["lines"][0]
    batch = result["batch"]
    assert batch.on_hand == Decimal("50")
    ret = facade.request_dispense_return(
        line["line_id"], requested_qty="8", reason_code="PATIENT_REFUSED",
        actor=ctx["nurse"], idempotency_key=key("ret1"),
    )
    assert ret["status"] == "REQUESTED" and ret["requested_qty"] == "8.0000"
    with pytest.raises(facade.DomainError) as exc:
        facade.request_dispense_return(
            line["line_id"], requested_qty="13", actor=ctx["nurse"], idempotency_key=key("ret-over"),
        )
    assert exc.value.code == "RETURN_EXCEEDS_DISPENSED_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.request_dispense_return(
            line["line_id"], requested_qty="0", actor=ctx["nurse"], idempotency_key=key("ret-zero"),
        )
    assert exc.value.code == "RETURN_QTY_INVALID_422"
    with pytest.raises(facade.DomainError) as exc:
        facade.receive_return(
            ret["return_id"], received_qty="6", quality_disposition="RESTOCKABLE",
            expected_version=ret["version"], actor=ctx["nurse"], idempotency_key=key("recv-nurse"),
        )
    assert exc.value.code == "RETURN_RECEIVE_FORBIDDEN_403"
    with pytest.raises(facade.DomainError) as exc:
        facade.receive_return(
            ret["return_id"], received_qty="6", quality_disposition="RESTOCKABLE",
            expected_version=99, actor=ctx["pharmacist"], idempotency_key=key("recv-stale"),
        )
    assert exc.value.code == "RETURN_STALE_409"
    received = facade.receive_return(
        ret["return_id"], received_qty="6", quality_disposition="RESTOCKABLE",
        expected_version=ret["version"], actor=ctx["pharmacist"], idempotency_key="rt-recv",
    )
    assert received["status"] == "RECEIVED" and received["received_qty"] == "6.0000"
    assert received["receipt"]["quality_disposition"] == "RESTOCKABLE"
    batch.refresh_from_db()
    assert batch.on_hand == Decimal("50")
    restocked = facade.restock_return(
        ret["return_id"], expected_version=received["version"], actor=ctx["pharmacist"],
        idempotency_key="rt-restock",
    )
    assert restocked["status"] == "RESTOCKED" and restocked["batch_on_hand"] == "56.0000"
    batch.refresh_from_db()
    assert batch.on_hand == Decimal("56")
    replay = facade.restock_return(
        ret["return_id"], expected_version=received["version"], actor=ctx["pharmacist"],
        idempotency_key="rt-restock",
    )
    assert replay["return_id"] == restocked["return_id"]
    with pytest.raises(facade.DomainError) as exc:
        facade.restock_return(
            ret["return_id"], expected_version=restocked["version"], actor=ctx["pharmacist"],
            idempotency_key=key("restock-again"),
        )
    assert exc.value.code == "RETURN_NOT_RECEIVED_409"
    scrap_req = facade.request_dispense_return(
        line["line_id"], requested_qty="5", reason_code="DAMAGED", actor=ctx["nurse"],
        idempotency_key=key("scrap-req"),
    )
    scrap_recv = facade.receive_return(
        scrap_req["return_id"], received_qty="5", quality_disposition="SCRAP",
        expected_version=scrap_req["version"], actor=ctx["pharmacist"], idempotency_key=key("scrap-recv"),
    )
    scrapped = facade.restock_return(
        scrap_recv["return_id"], target_disposition="", expected_version=scrap_recv["version"],
        actor=ctx["pharmacist"], idempotency_key=key("scrap-restock"),
    )
    assert scrapped["status"] == "SCRAPPED"
    batch.refresh_from_db()
    assert batch.on_hand == Decimal("56")
    with pytest.raises(facade.DomainError) as exc:
        facade.request_dispense_return(
            line["line_id"], requested_qty="10", actor=ctx["nurse"], idempotency_key=key("ret-cap"),
        )
    assert exc.value.code == "RETURN_EXCEEDS_DISPENSED_409"
    pending = facade.request_dispense_return(
        line["line_id"], requested_qty="9", actor=ctx["nurse"], idempotency_key=key("ret-9"),
    )
    cancelled = facade.cancel_return(
        pending["return_id"], reason="取消申请", expected_version=pending["version"],
        actor=ctx["nurse"], idempotency_key=key("ret-cancel"),
    )
    assert cancelled["status"] == "CANCELLED"
    again = facade.request_dispense_return(
        line["line_id"], requested_qty="9", actor=ctx["nurse"], idempotency_key=key("ret-9b"),
    )
    assert again["status"] == "REQUESTED"

    # 触发器：库存流水不可改删；批次非负守恒；退药批次精确匹配与累计上限
    ledger = InventoryLedger.objects.first()
    table = InventoryLedger._meta.db_table
    assert "om_" in _raw_error(
        f'UPDATE "{table}" SET delta = 1 WHERE id = %s', [ledger.pk.hex],
    )
    assert "om_" in _raw_error(f'DELETE FROM "{table}" WHERE id = %s', [ledger.pk.hex])
    guard_batch = make_batch("DRUG-R", batch_no="GUARD-B", on_hand="10", reserved="5")
    btable = DrugInventoryBatch._meta.db_table
    with pytest.raises(DatabaseError):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                f'UPDATE "{btable}" SET on_hand = %s WHERE id = %s',
                ["4", guard_batch.pk.hex],
            )
    with pytest.raises(DatabaseError):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                f'UPDATE "{btable}" SET reserved = %s WHERE id = %s',
                ["-1", guard_batch.pk.hex],
            )
    order_id = result["order"]["order_id"]
    patient_id = result["order"]["patient_id"]
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            DispenseReturn.objects.create(
                dispense_line_id=line["line_id"], dispense_id=result["dispense"]["dispense_id"],
                order_id=order_id, patient_id=patient_id, batch=guard_batch,
                warehouse_id="OPD_PHARM", drug_code="DRUG-R", requested_qty=Decimal("1"),
                status="REQUESTED", idempotency_key=key("raw-mismatch"), version=0,
            )
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            DispenseReturn.objects.create(
                dispense_line_id=line["line_id"], dispense_id=result["dispense"]["dispense_id"],
                order_id=order_id, patient_id=patient_id, batch=batch,
                warehouse_id="OPD_PHARM", drug_code="DRUG-R", requested_qty=Decimal("100"),
                status="REQUESTED", idempotency_key=key("raw-over"), version=0,
            )
