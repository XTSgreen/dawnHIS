"""医技/护理工作队列、逐条策略裁决、危急值能力位与空字符串标本关联回归测试。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.utils import timezone

from apps.diagnostics import facade
from apps.diagnostics.models import AccessPolicy, CriticalValueDelivery
from apps.orders_med import facade as orders
from apps.orders_med.models import DrugCatalog
from apps.patient_resource import facade as pr
from .helpers import (
    key, make_department, make_received, make_released_lab, make_user, register_patient, setup_diag,
)


def _make_foreign_order(ctx, prefix):
    opd = make_department("OPD", "门诊部")
    other_doc = make_user(f"{prefix}_other_doc", "outpatient_doc", opd)
    patient = register_patient(ctx["admin"], f"F{uuid4().hex[:8].upper()}", "外部患者", "OPD")
    enc = pr.create_encounter(
        patient["patient_id"], "OPD", mode="OUTPATIENT", attending_id=other_doc.pk,
        actor=ctx["admin"], idempotency_key=key(f"{prefix}-enc"),
    )
    code = f"FOREIGN-{uuid4().hex[:6]}"
    DrugCatalog.objects.create(
        drug_code=code, drug_name=code, dose_min=Decimal("0"), dose_max=Decimal("1000"),
        daily_max_dose=Decimal("0"), unit="mg", status="ACTIVE", version=1,
    )
    draft = orders.draft_order(
        enc["encounter_id"], code, "10", freq_code="TEMP", actor=other_doc,
        idempotency_key=key("f-draft"),
    )
    verified = orders.verify_order(
        draft["order_id"], expected_version=draft["version"], actor=other_doc,
        idempotency_key=key("f-verify"),
    )
    active = orders.activate_order(
        draft["order_id"], expected_version=verified["version"], actor=other_doc,
        idempotency_key=key("f-activate"),
    )
    return {"doc": other_doc, "patient": patient, "encounter": enc, "order": active}


@pytest.mark.django_db(transaction=True)
def test_technician_and_nurse_workqueues_scope_mask_and_can_ack():
    ctx = setup_diag("wq")
    applied = facade.apply_specimen(
        ctx["order_id"], patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
        item_codes=["K"], actor=ctx["nurse"], idempotency_key=key("wq-apply"),
    )
    make_received(ctx)
    lab = make_department("LAB", "检验科")
    lab_tech = make_user("wq_lab_tech", "technician", lab)
    released = make_released_lab(
        ctx, {"items": [{"item_code": "K", "value": "6.8", "flag": "CRITICAL"}]},
    )["report"]
    facade.create_imaging_report(
        ctx["order_id"], f"ACC-{uuid4().hex[:8]}", {"findings": "正常"},
        actor=ctx["tech"], idempotency_key=key("wq-img"),
    )
    delivery = CriticalValueDelivery.objects.get(
        report_id=released["report_id"], report_version=1, item_code="K",
    )

    foreign = _make_foreign_order(ctx, "wq")
    facade.apply_specimen(
        foreign["order"]["order_id"], patient_id=foreign["patient"]["patient_id"],
        encounter_id=foreign["encounter"]["encounter_id"], item_codes=["K"],
        actor=foreign["doc"], idempotency_key=key("wq-foreign"),
    )

    # 医技无参数刷新 4 个核心列表
    tech_specimens = facade.list_specimens(ctx["tech"])
    assert tech_specimens["count"] >= 1
    assert facade.list_objects(ctx["tech"], resource_type="lab_report")["count"] >= 1
    assert facade.list_objects(ctx["tech"], resource_type="imaging_report")["count"] >= 1
    tech_critical = facade.list_objects(ctx["tech"], resource_type="critical_value")
    assert any(item["delivery_id"] == str(delivery.pk) for item in tech_critical["items"])
    assert all(item["can_ack"] is False for item in tech_critical["items"])

    # 医技按明确患者/就诊查询，不要求 LAB 等于临床就诊科室
    explicit_spec = facade.list_specimens(
        lab_tech, patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
    )
    assert explicit_spec["count"] >= 1
    explicit_lab = facade.list_objects(
        lab_tech, resource_type="lab_report", patient_id=ctx["patient_id"],
        encounter_id=ctx["encounter_id"],
    )
    assert explicit_lab["count"] >= 1
    detail = facade.get_detail(
        lab_tech, "lab_report", released["report_id"],
        patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
    )
    assert detail["report_id"] == released["report_id"]

    # 护理无参数仅见本科室病区待采集标本，跨病区不泄露
    nurse_specimens = facade.list_specimens(ctx["nurse"])
    ids = {item["specimen_id"] for item in nurse_specimens["items"]}
    assert applied["specimen_id"] in ids
    assert all(item["status"] == "APPLIED" for item in nurse_specimens["items"])
    foreign_spec = facade.list_specimens(ctx["nurse"], status="APPLIED")
    assert foreign_spec["count"] == nurse_specimens["count"]
    nurse_critical = facade.list_objects(ctx["nurse"], resource_type="critical_value")
    assert any(item["delivery_id"] == str(delivery.pk) for item in nurse_critical["items"])
    assert all(item["can_ack"] is False for item in nurse_critical["items"])

    # 执业医师危急值 DTO can_ack 为 True；非交付/升级态为 False
    doc_detail = facade.get_detail(
        ctx["doc"], "critical_value", delivery.pk,
        patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
    )
    assert doc_detail["can_ack"] is True
    acked = CriticalValueDelivery.objects.filter(pk=delivery.pk).update(status="ACKED")
    assert acked == 1
    doc_acked = facade.get_detail(
        ctx["doc"], "critical_value", delivery.pk,
        patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
    )
    assert doc_acked["can_ack"] is False

    # 工作队列逐条策略：MASK 后再返回，DENY 后计数与分页排除
    now = timezone.now()
    AccessPolicy.objects.create(
        role_code="technician", resource_type="lab_report", action="LIST",
        scope_rule={"allow": True}, field_mask={"result_json": "MASK"},
        effective_from=now - timedelta(hours=1), status="ACTIVE", version=1,
    )
    masked = facade.list_objects(ctx["tech"], resource_type="lab_report")
    row = next(item for item in masked["items"] if item["report_id"] == released["report_id"])
    assert row["result_json"] == "[MASKED]" and masked["masked"] is True
    AccessPolicy.objects.create(
        role_code="technician", resource_type="lab_report", action="LIST",
        scope_rule={"allow": False}, field_mask={},
        effective_from=now, status="ACTIVE", version=2,
    )
    denied = facade.list_objects(ctx["tech"], resource_type="lab_report")
    assert denied["count"] == 0 and denied["items"] == []
    assert denied["decision"]["decision"] == "DENY"

    # purposes 策略分支真正生效
    AccessPolicy.objects.create(
        role_code="outpatient_doc", resource_type="critical_value", action="READ",
        scope_rule={"allow": True, "purposes": ["RESEARCH"]}, field_mask={},
        effective_from=now - timedelta(hours=1), status="ACTIVE", version=1,
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.get_detail(
            ctx["doc"], "critical_value", delivery.pk, purpose="CLINICAL",
            patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
        )
    assert exc.value.code == "POLICY_PURPOSE_DENIED" and exc.value.status_code == 403


@pytest.mark.django_db(transaction=True)
def test_specimen_apply_blank_patient_and_encounter_are_none():
    ctx = setup_diag("blank")
    applied = facade.apply_specimen(
        ctx["order_id"], patient_id="", encounter_id="", item_codes=["K"],
        actor=ctx["nurse"], idempotency_key=key("blank-apply"),
    )
    assert applied["patient_id"] == ctx["patient_id"]
    assert applied["encounter_id"] == ctx["encounter_id"]
