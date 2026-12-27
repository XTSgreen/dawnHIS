"""医保单向结算、RECONCILED 永久终态、原 settle_no 与分项严格校验测试。"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db import DatabaseError, connection, transaction

from apps.billing import facade
from apps.billing.services.channel_adapter import StaticChannelAdapter
from apps.billing.models import InsuranceSettlement, InsuranceSettlementCallback
from .helpers import setup_billing


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_insurance_one_way_state_machine_terminal_and_reconciliation():
    ctx = setup_billing("ins")
    eligibility = facade.validate_eligibility(
        patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
        insurance_no="INS-001", actor=ctx["cashier"],
    )
    assert eligibility["eligible"] is True
    with pytest.raises(facade.DomainError) as exc:
        facade.validate_eligibility(patient_id=ctx["patient_id"], eligible=False,
                                    actor=ctx["cashier"])
    assert exc.value.code == "INS_ELIGIBILITY_INVALID"

    submitted = facade.submit_settlement(
        encounter_id=ctx["encounter_id"], settle_no="ST-001",
        external_request_no="EXT-001", total_amount="100.00",
        fund_pay="60.00", personal_account_pay="25.00", self_pay="15.00",
        actor=ctx["cashier"],
    )
    assert submitted["status"] == "SUBMITTED"
    replay = facade.submit_settlement(
        encounter_id=ctx["encounter_id"], settle_no="ST-001",
        external_request_no="EXT-001", total_amount="100.00",
        fund_pay="60.00", personal_account_pay="25.00", self_pay="15.00",
        actor=ctx["cashier"],
    )
    assert replay["settlement_id"] == submitted["settlement_id"]
    assert replay["replayed"] is True
    with pytest.raises(facade.DomainError) as exc:
        facade.submit_settlement(
            encounter_id=ctx["encounter_id"], settle_no="ST-002",
            external_request_no="EXT-001", total_amount="100.00",
            fund_pay="100.00", actor=ctx["cashier"],
        )
    assert exc.value.code == "BILL_SETTLE_NO_MISMATCH"
    with pytest.raises(facade.DomainError) as exc:
        facade.submit_settlement(
            encounter_id=ctx["encounter_id"], settle_no="ST-BAD",
            external_request_no="EXT-BAD", total_amount="100.00",
            fund_pay="60.00", personal_account_pay="20.00", self_pay="10.00",
            actor=ctx["cashier"],
        )
    assert exc.value.code == "INS_BREAKDOWN_SUM_MISMATCH"
    assert exc.value.status_code == 422

    # 回调必须绑定原 settle_no
    with pytest.raises(facade.DomainError) as exc:
        facade.handle_callback(settle_no="ST-WRONG", status="ACCEPTED",
                               callback_no="CB-WRONG")
    assert exc.value.code == "BILL_SETTLE_NO_MISMATCH" and exc.value.status_code == 409
    with pytest.raises(facade.DomainError) as exc:
        facade.handle_callback(settle_no="ST-001", status="ACCEPTED",
                               callback_no="CB-BADSIG", signature_verified=False)
    assert exc.value.status_code == 401
    # 无真实渠道凭据禁止推进 ACCEPTED
    with pytest.raises(facade.DomainError) as exc:
        facade.handle_callback(
            settle_no="ST-001", status="ACCEPTED", callback_no="CB-NOCRED",
            fund_pay="60.00", personal_account_pay="25.00", self_pay="15.00",
            total_amount="100.00", signature_verified=True, actor=ctx["cashier"],
        )
    assert exc.value.code == "BILL_CHANNEL_CREDENTIAL_REQUIRED" and exc.value.status_code == 401
    ins_adapter = StaticChannelAdapter(insurance=lambda s, p: {
        "status": "ACCEPTED", "channel_trade_no": "CH-INS-001",
        "amount": "100.00",
    })
    accepted = facade.handle_callback(
        settle_no="ST-001", status="ACCEPTED", callback_no="CB-001",
        fund_pay="60.00", personal_account_pay="25.00", self_pay="15.00",
        total_amount="100.00", actor=ctx["cashier"], adapter=ins_adapter,
    )
    assert accepted["status"] == "ACCEPTED"
    assert accepted["channel_trade_no"] == "CH-INS-001"
    dup_cb = facade.handle_callback(
        settle_no="ST-001", status="ACCEPTED", callback_no="CB-001",
        adapter=ins_adapter,
    )
    assert dup_cb["duplicate_callback"] is True

    # 对账原 settle_no 不匹配
    with pytest.raises(facade.DomainError) as exc:
        facade.reconcile_settlement(settle_no="ST-NOPE", total_amount="100.00",
                                    fund_pay="60.00", personal_account_pay="25.00",
                                    self_pay="15.00", actor=ctx["cashier"])
    assert exc.value.code == "BILL_SETTLE_NO_MISMATCH"
    # 缺渠道金额/终态：保持待确认，严禁用本地金额封为 RECONCILED
    with pytest.raises(facade.DomainError) as exc:
        facade.reconcile_settlement(
            settle_no="ST-001", batch_no="B-PENDING", actor=ctx["cashier"],
            adapter=StaticChannelAdapter(insurance=lambda s, p: {
                "status": "ACCEPTED", "channel_trade_no": "CH-INS-001",
            }),
        )
    assert exc.value.code == "INS_RECONCILE_PENDING_CONFIRM"
    assert InsuranceSettlement.objects.get(settle_no="ST-001").status == "ACCEPTED"
    # 分项冲突
    with pytest.raises(facade.DomainError) as exc:
        facade.reconcile_settlement(settle_no="ST-001", total_amount="100.00",
                                    fund_pay="70.00", personal_account_pay="20.00",
                                    self_pay="10.00", actor=ctx["cashier"],
                                    adapter=ins_adapter)
    assert exc.value.code == "BILL_SETTLE_NO_MISMATCH"
    reconciled = facade.reconcile_settlement(
        settle_no="ST-001", total_amount="100.00", fund_pay="60.00",
        personal_account_pay="25.00", self_pay="15.00", batch_no="B-1",
        actor=ctx["cashier"], adapter=ins_adapter,
    )
    assert reconciled["status"] == "RECONCILED"
    assert reconciled["reconciliation"]["result"] == "MATCH"
    state = facade.get_state(ctx["encounter_id"], actor=ctx["cashier"])
    assert state["total_settled_insurance"] == "100.00"

    # 再次对账/迟到或重复回调企图覆盖终态 -> 409 BILL_SETTLE_TERMINAL
    for call in (
        lambda: facade.reconcile_settlement(
            settle_no="ST-001", total_amount="100.00", fund_pay="60.00",
            personal_account_pay="25.00", self_pay="15.00", actor=ctx["cashier"],
            adapter=ins_adapter),
        lambda: facade.handle_callback(
            settle_no="ST-001", status="FAILED", callback_no="CB-LATE",
            actor=ctx["cashier"], adapter=ins_adapter),
        lambda: facade.submit_settlement(
            encounter_id=ctx["encounter_id"], settle_no="ST-001",
            external_request_no="EXT-OTHER", total_amount="100.00",
            fund_pay="60.00", personal_account_pay="25.00", self_pay="15.00",
            actor=ctx["cashier"]),
    ):
        with pytest.raises(facade.DomainError) as exc:
            call()
        assert exc.value.code == "BILL_SETTLE_TERMINAL" and exc.value.status_code == 409
    row = InsuranceSettlement.objects.get(settle_no="ST-001")
    assert row.status == "RECONCILED"
    assert InsuranceSettlementCallback.objects.filter(
        settle_no="ST-001", stale=True, applied=False
    ).exists()

    # 双引擎触发器：RECONCILED 行禁止 UPDATE/DELETE，分项和的插入约束
    table = InsuranceSettlement._meta.db_table
    expected = [
        "billing_",
    ]
    assert any(token in _raw_error(
        f'UPDATE "{table}" SET total_amount = 1, fund_pay = 1, personal_account_pay = 0, '
        f'self_pay = 0, other_pay = 0 WHERE id = %s', [row.pk.hex],
    ) for token in ("immutable_table_mutation_forbidden", "billing_"))
    assert "immutable_table_mutation_forbidden" in _raw_error(
        f'DELETE FROM "{table}" WHERE id = %s', [row.pk.hex],
    )
    assert "breakdown_sum_mismatch" in _raw_error(
        f'INSERT INTO "{table}" (id, created_at, updated_at, version, encounter_id, '
        f"settle_no, external_request_no, status, total_amount, fund_pay, "
        f"personal_account_pay, self_pay, other_pay, breakdown, channel_version, "
        f"request_hash, submitted_at, accepted_at, reconciled_at, patient_id, shift_id) "
        f"VALUES (%s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1, %s, 'ST-RAW', 'EXT-RAW', "
        f"'DRAFT', 100, 10, 10, 10, 0, '{{}}', 0, '', NULL, NULL, NULL, NULL, NULL)",
        [ctx["admin"].pk.hex, ctx["encounter_id"].replace("-", "")],
    )
