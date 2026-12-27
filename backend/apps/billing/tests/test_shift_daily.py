"""收费员班次封账不可变、迟到归属与日结快照测试。"""

from __future__ import annotations

from uuid import uuid4

import pytest
from django.db import DatabaseError, connection, transaction

from apps.billing import facade
from apps.billing.services.channel_adapter import StaticChannelAdapter
from apps.billing.models import CashierShift, DailyCloseSnapshot, LateAccountingAdjustment
from .helpers import key, make_catalog, setup_billing


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_shift_open_close_idempotency_immutable_and_cross_close_late_attribution():
    ctx = setup_billing("sh")
    opened = facade.open_shift(
        cashier_id=ctx["cashier"].pk, opening_float="100.00",
        idempotency_key="shift-open-1", actor=ctx["cashier"],
    )
    assert opened["status"] == "OPEN"
    replay = facade.open_shift(
        cashier_id=ctx["cashier"].pk, opening_float="100.00",
        idempotency_key="shift-open-1", actor=ctx["cashier"],
    )
    assert replay["shift_id"] == opened["shift_id"] and replay["replayed"] is True
    with pytest.raises(facade.DomainError) as exc:
        facade.open_shift(
            cashier_id=ctx["cashier"].pk, opening_float="100.00",
            idempotency_key="shift-open-2", actor=ctx["cashier"],
        )
    assert exc.value.code == "BILL_SHIFT_ALREADY_OPEN"
    with pytest.raises(facade.DomainError) as exc:
        facade.open_shift(cashier_id=ctx["director"].pk, actor=ctx["cashier"])
    assert exc.value.code == "BILL_SHIFT_SCOPE_DENIED" or exc.value.status_code == 403

    # 封账前发起在途退款（自动归属本班次），随后封账
    make_catalog("DRUG-S", "100.00", "DRUG")
    charge = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=uuid4(),
        charge_kind="DRUG", catalog_code="DRUG-S", qty="1",
        idempotency_key=key("chg"), actor=ctx["admin"],
    )
    refund = facade.request_refund(
        charge_item_id=charge["charge_item_id"], amount="30.00",
        breakdown={"self_pay": "30.00"}, refund_idempotency_key="late-refund",
        actor=ctx["cashier"],
    )
    assert refund["shift_id"] == opened["shift_id"]
    closed = facade.close_shift(
        shift_id=opened["shift_id"], counted_cash="100.00",
        channel_totals={"CASH": "100.00"}, idempotency_key="close-1",
        actor=ctx["cashier"],
    )
    assert len(closed["checksum"]) == 64
    snapshot_id = closed["snapshot_id"]
    # 重复封账同幂等键返回原快照
    dup = facade.close_shift(
        shift_id=opened["shift_id"], counted_cash="100.00",
        idempotency_key="close-1", actor=ctx["cashier"],
    )
    assert dup["snapshot_id"] == snapshot_id and dup["duplicate_close"] is True
    with pytest.raises(facade.DomainError) as exc:
        facade.close_shift(
            shift_id=opened["shift_id"], counted_cash="100.00",
            idempotency_key="close-2", actor=ctx["cashier"],
        )
    assert exc.value.code == "BILL_SHIFT_CLOSED"
    # 封账差异未说明拒绝
    other_open = facade.open_shift(
        cashier_id=ctx["director"].pk, opening_float="0.00",
        idempotency_key="shift-open-dir", actor=ctx["director"],
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.close_shift(
            shift_id=other_open["shift_id"], counted_cash="50.00",
            idempotency_key="close-unbal", actor=ctx["director"],
        )
    assert exc.value.code == "BILL_SHIFT_CLOSE_UNBALANCED"

    # 封账后的首次在途退款成功 -> 显式 LateAccountingAdjustment，不改已封快照
    facade.submit_refund(
        refund_id=refund["refund_id"], actor=ctx["cashier"],
        adapter=StaticChannelAdapter(refund_submit=lambda r, p: {
            "status": "ACCEPTED", "channel_refund_no": "CH-LATE-1",
        }),
    )
    success = facade.query_refund(
        refund_id=refund["refund_id"], actor=ctx["cashier"],
        adapter=StaticChannelAdapter(refund_query=lambda r, p: {
            "status": "SUCCESS", "channel_refund_no": "CH-LATE-1", "amount": "30.00",
        }),
    )
    assert success["status"] == "SUCCESS"
    late = LateAccountingAdjustment.objects.get(txn_type="REFUND", txn_id=refund["refund_id"])
    assert late.late_flag is True
    assert str(late.original_shift_id) == opened["shift_id"]
    assert late.accounting_period and late.original_period
    assert success["late_attribution"]["late_flag"] is True
    shift_row = CashierShift.objects.get(pk=opened["shift_id"])
    assert shift_row.status == "CLOSED" and shift_row.checksum == closed["checksum"]

    # 触发器：封账班次禁止重开/改汇总金额，迟到调整与快照不可改删
    shift_table = CashierShift._meta.db_table
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'UPDATE "{shift_table}" SET status = \'OPEN\' WHERE id = %s', [shift_row.pk.hex],
    )
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'UPDATE "{shift_table}" SET counted_cash = 999 WHERE id = %s', [shift_row.pk.hex],
    )
    late_table = LateAccountingAdjustment._meta.db_table
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'UPDATE "{late_table}" SET amount = 1 WHERE id = %s', [late.pk.hex],
    )
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'DELETE FROM "{late_table}" WHERE id = %s', [late.pk.hex],
    )

    # 财务复核 CLOSED -> RECONCILED；之后不可回退
    rec = facade.reconcile_shift(shift_id=opened["shift_id"], actor=ctx["director"])
    assert rec["status"] == "RECONCILED"
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'UPDATE "{shift_table}" SET status = \'CLOSED\' WHERE id = %s', [shift_row.pk.hex],
    )

    # 调整单：必须原因；封账后可新增调整不修改快照
    with pytest.raises(facade.DomainError) as exc:
        facade.adjust_shift(shift_id=opened["shift_id"], amount="5.00", reason="",
                            accounting_period="2026-12", actor=ctx["director"])
    assert exc.value.code == "BILL_ADJUST_REASON_REQUIRED"
    adj = facade.adjust_shift(
        shift_id=opened["shift_id"], amount="5.00", reason="渠道差异调整",
        accounting_period="2026-12", idempotency_key="adj-sh-1", actor=ctx["director"],
    )
    assert adj["amount"] == "5.00"


@pytest.mark.django_db(transaction=True)
def test_cross_close_inflight_settlement_and_late_reconcile_attribution():
    ctx = setup_billing("sh2")
    opened = facade.open_shift(
        cashier_id=ctx["cashier"].pk, opening_float="0.00",
        idempotency_key="sh2-open", actor=ctx["cashier"],
    )
    submitted = facade.submit_settlement(
        encounter_id=ctx["encounter_id"], settle_no="ST-LATE-1",
        external_request_no="EXT-LATE-1", total_amount="50.00",
        fund_pay="40.00", self_pay="10.00", actor=ctx["cashier"],
    )
    assert submitted["status"] == "SUBMITTED"
    facade.handle_callback(
        settle_no="ST-LATE-1", status="ACCEPTED", callback_no="CB-LATE-1",
        adapter=StaticChannelAdapter(insurance=lambda s, p: {
            "status": "ACCEPTED", "channel_trade_no": "CH-LATE-INS-1",
            "amount": "50.00",
        }),
        actor=ctx["cashier"],
    )
    closed = facade.close_shift(
        shift_id=opened["shift_id"], counted_cash="0.00",
        idempotency_key="sh2-close", actor=ctx["cashier"],
    )
    reconciled = facade.reconcile_settlement(
        settle_no="ST-LATE-1", total_amount="50.00", fund_pay="40.00",
        self_pay="10.00", batch_no="B-LATE-1", actor=ctx["cashier"],
        adapter=StaticChannelAdapter(insurance=lambda s, p: {
            "status": "SUCCESS", "channel_trade_no": "CH-LATE-INS-1",
            "amount": "50.00",
        }),
    )
    assert reconciled["status"] == "RECONCILED"
    assert reconciled["late_attribution"] is True
    late = LateAccountingAdjustment.objects.get(
        txn_type="INSURANCE_SETTLEMENT", txn_id="ST-LATE-1"
    )
    assert late.late_flag is True
    assert str(late.original_shift_id) == opened["shift_id"]
    assert late.accounting_period and late.reason_code == "LATE_RECONCILIATION"
    assert CashierShift.objects.get(pk=opened["shift_id"]).checksum == closed["checksum"]


@pytest.mark.django_db(transaction=True)
def test_daily_close_snapshot_immutable_and_idempotent():
    ctx = setup_billing("dy")
    opened = facade.open_shift(
        cashier_id=ctx["cashier"].pk, opening_float="0.00",
        idempotency_key="daily-open", actor=ctx["cashier"],
    )
    closed = facade.close_shift(
        shift_id=opened["shift_id"], counted_cash="0.00",
        idempotency_key="daily-close-sh", actor=ctx["cashier"],
    )
    day = closed["business_date"]
    sealed = facade.seal_daily_close(
        business_date=day, institution_id="HOSP-A", actor=ctx["director"],
        snapshot={"note": "日结"},
    )
    assert len(sealed["checksum"]) == 64
    assert sealed["snapshot"]["shifts"][0]["shift_id"] == opened["shift_id"]
    replay = facade.seal_daily_close(
        business_date=day, institution_id="HOSP-A", actor=ctx["director"],
        snapshot={"note": "篡改尝试"},
    )
    assert replay["snapshot_id"] == sealed["snapshot_id"]
    assert replay["checksum"] == sealed["checksum"] and replay["replayed"] is True
    row = DailyCloseSnapshot.objects.get(pk=sealed["snapshot_id"])
    table = DailyCloseSnapshot._meta.db_table
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'UPDATE "{table}" SET checksum = \'x\' WHERE id = %s', [row.pk.hex],
    )
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'DELETE FROM "{table}" WHERE id = %s', [row.pk.hex],
    )
