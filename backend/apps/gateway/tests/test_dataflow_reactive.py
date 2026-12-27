"""响应式数据流投影、收费台工作队列、患者上下文与 X-Request-Id 回归测试。"""

from __future__ import annotations

import json
from decimal import Decimal
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing import facade as billing
from apps.billing.models import ChargeItem, FeeCatalogItem
from apps.diagnostics import facade as diagnostics
from apps.diagnostics.models import CriticalValueDelivery, LabReport, Specimen
from apps.gateway.services.outbox_projector import process_outbox_once
from apps.kernel.models import AuditLog, OutboxEvent
from apps.orders_med import facade as orders
from apps.orders_med.models import (
    ClinicalOrder, DrugCatalog, OrderExecutionPlan, PatientAllergy,
)
from apps.patient_resource import facade as pr
from .test_gateway_integration import STRONG, _dept, _register, _user


def _setup(prefix: str) -> dict:
    ed = _dept("ED", "急诊科")
    opd = _dept("OPD", "门诊部")
    ctx = {
        "prefix": prefix, "ed": ed, "opd": opd,
        "admin": _user(f"{prefix}_admin", "sys_admin", ed),
        "doc": _user(f"{prefix}_doc", "outpatient_doc", ed),
        "other_doc": _user(f"{prefix}_other", "outpatient_doc", opd),
        "nurse": _user(f"{prefix}_nurse", "nurse", ed),
        "pharmacist": _user(f"{prefix}_pharm", "pharmacist", ed),
        "front": _user(f"{prefix}_front", "front_desk", ed),
        "tech": _user(f"{prefix}_tech", "technician", ed),
    }
    patient = _register(ctx["admin"], f"{prefix.upper()}P001", f"{prefix}患者秘名")
    encounter = pr.create_encounter(
        patient["patient_id"], "ED", mode="OUTPATIENT", attending_id=ctx["doc"].pk,
        actor=ctx["admin"], idempotency_key=f"{prefix}-enc",
    )
    ctx.update({
        "patient": patient, "patient_id": patient["patient_id"],
        "encounter_id": encounter["encounter_id"], "encounter": encounter,
    })
    return ctx


def _drug_catalog(code="ATOR-20", pack_dose="20", unit_price="35.00", kind="DRUG"):
    DrugCatalog.objects.create(
        drug_code=code, drug_name=code, dose_min=Decimal("0"), dose_max=Decimal("1000"),
        daily_max_dose=Decimal("0"), unit="mg", pack_dose=Decimal(str(pack_dose)),
        status="ACTIVE", version=1,
    )
    FeeCatalogItem.objects.create(
        code=code, name=code, charge_kind=kind, unit="盒",
        unit_price=Decimal(str(unit_price)), is_active=True, version=1,
    )


def _active_order(ctx, code="ATOR-20", dose="20", order_type="DRUG", freq_code="QD",
                  total_doses=None):
    suffix = uuid4().hex[:8]
    draft = orders.draft_order(
        ctx["encounter_id"], code, dose, dose_unit="mg", route="PO",
        freq_code=freq_code, order_type=order_type, total_doses=total_doses,
        actor=ctx["doc"], idempotency_key=f"df-draft-{suffix}",
    )
    verified = orders.verify_order(
        draft["order_id"], expected_version=draft["version"], opinion="ok",
        actor=ctx["doc"], idempotency_key=f"df-verify-{suffix}",
    )
    return orders.activate_order(
        draft["order_id"], expected_version=verified["version"], actor=ctx["doc"],
        idempotency_key=f"df-activate-{suffix}",
    )


def _replay_activated_event(order: dict) -> None:
    now = timezone.now()
    OutboxEvent.objects.create(
        topic="OrderActivated", aggregate_type="clinical_order",
        aggregate_id=order["order_id"],
        payload_json={"order_id": order["order_id"], "encounter_id": order["encounter_id"]},
        status=OutboxEvent.STATUS_PENDING, available_at=now, created_at=now,
    )


@pytest.mark.django_db(transaction=True)
def test_order_activated_materializes_charge_and_schedule_idempotently():
    ctx = _setup("dfa")
    _drug_catalog("ATOR-20")
    order = _active_order(ctx, "ATOR-20", dose="20")
    process_outbox_once(limit=100)

    charges = ChargeItem.objects.filter(source_type="ORDER", source_id=order["order_id"])
    assert charges.count() == 1
    charge = charges.first()
    assert charge.status == "DRAFT"
    assert charge.qty == Decimal("1")
    assert charge.amount == Decimal("35.00")
    assert charge.idempotency_key == f"dataflow:charge:{order['order_id']}"
    plans = OrderExecutionPlan.objects.filter(order_id=order["order_id"])
    assert plans.count() >= 1
    plan_count = plans.count()

    _replay_activated_event(order)
    process_outbox_once(limit=100)
    assert ChargeItem.objects.filter(
        source_type="ORDER", source_id=order["order_id"],
    ).count() == 1
    assert OrderExecutionPlan.objects.filter(order_id=order["order_id"]).count() == plan_count
    assert Specimen.objects.filter(order_id=order["order_id"]).count() == 0


@pytest.mark.django_db(transaction=True)
def test_lab_order_activated_materializes_requested_specimen_and_collect_flow():
    ctx = _setup("dfl")
    _drug_catalog("LAB-CBC", pack_dose="1", unit_price="30.00", kind="SERVICE")
    order = _active_order(ctx, "LAB-CBC", dose="1", order_type="LAB")
    process_outbox_once(limit=100)

    specs = list(Specimen.objects.filter(order_id=order["order_id"]))
    assert len(specs) == 1
    specimen = specs[0]
    assert specimen.status == "REQUESTED"
    assert specimen.item_codes == ["LAB-CBC"]
    assert specimen.barcode.startswith("SPEC-")

    collected = diagnostics.collect_specimen(
        str(specimen.pk), barcode=specimen.barcode, actor=ctx["nurse"],
        idempotency_key="df-collect-1",
    )
    assert collected["status"] == "COLLECTED"
    tech_queue = diagnostics.list_specimens(
        ctx["tech"], patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
    )
    assert any(
        item["specimen_id"] == str(specimen.pk) and item["status"] == "COLLECTED"
        for item in tech_queue["items"]
    )


@pytest.mark.django_db(transaction=True)
def test_order_discontinued_voids_draft_cancels_plans_and_uncollected_specimen():
    ctx = _setup("dfs")
    _drug_catalog("ATOR-20")
    med = _active_order(ctx, "ATOR-20", dose="20")
    process_outbox_once(limit=100)
    ChargeItem.objects.get(source_id=med["order_id"])
    assert OrderExecutionPlan.objects.filter(order_id=med["order_id"]).exists()
    orders.discontinue_order(
        med["order_id"], reason_code="CLINICAL_CHANGE", expected_version=med["version"],
        actor=ctx["doc"], idempotency_key="df-stop-med",
    )
    process_outbox_once(limit=100)
    assert ChargeItem.objects.get(source_id=med["order_id"]).status == "VOID"
    assert not OrderExecutionPlan.objects.filter(
        order_id=med["order_id"], status__in=("PLANNED", "READY", "PAUSED", "RUNNING"),
    ).exists()

    ctx2 = _setup("dfs2")
    _drug_catalog("LAB-TROP", pack_dose="1", unit_price="120.00", kind="SERVICE")
    lab = _active_order(ctx2, "LAB-TROP", dose="1", order_type="LAB")
    process_outbox_once(limit=100)
    specimen = Specimen.objects.get(order_id=lab["order_id"])
    assert specimen.status == "REQUESTED"
    orders.discontinue_order(
        lab["order_id"], reason_code="CLINICAL_CHANGE", expected_version=lab["version"],
        actor=ctx2["doc"], idempotency_key="df-stop-lab",
    )
    process_outbox_once(limit=100)
    specimen.refresh_from_db()
    assert specimen.status == "CANCELLED"


@pytest.mark.django_db(transaction=True)
def test_settled_charge_is_preserved_on_order_discontinue():
    ctx = _setup("dfp")
    _drug_catalog("ATOR-20")
    order = _active_order(ctx, "ATOR-20", dose="20")
    process_outbox_once(limit=100)
    charge = ChargeItem.objects.get(source_id=order["order_id"])
    billing.open_shift(
        cashier_id=ctx["front"].pk, opening_float="0.00",
        actor=ctx["front"], idempotency_key="df-shift-open",
    )
    settled = billing.settle_charge(
        str(charge.pk), actor=ctx["front"], idempotency_key="df-settle-1",
    )
    assert settled["status"] == "SETTLED"
    orders.discontinue_order(
        order["order_id"], reason_code="CLINICAL_CHANGE", expected_version=order["version"],
        actor=ctx["doc"], idempotency_key="df-stop-settled",
    )
    process_outbox_once(limit=100)
    charge.refresh_from_db()
    assert charge.status == "SETTLED"


@pytest.mark.django_db(transaction=True)
def test_billing_charges_no_params_returns_front_desk_queue_and_clinical_still_403():
    ctx = _setup("dfq")
    _drug_catalog("ATOR-20")
    order = _active_order(ctx, "ATOR-20", dose="20")
    process_outbox_once(limit=100)

    client = APIClient()
    client.force_authenticate(user=ctx["front"])
    response = client.get("/api/v3/billing/charges")
    assert response.status_code == 200
    payload = response.json()
    row = next(
        item for item in payload["items"]
        if item["order_id"] == order["order_id"]
    )
    assert row["status"] == "DRAFT"
    assert row["department_code"] == "ED"
    assert row["total_amount"] == "35.00"
    assert "*" in row["patient_name"]
    assert row["patient_name"] != f"{ctx['prefix']}患者秘名"
    filtered = client.get("/api/v3/billing/charges?status=DRAFT,PARTIAL")
    assert filtered.status_code == 200
    assert any(item["order_id"] == order["order_id"] for item in filtered.json()["items"])

    client.force_authenticate(user=ctx["other_doc"])
    assert client.get("/api/v3/billing/charges").status_code == 403
    assert client.get(
        f"/api/v3/billing/charges?encounter_id={ctx['encounter_id']}"
    ).status_code == 403


@pytest.mark.django_db(transaction=True)
def test_patient_context_aggregates_alerts_workflow_and_minimizes_finance_view():
    ctx = _setup("dfc")
    _drug_catalog("ATOR-20")
    _drug_catalog("LAB-CBC", pack_dose="1", unit_price="30.00", kind="SERVICE")
    med = _active_order(ctx, "ATOR-20", dose="20")
    lab = _active_order(ctx, "LAB-CBC", dose="1", order_type="LAB")
    process_outbox_once(limit=100)

    now = timezone.now()
    order_obj = ClinicalOrder.objects.get(pk=med["order_id"])
    plan_obj = OrderExecutionPlan.objects.filter(order=order_obj).first()
    PatientAllergy.objects.create(
        patient_id=ctx["patient_id"], allergen_code="PEN", allergen_name="青霉素",
        reaction="皮疹", severity="HIGH", status="ACTIVE", version=1,
    )
    skin = orders.order_skin_test(
        str(plan_obj.pk), actor=ctx["nurse"], idempotency_key="df-skin-order",
    )
    orders.record_skin_test(
        skin["skin_test_id"], "NEGATIVE", actor=ctx["nurse"],
        idempotency_key="df-skin-record",
    )
    orders.dual_sign_skin_test(
        skin["skin_test_id"], password=STRONG, actor=ctx["nurse"],
        idempotency_key="df-skin-sign-a",
    )
    orders.dual_sign_skin_test(
        skin["skin_test_id"], password=STRONG, actor=ctx["doc"],
        idempotency_key="df-skin-sign-b",
    )
    specimen = Specimen.objects.get(order_id=lab["order_id"])
    report = LabReport.objects.create(
        specimen=specimen, order_id=lab["order_id"], patient_id=ctx["patient_id"],
        encounter_id=ctx["encounter_id"], version=1, status="RELEASED",
        result_json={}, snapshot_hash="a" * 64, current=True, late_after_stop=False,
        published_at=now,
    )
    CriticalValueDelivery.objects.create(
        report=report, report_version=1, item_code="TROP", value_hash="b" * 64,
        value_snapshot={"flag": "CRITICAL", "value": "5.0"}, rule_version="v1",
        target_doctor_id=ctx["doc"].pk, patient_id=ctx["patient_id"],
        encounter_id=ctx["encounter_id"], status="DELIVERED", delivered_at=now, version=1,
    )

    client = APIClient()
    client.force_authenticate(user=ctx["doc"])
    response = client.get(
        f"/api/v3/gateway/patient-context?encounter_id={ctx['encounter_id']}"
    )
    assert response.status_code == 200
    body = response.json()
    assert body["patient"]["patient_id"] == ctx["patient_id"]
    assert body["patient"]["name"] == f"dfc患者秘名"
    assert body["patient"]["sex"] == "M"
    assert body["patient"]["age_display"].endswith("岁")
    assert body["encounter"]["encounter_type"] == "OUTPATIENT"
    assert body["encounter"]["status"] == "ACTIVE"
    assert body["encounter"]["department_code"] == "ED"
    assert body["encounter"]["department_name"] == "急诊科"
    assert body["alerts"]["allergies"][0]["code"] == "PEN"
    assert body["alerts"]["skin_tests"][0]["drug_code"] == "ATOR-20"
    assert body["alerts"]["skin_tests"][0]["result"] == "NEGATIVE"
    assert body["alerts"]["skin_tests"][0]["expires_at"]
    assert body["alerts"]["unacked_critical_count"] == 1
    critical = body["alerts"]["unacked_criticals"][0]
    assert critical["item_code"] == "TROP" and critical["severity"] == "CRITICAL"
    assert critical["status"] == "DELIVERED" and critical["can_ack"] is True
    workflow = body["workflow"]
    assert workflow["pending_review_orders"] >= 2
    assert workflow["active_orders"] >= 2
    assert workflow["unpaid_charges"] >= 2
    assert workflow["pending_schedules"] >= 1
    assert workflow["pending_specimens"] >= 1
    assert "pending_dispenses" in workflow

    client.force_authenticate(user=ctx["doc"])
    by_patient = client.get(
        f"/api/v3/gateway/patient-context?patient_id={ctx['patient_id']}"
    )
    assert by_patient.status_code == 200
    assert by_patient.json()["patient"]["patient_id"] == ctx["patient_id"]

    client.force_authenticate(user=ctx["other_doc"])
    assert client.get(
        f"/api/v3/gateway/patient-context?encounter_id={ctx['encounter_id']}"
    ).status_code == 403
    assert APIClient().get(
        f"/api/v3/gateway/patient-context?encounter_id={ctx['encounter_id']}"
    ).status_code == 401

    client.force_authenticate(user=ctx["front"])
    finance = client.get(
        f"/api/v3/gateway/patient-context?encounter_id={ctx['encounter_id']}"
    )
    assert finance.status_code == 200
    data = finance.json()
    assert "*" in data["patient"]["name"]
    assert data["patient"]["name"] != "dfc患者秘名"
    assert data["alerts"]["allergies"] == []
    assert data["alerts"]["skin_tests"] == []
    assert data["alerts"]["unacked_critical_count"] == 0
    assert data["alerts"]["unacked_criticals"] == []
    assert data["workflow"]["unpaid_charges"] >= 2
    raw = json.dumps(data, ensure_ascii=False)
    assert "青霉素" not in raw and "dfc患者秘名" not in raw


@pytest.mark.django_db(transaction=True)
def test_x_request_id_passthrough_response_audit_and_outbox():
    ctx = _setup("dfr")
    client = APIClient()
    login = client.post(
        "/api/v3/auth/login",
        {"username": ctx["admin"].username, "password": STRONG},
        format="json", HTTP_X_REQUEST_ID="trace-login-001",
    )
    assert login.status_code == 200
    assert login["X-Request-Id"] == "trace-login-001"
    login_audit = AuditLog.objects.filter(action="AUTH_LOGIN").order_by("-seq").first()
    assert login_audit.detail_json["request_id"] == "trace-login-001"

    health = client.get("/api/v3/health")
    assert len(health["X-Request-Id"]) == 32
    invalid = client.get("/api/v3/health", HTTP_X_REQUEST_ID="bad id!!")
    assert len(invalid["X-Request-Id"]) == 32

    FeeCatalogItem.objects.create(
        code="SVC-TRACE", name="诊察", charge_kind="SERVICE", unit="次",
        unit_price=Decimal("20.00"), is_active=True, version=1,
    )
    billing.open_shift(
        cashier_id=ctx["front"].pk, opening_float="0.00",
        actor=ctx["front"], idempotency_key="dfr-shift-open",
    )
    client.force_authenticate(user=ctx["front"])
    posted = client.post(
        "/api/v3/billing/charges",
        {
            "encounter_id": ctx["encounter_id"], "source_type": "ORDER",
            "source_id": str(uuid4()), "charge_kind": "SERVICE",
            "catalog_code": "SVC-TRACE", "qty": "1",
        },
        format="json", HTTP_X_REQUEST_ID="trace-charge-001",
        HTTP_IDEMPOTENCY_KEY="trace-charge-idem",
    )
    assert posted.status_code == 201
    assert posted["X-Request-Id"] == "trace-charge-001"
    audit = AuditLog.objects.filter(action="BILLING_CHARGE_POSTED").order_by("-seq").first()
    assert audit.detail_json["request_id"] == "trace-charge-001"
    outbox = OutboxEvent.objects.filter(topic="ChargePosted").order_by("-created_at").first()
    assert outbox.payload_json["request_id"] == "trace-charge-001"
    assert outbox.payload_json["correlation_id"] == "trace-charge-001"
