"""预交金渠道幂等、严格 seq 与防透支测试。"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db import DatabaseError, connection, transaction

from apps.billing import facade
from apps.billing.models import DepositAccount, DepositLedger
from .helpers import key, setup_billing


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_deposit_idempotency_seq_no_overdraft_and_immutable_ledger():
    ctx = setup_billing("dp")
    first = facade.credit(
        patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
        amount="100.00", channel="CASH", channel_txn_no="CH-001",
        idempotency_key="dep-k1", actor=ctx["cashier"],
    )
    assert first["seq"] == 1 and first["balance_after"] == "100.00"
    replay = facade.credit(
        patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
        amount="100.00", channel="CASH", channel_txn_no="CH-001",
        idempotency_key="dep-k1", actor=ctx["cashier"],
    )
    assert replay["ledger_id"] == first["ledger_id"] and replay["replayed"] is True
    assert DepositLedger.objects.count() == 1
    with pytest.raises(facade.DomainError) as exc:
        facade.credit(
            patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
            amount="50.00", channel="CASH", idempotency_key="dep-k1",
            actor=ctx["cashier"],
        )
    assert exc.value.code == "BILL_DEPOSIT_DUPLICATE_KEY" and exc.value.status_code == 409
    with pytest.raises(facade.DomainError) as exc:
        facade.credit(
            patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
            amount="0.00", idempotency_key=key("zero"), actor=ctx["cashier"],
        )
    assert exc.value.code == "BILL_DEPOSIT_AMOUNT_INVALID"

    debit = facade.debit(
        account_id=first["account_id"], encounter_id=ctx["encounter_id"],
        amount="30.00", idempotency_key="deb-k1", actor=ctx["cashier"],
    )
    assert debit["seq"] == 2 and debit["balance_after"] == "70.00"
    with pytest.raises(facade.DomainError) as exc:
        facade.debit(
            account_id=first["account_id"], encounter_id=ctx["encounter_id"],
            amount="80.00", idempotency_key="deb-k2", actor=ctx["cashier"],
        )
    assert exc.value.code == "BILL_DEPOSIT_OVERDRAFT" and exc.value.status_code == 409
    assert DepositLedger.objects.count() == 2
    assert facade.balance(account_id=first["account_id"], actor=ctx["cashier"])["balance"] == "70.00"
    state = facade.get_state(ctx["encounter_id"], actor=ctx["cashier"])
    assert state["deposit_balance"] == "70.00"

    adj = facade.adjust(
        account_id=first["account_id"], amount="-10.00", reason="冲正",
        encounter_id=ctx["encounter_id"], idempotency_key="adj-1", actor=ctx["cashier"],
    )
    assert adj["seq"] == 3 and adj["balance_after"] == "60.00"
    with pytest.raises(facade.DomainError) as exc:
        facade.adjust(
            account_id=first["account_id"], amount="-61.00", reason="超额冲正",
            encounter_id=ctx["encounter_id"], idempotency_key="adj-2",
            actor=ctx["cashier"],
        )
    assert exc.value.code == "BILL_DEPOSIT_OVERDRAFT"

    # 跨就诊/跨患者越权与归属错误
    with pytest.raises(facade.DomainError) as exc:
        facade.debit(
            account_id=first["account_id"], encounter_id=ctx["other_encounter_id"],
            amount="1.00", idempotency_key="deb-cross", actor=ctx["cashier"],
        )
    assert exc.value.code in ("BILL_DEPOSIT_SOURCE_MISMATCH", "BILL_DEPOSIT_SCOPE_DENIED")
    with pytest.raises(facade.DomainError) as exc:
        facade.credit(
            patient_id=ctx["other_patient_id"], encounter_id=ctx["other_encounter_id"],
            amount="10.00", idempotency_key="dep-cross", actor=ctx["researcher"],
        )
    assert exc.value.code == "BILL_SCOPE_DENIED"

    # 流水不可变触发器（UPDATE/DELETE）
    ledger = DepositLedger.objects.get(pk=first["ledger_id"])
    table = DepositLedger._meta.db_table
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'UPDATE "{table}" SET amount = 1 WHERE id = %s', [ledger.pk.hex],
    )
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'DELETE FROM "{table}" WHERE id = %s', [ledger.pk.hex],
    )


@pytest.mark.django_db(transaction=True)
def test_deposit_channel_notify_deduplicates_and_unknown_not_posted():
    ctx = setup_billing("dpn")
    payload = {
        "patient_id": ctx["patient_id"], "encounter_id": ctx["encounter_id"],
        "amount": "55.00", "channel": "WECHAT", "channel_txn_no": "WX-1",
        "status": "SUCCESS", "signature_verified": True, "actor": ctx["cashier"],
    }
    result = facade.handle_channel_notify(payload)
    assert result["balance_after"] == "55.00"
    assert DepositLedger.objects.count() == 1
    replay = facade.handle_channel_notify(payload)
    assert replay["replayed"] is True and DepositLedger.objects.count() == 1
    with pytest.raises(facade.DomainError) as exc:
        facade.handle_channel_notify({**payload, "signature_verified": False,
                                      "channel_txn_no": "WX-BAD"})
    assert exc.value.code == "BILL_DEPOSIT_NOTIFY_INVALID" and exc.value.status_code == 401
    with pytest.raises(facade.DomainError) as exc:
        facade.handle_channel_notify({
            **payload, "channel_txn_no": "WX-UNKNOWN", "status": "TIMEOUT",
        })
    assert exc.value.code == "BILL_DEPOSIT_CHANNEL_UNKNOWN" and exc.value.status_code == 202
    assert DepositLedger.objects.count() == 1
    # 账本/账户不一致 -> 篡改检测
    DepositAccount.objects.filter(pk=result["account_id"]).update(balance=Decimal("999.00"))
    with pytest.raises(facade.DomainError) as exc:
        facade.balance(account_id=result["account_id"], actor=ctx["cashier"])
    assert exc.value.code == "BILL_DEPOSIT_LEDGER_TAMPER"
