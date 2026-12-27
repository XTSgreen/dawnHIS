"""包装剂量换算、跨病区皮试/审批隔离、空串给药、STAT 排程与药房工作集回归测试。"""

from __future__ import annotations

from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from apps.orders_med import facade
from apps.patient_resource import facade as pr
from .helpers import (
    STRONG, issue_token, key, make_active_order, make_batch, make_catalog,
    make_department, make_dispensed_order, make_plans, make_user, register_patient, setup_med,
)


@pytest.mark.django_db(transaction=True)
def test_pack_dose_conversion_and_seed_units():
    ctx = setup_med("unit")
    make_catalog("ATOR-20", pack_dose=Decimal("20"))
    order = make_active_order(ctx, "ATOR-20", dose="20", total_doses=1, freq_code="TEMP")
    assert order["authorized_qty"] == "1.0000"
    make_catalog("ATOR-40", pack_dose=Decimal("20"))
    order2 = make_active_order(ctx, "ATOR-40", dose="30", total_doses=1, freq_code="TEMP")
    assert order2["authorized_qty"] == "2.0000"


@pytest.mark.django_db(transaction=True)
def test_skin_test_and_override_approval_ward_isolation():
    ctx = setup_med("b2iso")
    make_catalog("SK-ED", requires_skin_test=True)
    ed_order = make_active_order(ctx, "SK-ED", freq_code="TEMP", total_doses=1)
    ed_plan = make_plans(ctx, ed_order["order_id"])["plans"][0]
    ed_skin = facade.order_skin_test(
        ed_plan["plan_id"], actor=ctx["nurse"], idempotency_key=key("b2-sk-ed"),
    )
    make_catalog("OV-ED")
    ov_ed_order = make_active_order(ctx, "OV-ED", freq_code="TEMP", total_doses=1)
    ov_ed_plan = make_plans(ctx, ov_ed_order["order_id"])["plans"][0]
    ed_token = issue_token(ctx, ov_ed_order, ov_ed_plan["plan_id"], key_value=key("b2-ov-ed"))

    opd = make_department("OPD", "门诊部")
    opd_doc = make_user("b2iso_opd_doc", "outpatient_doc", opd)
    opd_nurse = make_user("b2iso_opd_nurse", "nurse", opd)
    opd_patient = register_patient(
        ctx["admin"], "B2ISOOPD01", "门诊患者", department_code="OPD", key_suffix="b2-iso-opd",
    )
    opd_enc = pr.create_encounter(
        opd_patient["patient_id"], "OPD", mode="OUTPATIENT", attending_id=opd_doc.pk,
        actor=ctx["admin"], idempotency_key=key("b2-opd-enc"),
    )
    opd_ctx = {"encounter_id": opd_enc["encounter_id"], "doc": opd_doc}
    make_catalog("SK-OPD", requires_skin_test=True)
    opd_order = make_active_order(opd_ctx, "SK-OPD", freq_code="TEMP", total_doses=1)
    opd_plan = make_plans(opd_ctx, opd_order["order_id"])["plans"][0]
    opd_skin = facade.order_skin_test(
        opd_plan["plan_id"], actor=opd_doc, idempotency_key=key("b2-sk-opd"),
    )
    make_catalog("OV-OPD")
    ov_opd_order = make_active_order(opd_ctx, "OV-OPD", freq_code="TEMP", total_doses=1)
    ov_opd_plan = make_plans(opd_ctx, ov_opd_order["order_id"])["plans"][0]
    opd_token = facade.issue_override_approval(
        ov_opd_order["patient_id"], ov_opd_order["encounter_id"], ov_opd_order["order_id"],
        ov_opd_plan["plan_id"], "WINDOW_OVERRIDE", "CLINICAL_NECESSITY",
        requester_id=opd_nurse.pk, password=STRONG, session_id="b2-opd-sess",
        actor=opd_doc, idempotency_key=key("b2-ov-opd"),
    )

    sk_list = facade.list_skin_tests(actor=ctx["nurse"])
    skin_ids = {item["skin_test_id"] for item in sk_list["skin_tests"]}
    assert ed_skin["skin_test_id"] in skin_ids
    assert opd_skin["skin_test_id"] not in skin_ids
    with pytest.raises(facade.DomainError) as exc:
        facade.get_skin_test(opd_skin["skin_test_id"], actor=ctx["nurse"])
    assert exc.value.status_code == 403
    with pytest.raises(facade.DomainError) as exc:
        facade.list_skin_tests(patient_id=opd_patient["patient_id"], actor=ctx["nurse"])
    assert exc.value.status_code == 403
    assert facade.get_skin_test(opd_skin["skin_test_id"], actor=ctx["admin"])["skin_test_id"] == (
        opd_skin["skin_test_id"]
    )

    approvals = facade.list_override_approvals(actor=ctx["nurse"])
    approval_nos = {item["approval_no"] for item in approvals["approvals"]}
    assert ed_token["approval_no"] in approval_nos
    assert opd_token["approval_no"] not in approval_nos
    with pytest.raises(facade.DomainError) as exc:
        facade.get_override_approval(opd_token["approval_no"], actor=ctx["nurse"])
    assert exc.value.status_code == 403
    with pytest.raises(facade.DomainError) as exc:
        facade.list_override_approvals(order_id=ov_opd_order["order_id"], actor=ctx["nurse"])
    assert exc.value.status_code == 403
    assert facade.get_override_approval(
        opd_token["approval_no"], actor=ctx["admin"],
    )["approval_no"] == opd_token["approval_no"]


@pytest.mark.django_db(transaction=True)
def test_blank_order_and_patient_ids_and_stat_schedule():
    ctx = setup_med("b2blank")
    make_catalog("DRUG-BLANK")
    dispensed = make_dispensed_order(
        ctx, "DRUG-BLANK", dose="10", total_doses=1,
        order_kwargs={"freq_code": "TEMP"},
    )
    result = facade.execute_medication_administration(
        dispensed["plan"]["plan_id"], order_id="", patient_id="",
        patient_no=ctx["mrn"], batch_no="B1", dose_given="10", route="PO",
        actor=ctx["nurse"], idempotency_key=key("b2-blank-admin"),
    )
    assert result["status"] == "EXECUTED"

    stat_ctx = setup_med("b2stat")
    make_catalog("STAT-DRUG")
    stat_order = make_active_order(
        stat_ctx, "STAT-DRUG", freq_code="STAT", total_doses=1,
    )
    plans = make_plans(stat_ctx, stat_order["order_id"])
    assert plans["total_count"] == 1
    assert plans["plans"][0]["rule_type"] == "STAT"
    assert plans["plans"][0]["status"] == "READY"


@pytest.mark.django_db(transaction=True)
def test_pharmacist_review_queue_and_dual_warehouse_recall():
    ctx = setup_med("b2wq")
    make_catalog("RCL-DRUG")
    order = make_active_order(ctx, "RCL-DRUG", freq_code="TEMP", total_doses=1)
    assert facade.list_order_workqueue(ctx["doc"])["count"] == 0
    queue = facade.list_order_workqueue(
        ctx["pharmacist"], status="ACTIVE", review_status="PENDING",
    )
    assert any(item["order_id"] == order["order_id"] for item in queue["orders"])
    assert queue["items"] == queue["orders"]
    client = APIClient()
    client.force_authenticate(ctx["pharmacist"])
    response = client.get(
        "/api/v3/orders-med/orders?status=ACTIVE&review_status=PENDING",
    )
    assert response.status_code == 200
    payload = response.json()
    assert any(item["order_id"] == order["order_id"] for item in payload["orders"])
    assert payload["count"] >= 1

    make_batch("RCL-DRUG", warehouse_id="OPD_PHARM", batch_no="SAME-B2", ctx=ctx)
    target = make_batch("RCL-DRUG", warehouse_id="IPD_PHARM", batch_no="SAME-B2", ctx=ctx)
    with pytest.raises(facade.DomainError) as exc:
        facade.create_drug_recall(
            drug_code="RCL-DRUG", batch_no="SAME-B2", actor=ctx["pharmacist"],
            idempotency_key=key("b2-rcl-ambiguous"),
        )
    assert exc.value.code == "RECALL_SCOPE_INVALID_422"
    recall = facade.create_drug_recall(
        drug_code="RCL-DRUG", batch_no="SAME-B2", warehouse_id="IPD_PHARM",
        actor=ctx["pharmacist"], idempotency_key=key("b2-rcl-target"),
    )
    assert recall["batch_id"] == str(target.pk)
    assert recall["warehouse_id"] == "IPD_PHARM"
