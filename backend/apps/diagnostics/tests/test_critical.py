"""危急值识别、送达、执业医师再认证确认、超时升级与不可变触发器测试。"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.diagnostics import facade
from apps.diagnostics.models import (
    CriticalValueAck, CriticalValueAttempt, CriticalValueDelivery, LabReport,
)
from .helpers import STRONG, key, make_received, make_released_lab, setup_diag


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


def _critical_result():
    return {
        "items": [
            {"item_code": "K", "value": "6.8", "unit": "mmol/L", "flag": "CRITICAL"},
            {"item_code": "NA", "value": "135", "unit": "mmol/L", "flag": "NORMAL"},
        ],
        "conclusion": "血钾危急值",
    }


@pytest.mark.django_db(transaction=True)
def test_critical_identify_deliver_ack_permissions_reauth_and_immutability():
    ctx = setup_diag("crit")
    specimen = make_received(ctx)
    # 草稿报告拒绝触发危急值
    draft = facade.create_lab_report(
        specimen["specimen_id"], _critical_result(), actor=ctx["tech"],
        idempotency_key=key("crit-draft"),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.identify_critical_values(draft["report_id"], actor=ctx["tech"])
    assert exc.value.code == "CRIT_REPORT_NOT_RELEASED" and exc.value.status_code == 409
    facade.verify_lab_report(draft["report_id"], expected_version=1, actor=ctx["tech"],
                             idempotency_key=key("crit-v"))
    released = facade.release_lab_report(draft["report_id"], expected_version=1,
                                         actor=ctx["tech"], idempotency_key=key("crit-r"))
    # 迟到报告也拒绝触发
    late = facade.create_lab_report(
        specimen["specimen_id"], _critical_result(), actor=ctx["tech"],
        idempotency_key=key("crit-late"), late_after_stop=True,
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.identify_critical_values(late["report_id"], actor=ctx["tech"])
    assert exc.value.code == "CRIT_REPORT_NOT_RELEASED"

    # 发布同事务自动识别并派送危急值，按 (report_id, report_version, item_code) 幂等
    delivery = CriticalValueDelivery.objects.get(
        report_id=released["report_id"], report_version=1, item_code="K",
    )
    delivery_id = str(delivery.pk)
    assert delivery.status == "DELIVERED" and delivery.target_doctor_id == ctx["doc"].pk
    assert delivery.value_snapshot["value"] == "6.8"
    assert CriticalValueAttempt.objects.filter(delivery_id=delivery_id).count() == 1
    with pytest.raises(facade.DomainError) as exc:
        facade.identify_critical_values(released["report_id"], actor=ctx["tech"],
                                        idempotency_key=key("identify-dup"))
    assert exc.value.code == "CRIT_DUPLICATE_DELIVERY" and exc.value.status_code == 409

    delivered = facade.deliver_critical_value(
        delivery_id, channel="IN_APP", actor=ctx["tech"], idempotency_key=key("deliver"),
    )
    assert delivered["status"] == "DELIVERED" and delivered["idempotent"] is True
    assert CriticalValueAttempt.objects.filter(delivery_id=delivery_id).count() == 1

    # 非执业医师一律 403（护士/技师/管理员）
    for unauthorized in (ctx["nurse"], ctx["tech"], ctx["admin"]):
        with pytest.raises(facade.DomainError) as exc:
            facade.acknowledge_critical_value(
                delivery_id, actor=unauthorized, password=STRONG, opinion="确认",
                idempotency_key=key("ack-unauth"),
            )
        assert exc.value.code == "CRIT_DOCTOR_UNAUTHORIZED" and exc.value.status_code == 403
    # 非目标医师/无诊疗关系 403
    for other in (ctx["other_doc"], ctx["other_ed_doc"]):
        with pytest.raises(facade.DomainError) as exc:
            facade.acknowledge_critical_value(
                delivery_id, actor=other, password=STRONG, opinion="确认",
                idempotency_key=key("ack-other"),
            )
        assert exc.value.code == "CRIT_ACK_NOT_TARGET" and exc.value.status_code == 403
    # 未重认证/错误口令 401
    with pytest.raises(facade.DomainError) as exc:
        facade.acknowledge_critical_value(
            delivery_id, actor=ctx["doc"], opinion="确认", idempotency_key=key("ack-nopwd"),
        )
    assert exc.value.code == "CRIT_REAUTH_REQUIRED" and exc.value.status_code == 401
    with pytest.raises(facade.DomainError) as exc:
        facade.acknowledge_critical_value(
            delivery_id, actor=ctx["doc"], password="wrong", opinion="确认",
            idempotency_key=key("ack-badpwd"),
        )
    assert exc.value.code == "CRIT_REAUTH_REQUIRED" and exc.value.status_code == 401
    # 空意见 422
    with pytest.raises(facade.DomainError) as exc:
        facade.acknowledge_critical_value(
            delivery_id, actor=ctx["doc"], password=STRONG, opinion="   ",
            idempotency_key=key("ack-empty"),
        )
    assert exc.value.status_code == 422

    ack = facade.acknowledge_critical_value(
        delivery_id, actor=ctx["doc"], password=STRONG,
        credential_method="PASSWORD_REAUTH", opinion="已床边复核并处置",
        evidence={"device": "ED-PC-01"}, session_id="sess-1", device_id="dev-1",
        idempotency_key=key("ack-ok"),
    )
    assert ack["status"] == "ACKED" and ack["credential_method"] == "PASSWORD_REAUTH"
    assert ack["opinion"] == "已床边复核并处置"
    assert ack["evidence"]["password_verified"] is True
    assert CriticalValueAck.objects.filter(delivery_id=delivery_id).count() == 1
    with pytest.raises(facade.DomainError) as exc:
        facade.acknowledge_critical_value(
            delivery_id, actor=ctx["doc"], password=STRONG, opinion="改签",
            idempotency_key=key("ack-again"),
        )
    assert exc.value.code == "CRIT_ALREADY_ACKED"

    # 确认记录与确认尝试只增不改；ACKED 不可回退
    ack_row = CriticalValueAck.objects.get(delivery_id=delivery_id)
    attempt_row = CriticalValueAttempt.objects.get(delivery=delivery_id)
    ack_table = CriticalValueAck._meta.db_table
    attempt_table = CriticalValueAttempt._meta.db_table
    msg = _raw_error(
        f'UPDATE "{ack_table}" SET opinion = %s WHERE id = %s', ["hack", ack_row.pk.hex])
    assert "diag_immut_criticalvalueack" in msg or "diag_immutable_table_mutation_forbidden" in msg
    msg = _raw_error(
        f'DELETE FROM "{ack_table}" WHERE id = %s', [ack_row.pk.hex])
    assert "diag_immut_criticalvalueack" in msg or "diag_immutable_table_mutation_forbidden" in msg
    msg = _raw_error(
        f'UPDATE "{attempt_table}" SET result = %s WHERE id = %s', ["ACKED", attempt_row.pk.hex])
    assert "diag_immut_criticalvalueattempt" in msg or "diag_immutable_table_mutation_forbidden" in msg
    msg = _raw_error(
        f'DELETE FROM "{attempt_table}" WHERE id = %s', [attempt_row.pk.hex])
    assert "diag_immut_criticalvalueattempt" in msg or "diag_immutable_table_mutation_forbidden" in msg
    delivery_table = CriticalValueDelivery._meta.db_table
    msg = _raw_error(
        f'UPDATE "{delivery_table}" SET status = %s WHERE id = %s',
        ["PENDING", CriticalValueDelivery.objects.get(pk=delivery_id).pk.hex])
    assert "diag_crit_delivery_status_u" in msg or "diag_critical_acked_regression" in msg
    msg = _raw_error(
        f'DELETE FROM "{delivery_table}" WHERE id = %s',
        [CriticalValueDelivery.objects.get(pk=delivery_id).pk.hex])
    assert "diag_crit_delivery_delete_d" in msg or "diag_critical_acked_immutable" in msg
    with pytest.raises(facade.DomainError) as exc:
        facade.escalate_critical_value(delivery_id, actor=ctx["admin"])
    assert exc.value.code == "CRIT_ALREADY_ACKED"
    closed = facade.close_critical_value(delivery_id, actor=ctx["tech"])
    assert closed["status"] == "CLOSED"


@pytest.mark.django_db(transaction=True)
def test_critical_timeout_escalates_without_auto_ack_or_close():
    ctx = setup_diag("escal")
    specimen = make_received(ctx)
    released = make_released_lab(ctx, _critical_result(), specimen=specimen)["report"]
    delivery = CriticalValueDelivery.objects.get(
        report_id=released["report_id"], item_code="K",
    )
    delivery_id = str(delivery.pk)
    assert delivery.status == "DELIVERED"
    old_time = timezone.now() - timedelta(minutes=60)
    CriticalValueDelivery.objects.filter(pk=delivery_id).update(created_at=old_time)
    result = facade.escalate_overdue_criticals(
        deadline_minutes=30, actor=ctx["admin"],
    )
    assert result["escalated_count"] >= 1
    row = CriticalValueDelivery.objects.get(pk=delivery_id)
    assert row.status == "ESCALATED" and row.escalation_level == 1
    assert row.acked_by is None and not CriticalValueAck.objects.filter(delivery_id=delivery_id).exists()
    assert CriticalValueAttempt.objects.filter(
        delivery_id=delivery_id, result="ESCALATED").count() == 1
    # 2 秒级重复巡检不得重复刷同级升级事件或饿死其他记录
    repeat = facade.escalate_overdue_criticals(deadline_minutes=30, actor=ctx["admin"])
    assert repeat["escalated_count"] == 0
    assert CriticalValueAttempt.objects.filter(
        delivery_id=delivery_id, result="ESCALATED").count() == 1
    again = facade.escalate_critical_value(delivery_id, reason="no_response", actor=ctx["admin"])
    assert again["status"] == "ESCALATED" and again["escalation_level"] == 2
    # 升级后仍需执业医师显式再认证确认，AI/系统不会代确认
    assert not CriticalValueAck.objects.filter(delivery_id=delivery_id).exists()
    acked = facade.acknowledge_critical_value(
        delivery_id, actor=ctx["doc"], password=STRONG, opinion="升级后确认处置",
        idempotency_key=key("escal-ack"),
    )
    assert acked["status"] == "ACKED"


@pytest.mark.django_db(transaction=True)
def test_physician_critical_pull_scoped_by_care_relationship():
    from apps.diagnostics.tests.helpers import register_patient
    from apps.patient_resource import facade as pr

    ctx = setup_diag("pull")
    specimen = make_received(ctx)
    released = make_released_lab(ctx, _critical_result(), specimen=specimen)["report"]
    own = CriticalValueDelivery.objects.get(report_id=released["report_id"], item_code="K")
    # 其他科室/非本人接诊危急值不得出现在补拉列表
    other_patient = register_patient(ctx["admin"], "PULL-OTHER-1", "其他患者", "OPD")
    other_enc = pr.create_encounter(
        other_patient["patient_id"], "OPD", mode="OUTPATIENT",
        attending_id=ctx["other_doc"].pk, actor=ctx["admin"],
        idempotency_key=key("pull-enc"),
    )
    foreign = CriticalValueDelivery.objects.create(
        report=LabReport.objects.get(pk=released["report_id"]),
        report_version=99, item_code="NA", value_snapshot={},
        target_doctor_id=ctx["other_doc"].pk,
        patient_id=other_patient["patient_id"], encounter_id=other_enc["encounter_id"],
        status="DELIVERED", version=1,
    )
    own_listing = facade.list_objects(ctx["doc"], resource_type="critical_value")
    ids = {item["delivery_id"] for item in own_listing["items"]}
    assert str(own.pk) in ids
    assert str(foreign.pk) not in ids
    other_listing = facade.list_objects(ctx["other_doc"], resource_type="critical_value")
    other_ids = {item["delivery_id"] for item in other_listing["items"]}
    assert str(foreign.pk) in other_ids and str(own.pk) not in other_ids
