"""按药码结构化皮试、双签独立、最新记录硬闸与过期测试。"""

from __future__ import annotations

import time
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.orders_med import facade
from apps.orders_med.models import (
    OrderExecutionPlan, SkinTestGateEvidence, SkinTestRecord, SkinTestRule, SkinTestSignature,
)
from .helpers import (
    STRONG, complete_skin_test, key, make_active_order, make_catalog, make_plans, setup_med,
)


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_skin_test_latest_record_drug_code_dual_sign_and_immutability():
    ctx = setup_med("sk")
    make_catalog("DRUG-SIM", drug_name="Amoxicillin", requires_skin_test=True)
    SkinTestRule.objects.create(
        drug_code="DRUG-SIM", test_type="INTRADERMAL", validity_hours=72, required=True,
        status="PUBLISHED", version=1,
    )
    order = make_active_order(ctx, "DRUG-SIM", freq_code="TEMP", total_doses=1)
    plan = make_plans(ctx, order["order_id"])["plans"][0]
    with pytest.raises(facade.DomainError) as exc:
        facade.check_skin_test_gate(
            order_id=order["order_id"], plan_id=plan["plan_id"],
            patient_id=ctx["patient_id"], actor=ctx["nurse"],
        )
    assert exc.value.code == "SKIN_TEST_REQUIRED_409"
    assert SkinTestGateEvidence.objects.filter(decision="BLOCK").count() == 1
    with pytest.raises(facade.DomainError) as exc:
        facade.order_skin_test(
            plan["plan_id"], actor=ctx["other_doc"], idempotency_key=key("skin-other"),
        )
    assert exc.value.code == "SKIN_TEST_FORBIDDEN_403"
    ordered = facade.order_skin_test(
        plan["plan_id"], actor=ctx["nurse"], idempotency_key="sk-order",
    )
    assert ordered["status"] == "ORDERED" and ordered["result"] == "PENDING"
    with pytest.raises(facade.DomainError) as exc:
        facade.order_skin_test(
            plan["plan_id"], actor=ctx["nurse"], idempotency_key=key("skin-dup"),
        )
    assert exc.value.code == "SKIN_TEST_DUPLICATE_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.check_skin_test_gate(
            order_id=order["order_id"], plan_id=plan["plan_id"], actor=ctx["nurse"],
        )
    assert exc.value.code == "SKIN_TEST_NOT_COMPLETED_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.record_skin_test(
            ordered["skin_test_id"], "阴性", actor=ctx["nurse"], idempotency_key=key("skin-bad"),
        )
    assert exc.value.code == "SKIN_TEST_INVALID_RESULT_422"
    recorded = facade.record_skin_test(
        ordered["skin_test_id"], "NEGATIVE", actor=ctx["nurse"], idempotency_key="sk-record",
    )
    assert recorded["status"] == "ORDERED" and recorded["result"] == "NEGATIVE"
    with pytest.raises(facade.DomainError) as exc:
        facade.dual_sign_skin_test(
            ordered["skin_test_id"], password="bad", actor=ctx["nurse"],
            idempotency_key=key("skin-bad-auth"),
        )
    assert exc.value.code == "SKIN_TEST_SIGN_AUTH_FAILED_403"
    signed_a = facade.dual_sign_skin_test(
        ordered["skin_test_id"], password=STRONG, actor=ctx["nurse"],
        idempotency_key=key("skin-a"),
    )
    assert signed_a["status"] == "ORDERED" and signed_a["signer_slot"] == "A"
    with pytest.raises(facade.DomainError) as exc:
        facade.dual_sign_skin_test(
            ordered["skin_test_id"], password=STRONG, actor=ctx["nurse"],
            idempotency_key=key("skin-self"),
        )
    assert exc.value.code == "SKIN_TEST_SELF_SIGN_403"
    completed = facade.dual_sign_skin_test(
        ordered["skin_test_id"], password=STRONG, actor=ctx["nurse2"],
        idempotency_key="sk-b",
    )
    assert completed["status"] == "COMPLETED" and completed["signer_slot"] == "B"
    assert len(completed["signatures"]) == 2
    assert {sig["signer_slot"] for sig in completed["signatures"]} == {"A", "B"}
    assert len({sig["signer_id"] for sig in completed["signatures"]}) == 2
    assert completed["valid_until"] > completed["completed_at"]
    allowed = facade.check_skin_test_gate(
        order_id=order["order_id"], plan_id=plan["plan_id"], actor=ctx["nurse"],
    )
    assert allowed["allowed"] is True
    assert allowed["matched_record_id"] == ordered["skin_test_id"]
    assert SkinTestGateEvidence.objects.filter(decision="ALLOW").count() >= 1

    rec = SkinTestRecord.objects.get(pk=ordered["skin_test_id"])
    rtable = SkinTestRecord._meta.db_table
    assert "om_" in _raw_error(
        f'UPDATE "{rtable}" SET result = %s WHERE id = %s', ["POSITIVE", rec.pk.hex],
    )
    assert "om_" in _raw_error(f'DELETE FROM "{rtable}" WHERE id = %s', [rec.pk.hex])
    sig_table = SkinTestSignature._meta.db_table
    sig = SkinTestSignature.objects.filter(skin_test=rec).first()
    assert "om_" in _raw_error(
        f'UPDATE "{sig_table}" SET signer_id = %s WHERE id = %s',
        [ctx["pharmacist"].pk.hex, sig.pk.hex],
    )
    assert "om_" in _raw_error(f'DELETE FROM "{sig_table}" WHERE id = %s', [sig.pk.hex])
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            SkinTestRecord.objects.create(
                plan=OrderExecutionPlan.objects.get(pk=plan["plan_id"]),
                order_id=order["order_id"], encounter_id=ctx["encounter_id"],
                patient_id=ctx["patient_id"], drug_code="DRUG-SIM", status="ORDERED",
                result="PENDING", created_at=timezone.now(), version=0,
            )

    # 旧阴性仍有效，但新开 ORDERED/PENDING 记录必须成为最新并阻断放行
    facade.discontinue_order(
        order["order_id"], expected_version=order["version"], actor=ctx["doc"],
        idempotency_key=key("sk-stop-old"),
    )
    new_order = make_active_order(ctx, "DRUG-SIM", freq_code="TEMP", total_doses=1)
    new_plan = make_plans(ctx, new_order["order_id"])["plans"][0]
    time.sleep(0.002)
    new_ordered = facade.order_skin_test(
        new_plan["plan_id"], actor=ctx["nurse"], idempotency_key=key("skin-new-order"),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.check_skin_test_gate(
            order_id=new_order["order_id"], plan_id=new_plan["plan_id"], actor=ctx["nurse"],
        )
    assert exc.value.code == "SKIN_TEST_NOT_COMPLETED_409"
    facade.record_skin_test(
        new_ordered["skin_test_id"], "POSITIVE", actor=ctx["nurse"],
        idempotency_key=key("skin-new-record"),
    )
    facade.dual_sign_skin_test(
        new_ordered["skin_test_id"], password=STRONG, actor=ctx["nurse"],
        idempotency_key=key("skin-new-a"),
    )
    facade.dual_sign_skin_test(
        new_ordered["skin_test_id"], password=STRONG, actor=ctx["nurse2"],
        idempotency_key=key("skin-new-b"),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.check_skin_test_gate(
            order_id=new_order["order_id"], plan_id=new_plan["plan_id"], actor=ctx["nurse"],
        )
    assert exc.value.code == "SKIN_TEST_POSITIVE_409"

    # 药名相似但药码不同/大小写差异：精确匹配失败
    make_catalog("DRUG-SIM2", drug_name="Amoxicillin", requires_skin_test=True)
    other_order = make_active_order(ctx, "DRUG-SIM2", freq_code="TEMP", total_doses=1)
    other_plan = make_plans(ctx, other_order["order_id"])["plans"][0]
    with pytest.raises(facade.DomainError) as exc:
        facade.check_skin_test_gate(
            order_id=other_order["order_id"], plan_id=other_plan["plan_id"], actor=ctx["nurse"],
        )
    assert exc.value.code == "SKIN_TEST_DRUG_CODE_MISMATCH_422"
    with pytest.raises(facade.DomainError) as exc:
        facade.check_skin_test_gate(
            order_id=new_order["order_id"], plan_id=new_plan["plan_id"],
            drug_code="drug-sim", actor=ctx["nurse"],
        )
    assert exc.value.code == "SKIN_TEST_DRUG_CODE_MISMATCH_422"


@pytest.mark.django_db(transaction=True)
def test_skin_test_expiry_worker_and_expired_latest_blocks():
    ctx = setup_med("ske")
    make_catalog("DRUG-EXP", requires_skin_test=True)
    order = make_active_order(ctx, "DRUG-EXP", freq_code="TEMP", total_doses=1)
    plan = make_plans(ctx, order["order_id"])["plans"][0]
    ordered = facade.order_skin_test(
        plan["plan_id"], actor=ctx["nurse"], idempotency_key=key("exp-order"),
    )
    record = SkinTestRecord.objects.get(pk=ordered["skin_test_id"])
    now = timezone.now()
    for slot, signer in (("A", ctx["nurse"]), ("B", ctx["nurse2"])):
        SkinTestSignature.objects.create(
            skin_test=record, signer_id=signer.pk, signer_role_snapshot="nurse",
            auth_method="PASSWORD_REAUTH", signature_hash=slot * 64, signed_at=now,
            signer_slot=slot,
        )
    SkinTestRecord.objects.filter(pk=record.pk).update(
        result="NEGATIVE", status="COMPLETED", executed_at=now - timedelta(hours=3),
        completed_at=now - timedelta(hours=2), valid_until=now - timedelta(hours=1),
        version=int(record.version) + 1,
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.check_skin_test_gate(
            order_id=order["order_id"], plan_id=plan["plan_id"], actor=ctx["nurse"],
        )
    assert exc.value.code == "SKIN_TEST_EXPIRED_409"
    expired = facade.expire_skin_tests(batch_size=10)
    assert expired["expired_count"] >= 1
    record.refresh_from_db()
    assert record.status == "EXPIRED"
    with pytest.raises(facade.DomainError) as exc:
        facade.check_skin_test_gate(
            order_id=order["order_id"], plan_id=plan["plan_id"], actor=ctx["nurse"],
        )
    assert exc.value.code == "SKIN_TEST_EXPIRED_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.record_skin_test(
            record.pk, "NEGATIVE", actor=ctx["nurse"], idempotency_key=key("exp-record"),
        )
    assert exc.value.code == "SKIN_TEST_NOT_ORDERED_409"
