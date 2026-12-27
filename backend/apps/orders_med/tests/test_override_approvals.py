"""独立双签超窗/最小间隔一次性令牌：双主体、绑定、重放、过期与皮试不可绕过。"""

from __future__ import annotations

import time
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.kernel.models import AuditLog, CommandReceipt, EventLog, OutboxEvent
from apps.orders_med import facade
from apps.orders_med.models import (
    ClinicalOverrideApproval, MedicationAdministration, MedicationTask,
    OrderExecutionPlan, OverrideConsumption,
)
from apps.orders_med.services.common import sha256_text
from .helpers import (
    STRONG, complete_skin_test, key, make_active_order, make_batch, make_catalog, make_plans,
    review_approved, setup_med,
)


def _issue(ctx, order, plan_id, override_type="WINDOW_OVERRIDE", requester=None,
           ttl_seconds=300, password=STRONG, actor=None, key_value=None):
    return facade.issue_override_approval(
        order["patient_id"], order["encounter_id"], order["order_id"], plan_id,
        override_type, "CLINICAL_NECESSITY",
        requester_id=(requester or ctx["nurse"]).pk, ttl_seconds=ttl_seconds,
        password=password, session_id="sess-main", actor=actor or ctx["doc"],
        idempotency_key=key_value or key("ov-issue"),
    )


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_override_approval_dual_subject_binding_replay_expiry_and_revoke():
    ctx = setup_med("ov")
    make_catalog("DRUG-T")
    order = make_active_order(ctx, "DRUG-T", freq_code="TEMP", total_doses=1)
    plan = make_plans(ctx, order["order_id"])["plans"][0]
    plan_id = plan["plan_id"]
    with pytest.raises(facade.DomainError) as exc:
        _issue(ctx, order, plan_id, actor=ctx["nurse"])
    assert exc.value.code == "OVERRIDE_FORBIDDEN_403"
    with pytest.raises(facade.DomainError) as exc:
        _issue(ctx, order, plan_id, password="wrong")
    assert exc.value.code == "OVERRIDE_SESSION_MISMATCH_403"
    with pytest.raises(facade.DomainError) as exc:
        _issue(ctx, order, plan_id, requester=ctx["doc"])
    assert exc.value.code == "OVERRIDE_SELF_APPROVAL_403"
    with pytest.raises(facade.DomainError) as exc:
        _issue(ctx, order, plan_id, ttl_seconds=901)
    assert exc.value.code == "OVERRIDE_INPUT_INVALID_400"
    with pytest.raises(facade.DomainError) as exc:
        _issue(ctx, order, plan_id, override_type="ALL_ACCESS")
    assert exc.value.code == "OVERRIDE_INPUT_INVALID_400"
    token = _issue(ctx, order, plan_id, key_value="ov-token-1")
    assert token["status"] == "ISSUED" and token["approval_token"]
    approval = ClinicalOverrideApproval.objects.get(approval_no=token["approval_no"])
    assert approval.token_hash == sha256_text(token["approval_token"])
    assert approval.token_hash != token["approval_token"]
    assert token["approval_token"] not in str(
        list(CommandReceipt.objects.values_list("response_json", flat=True))
    )
    ledger_dump = " ".join([
        str(list(AuditLog.objects.values_list("detail_json", flat=True))),
        str(list(EventLog.objects.values_list("payload_json", flat=True))),
        str(list(OutboxEvent.objects.values_list("payload_json", flat=True))),
    ])
    assert token["approval_token"] not in ledger_dump
    replay = _issue(ctx, order, plan_id, key_value="ov-token-1")
    assert replay["approval_id"] == token["approval_id"]
    assert "approval_token" not in replay
    assert ClinicalOverrideApproval.objects.count() == 1
    with pytest.raises(facade.DomainError) as exc:
        _issue(ctx, order, plan_id, override_type="MIN_INTERVAL_OVERRIDE", key_value="ov-token-1")
    assert exc.value.code == "IDEMPOTENCY_MISMATCH_409"
    common_kwargs = {
        "patient_id": order["patient_id"], "encounter_id": order["encounter_id"],
        "order_id": order["order_id"], "plan_id": plan_id,
    }
    with pytest.raises(facade.DomainError) as exc:
        facade.consume_override_approval(
            token["approval_no"], override_type="MIN_INTERVAL_OVERRIDE",
            actor=ctx["nurse"], idempotency_key=key("consume-wrong-type"), **common_kwargs,
        )
    assert exc.value.code == "OVERRIDE_BINDING_MISMATCH_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.consume_override_approval(
            token["approval_no"], override_type="WINDOW_OVERRIDE",
            patient_id=str(uuid4()), encounter_id=order["encounter_id"],
            order_id=order["order_id"], plan_id=plan_id, actor=ctx["nurse"],
            idempotency_key=key("consume-wrong-patient"),
        )
    assert exc.value.code == "OVERRIDE_BINDING_MISMATCH_409"
    approval.refresh_from_db()
    assert approval.status == "ISSUED" and OverrideConsumption.objects.count() == 0
    consumed = facade.consume_override_approval(
        token["approval_no"], override_type="WINDOW_OVERRIDE", actor=ctx["nurse"],
        idempotency_key="ov-consume", **common_kwargs,
    )
    assert consumed["status"] == "CONSUMED" and consumed["consumed_by"] == str(ctx["nurse"].pk)
    consumption = OverrideConsumption.objects.get(approval_id=approval.pk)
    assert str(consumption.mar_id) == consumed["consumed_mar_id"]
    with pytest.raises(facade.DomainError) as exc:
        facade.consume_override_approval(
            token["approval_no"], override_type="WINDOW_OVERRIDE", actor=ctx["nurse"],
            idempotency_key=key("consume-replay-new-key"), **common_kwargs,
        )
    assert exc.value.code == "OVERRIDE_ALREADY_CONSUMED_409"
    atable = ClinicalOverrideApproval._meta.db_table
    assert "om_" in _raw_error(
        f'UPDATE "{atable}" SET status = %s WHERE id = %s', ["ISSUED", approval.pk.hex],
    )
    assert "om_" in _raw_error(f'DELETE FROM "{atable}" WHERE id = %s', [approval.pk.hex])

    expiring = _issue(ctx, order, plan_id, ttl_seconds=60, key_value=key("ov-exp"))
    future = timezone.now() + timedelta(minutes=10)
    with patch("apps.orders_med.services.approvals.db_now", return_value=future):
        with pytest.raises(facade.DomainError) as exc:
            facade.consume_override_approval(
                expiring["approval_no"], override_type="WINDOW_OVERRIDE", actor=ctx["nurse"],
                idempotency_key=key("consume-expired"), **common_kwargs,
            )
        assert exc.value.code == "OVERRIDE_EXPIRED_409"
        expired_result = facade.expire_override_approvals(batch_size=10)
        assert expired_result["expired_count"] >= 1
    exp_row = ClinicalOverrideApproval.objects.get(approval_no=expiring["approval_no"])
    assert exp_row.status == "EXPIRED"
    with pytest.raises(facade.DomainError) as exc:
        facade.consume_override_approval(
            expiring["approval_no"], override_type="WINDOW_OVERRIDE", actor=ctx["nurse"],
            idempotency_key=key("consume-expired2"), **common_kwargs,
        )
    assert exc.value.code == "OVERRIDE_EXPIRED_409"

    revocable = _issue(ctx, order, plan_id, key_value=key("ov-rev"))
    with pytest.raises(facade.DomainError) as exc:
        facade.revoke_override_approval(
            revocable["approval_no"], expected_version=revocable["version"],
            actor=ctx["other_doc"], idempotency_key=key("rev-other"),
        )
    assert exc.value.code == "OVERRIDE_FORBIDDEN_403"
    with pytest.raises(facade.DomainError) as exc:
        facade.revoke_override_approval(
            revocable["approval_no"], expected_version=99, actor=ctx["doc"],
            idempotency_key=key("rev-stale"),
        )
    assert exc.value.code == "OVERRIDE_STALE_409"
    revoked = facade.revoke_override_approval(
        revocable["approval_no"], expected_version=revocable["version"], reason="撤销",
        actor=ctx["doc"], idempotency_key=key("rev-ok"),
    )
    assert revoked["status"] == "REVOKED"
    with pytest.raises(facade.DomainError) as exc:
        facade.revoke_override_approval(
            revocable["approval_no"], expected_version=revoked["version"], actor=ctx["doc"],
            idempotency_key=key("rev-again"),
        )
    assert exc.value.code == "OVERRIDE_NOT_REVOCABLE_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.consume_override_approval(
            revocable["approval_no"], override_type="WINDOW_OVERRIDE", actor=ctx["nurse"],
            idempotency_key=key("consume-revoked"), **common_kwargs,
        )
    assert exc.value.code == "OVERRIDE_EXPIRED_409"


@pytest.mark.django_db(transaction=True)
def test_override_token_cannot_bypass_skin_test_gate():
    ctx = setup_med("tk")
    make_catalog("DRUG-B", requires_skin_test=True)
    order = make_active_order(ctx, "DRUG-B", freq_code="TEMP", total_doses=1)
    plan = make_plans(ctx, order["order_id"])["plans"][0]
    completed = complete_skin_test(ctx, plan["plan_id"])
    assert completed["status"] == "COMPLETED" and completed["result"] == "NEGATIVE"
    review_approved(ctx, order["order_id"], expected_version=order["version"])
    batch = make_batch("DRUG-B", ctx=ctx, batch_no="B1", on_hand="50")
    facade.dispense_order(
        order["order_id"], qty=order["authorized_qty"], actor=ctx["pharmacist"],
        idempotency_key=key("tk-disp"),
    )
    token = _issue(ctx, order, plan["plan_id"], key_value=key("tk-token"))
    assert token["status"] == "ISSUED"
    now = timezone.now()
    newer_plan = OrderExecutionPlan.objects.create(
        order_id=order["order_id"], seq=2, planned_at=now, rule_type="TEMP", status="READY",
        max_doses=1, max_daily_dose=Decimal("0"), min_interval_minutes=0, window_seconds=0,
        executed_count=0, version=0,
    )
    time.sleep(0.002)
    facade.order_skin_test(
        newer_plan.pk, actor=ctx["nurse"], idempotency_key=key("tk-skin-new"),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            plan["plan_id"], order_id=order["order_id"], patient_no=ctx["mrn"],
            batch_no="B1", dose_given=order["dose"], route="PO",
            approval_no=token["approval_no"], actor=ctx["nurse"], idempotency_key=key("tk-admin"),
        )
    assert exc.value.code == "SKIN_TEST_BLOCKED_409"
    approval = ClinicalOverrideApproval.objects.get(approval_no=token["approval_no"])
    assert approval.status == "ISSUED"
    assert MedicationAdministration.objects.count() == 0
    assert MedicationTask.objects.count() == 0
    assert OverrideConsumption.objects.count() == 0
    refreshed_plan = facade.get_execution_plan(plan["plan_id"], actor=ctx["doc"])
    assert refreshed_plan["status"] == "READY"
    with pytest.raises(facade.DomainError) as exc:
        _issue(ctx, order, plan["plan_id"], key_value=key("tk-token-new"))
    assert exc.value.code == "SKIN_TEST_BLOCKED_409"
    assert ClinicalOverrideApproval.objects.count() == 1
