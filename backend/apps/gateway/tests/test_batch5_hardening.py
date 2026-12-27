"""患者上下文药师协同边界、乱序停嘱保护、Outbox 失败回滚重试与频次排程回归测试。"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing import facade as billing
from apps.billing.models import ChargeItem
from apps.diagnostics.models import Specimen
from apps.gateway.services.outbox_projector import process_outbox_once
from apps.kernel.middleware import get_request_id
from apps.kernel.models import OutboxEvent
from apps.orders_med import facade as orders
from apps.orders_med.models import OrderExecutionPlan
from dawn_his.exceptions import DomainError
from .test_dataflow_reactive import _active_order, _drug_catalog, _setup
from .test_gateway_integration import _dept, _user


@pytest.mark.django_db(transaction=True)
def test_pharmacist_cross_dept_context_requires_drug_order_or_dispense():
    ctx = _setup("b5ph")
    pharm_dept = _dept("OPD_PHARM", "门诊药房")
    pharm = _user("b5ph_cross_pharm", "pharmacist", pharm_dept)
    _drug_catalog("LAB-ONLY-B5", pack_dose="1", unit_price="30.00", kind="SERVICE")
    _active_order(ctx, "LAB-ONLY-B5", dose="1", order_type="LAB")

    client = APIClient()
    client.force_authenticate(user=pharm)
    url = f"/api/v3/gateway/patient-context?encounter_id={ctx['encounter_id']}"
    denied = client.get(url)
    assert denied.status_code == 403

    _drug_catalog("ATOR-20")
    _active_order(ctx, "ATOR-20", dose="20")
    allowed = client.get(url)
    assert allowed.status_code == 200
    body = allowed.json()
    assert body["patient"]["patient_id"] == ctx["patient_id"]
    assert body["patient"]["name"] == f"{ctx['prefix']}患者秘名"
    assert body["scope"]["role"] == "pharmacist"
    assert body["scope"]["minimal"] is False


@pytest.mark.django_db(transaction=True)
def test_out_of_order_activation_after_discontinue_creates_nothing():
    ctx = _setup("b5ooo")
    _drug_catalog("ATOR-20")
    med = _active_order(ctx, "ATOR-20", dose="20")
    orders.discontinue_order(
        med["order_id"], reason_code="CLINICAL_CHANGE",
        expected_version=med["version"], actor=ctx["doc"],
        idempotency_key="b5-ooo-stop-med",
    )
    _drug_catalog("LAB-OOO-B5", pack_dose="1", unit_price="30.00", kind="SERVICE")
    lab = _active_order(ctx, "LAB-OOO-B5", dose="1", order_type="LAB")
    orders.discontinue_order(
        lab["order_id"], reason_code="CLINICAL_CHANGE",
        expected_version=lab["version"], actor=ctx["doc"],
        idempotency_key="b5-ooo-stop-lab",
    )
    process_outbox_once(limit=100)
    assert not ChargeItem.objects.filter(
        source_id__in=[med["order_id"], lab["order_id"]],
    ).exists()
    assert not OrderExecutionPlan.objects.filter(order_id=med["order_id"]).exists()
    assert not Specimen.objects.filter(order_id=lab["order_id"]).exists()


@pytest.mark.django_db(transaction=True)
def test_outbox_projection_exception_rolls_back_and_retries_without_losing_todo(monkeypatch):
    ctx = _setup("b5fail")
    _drug_catalog("ATOR-20")
    order = _active_order(ctx, "ATOR-20", dose="20")
    nonpublishable = OutboxEvent.objects.filter(
        topic="OrderActivated", aggregate_id=order["order_id"],
        status=OutboxEvent.STATUS_PENDING,
    ).order_by("created_at", "pk").first()
    assert nonpublishable is not None
    original = billing.ensure_order_draft_charge

    def boom(*args, **kwargs):
        raise RuntimeError("simulated database outage")

    monkeypatch.setattr(billing, "ensure_order_draft_charge", boom)
    first = process_outbox_once(limit=100)
    assert first["failed"] >= 1
    nonpublishable.refresh_from_db()
    assert nonpublishable.status == OutboxEvent.STATUS_PENDING
    assert nonpublishable.retry_count == 1
    assert not ChargeItem.objects.filter(source_id=order["order_id"]).exists()
    assert not OrderExecutionPlan.objects.filter(order_id=order["order_id"]).exists()

    monkeypatch.setattr(billing, "ensure_order_draft_charge", original)
    nonpublishable.available_at = timezone.now()
    nonpublishable.save(update_fields=["available_at"])
    second = process_outbox_once(limit=100)
    assert second["failed"] == 0
    nonpublishable.refresh_from_db()
    assert nonpublishable.status == OutboxEvent.STATUS_PUBLISHED
    assert nonpublishable.retry_count == 1
    charge = ChargeItem.objects.get(source_id=order["order_id"])
    assert charge.status == "DRAFT"
    assert OrderExecutionPlan.objects.filter(order_id=order["order_id"]).count() >= 1


@pytest.mark.django_db(transaction=True)
def test_qd_total_doses_ten_auto_dataflow_creates_ten_plans_and_consistent_charge_qty():
    ctx = _setup("b5qd")
    _drug_catalog("ATOR-20")
    order = _active_order(ctx, "ATOR-20", dose="20", freq_code="QD", total_doses=10)
    process_outbox_once(limit=100)
    plans = OrderExecutionPlan.objects.filter(order_id=order["order_id"]).order_by("seq")
    assert plans.count() == 10
    charge = ChargeItem.objects.get(source_id=order["order_id"])
    assert charge.qty == Decimal("10.0000")


@pytest.mark.django_db(transaction=True)
def test_request_id_rule_matches_nginx_64_char_allowlist():
    client = APIClient()
    for bad in ("with:colon", "x" * 65):
        response = client.get("/api/v3/health", HTTP_X_REQUEST_ID=bad)
        assert len(response["X-Request-Id"]) == 32
    good = "Abc._-" + "9" * 58
    response = client.get("/api/v3/health", HTTP_X_REQUEST_ID=good)
    assert response["X-Request-Id"] == good
    assert len(good) == 64


@pytest.mark.django_db(transaction=True)
def test_non_whitelisted_domain_error_propagates_and_outbox_retries(monkeypatch):
    ctx = _setup("b5dom")
    _drug_catalog("ATOR-20")
    order = _active_order(ctx, "ATOR-20", dose="20")
    target = OutboxEvent.objects.filter(
        topic="OrderActivated", aggregate_id=order["order_id"],
        status=OutboxEvent.STATUS_PENDING,
    ).order_by("created_at", "pk").first()
    assert target is not None
    original = billing.ensure_order_draft_charge

    def lock_conflict(*args, **kwargs):
        raise DomainError("LOCK_CONFLICT_409", "simulated lock conflict", 409)

    monkeypatch.setattr(billing, "ensure_order_draft_charge", lock_conflict)
    first = process_outbox_once(limit=100)
    assert first["failed"] >= 1
    target.refresh_from_db()
    assert target.status == OutboxEvent.STATUS_PENDING
    assert target.retry_count == 1
    assert not ChargeItem.objects.filter(source_id=order["order_id"]).exists()
    assert not OrderExecutionPlan.objects.filter(order_id=order["order_id"]).exists()

    monkeypatch.setattr(billing, "ensure_order_draft_charge", original)
    target.available_at = timezone.now()
    target.save(update_fields=["available_at"])
    second = process_outbox_once(limit=100)
    assert second["failed"] == 0
    target.refresh_from_db()
    assert target.status == OutboxEvent.STATUS_PUBLISHED
    assert ChargeItem.objects.filter(source_id=order["order_id"]).exists()


@pytest.mark.django_db(transaction=True)
def test_whitelisted_idempotent_domain_error_skips_and_publishes(monkeypatch):
    ctx = _setup("b5skip")
    _drug_catalog("ATOR-20")
    order = _active_order(ctx, "ATOR-20", dose="20")

    def duplicate_charge(*args, **kwargs):
        raise DomainError("BILL_DUPLICATE_CHARGE", "simulated duplicate", 409)

    monkeypatch.setattr(billing, "ensure_order_draft_charge", duplicate_charge)
    stats = process_outbox_once(limit=100)
    assert stats["failed"] == 0
    assert not ChargeItem.objects.filter(source_id=order["order_id"]).exists()
    assert OrderExecutionPlan.objects.filter(order_id=order["order_id"]).count() >= 1


@pytest.mark.django_db(transaction=True)
def test_async_outbox_projection_propagates_source_request_id():
    ctx = _setup("b5rid")
    _drug_catalog("ATOR-20")
    order = _active_order(ctx, "ATOR-20", dose="20")
    OutboxEvent.objects.all().delete()
    now = timezone.now()
    OutboxEvent.objects.create(
        topic="OrderActivated", aggregate_type="clinical_order",
        aggregate_id=order["order_id"],
        payload_json={
            "order_id": order["order_id"], "encounter_id": ctx["encounter_id"],
            "request_id": "trace-async-001",
        },
        status=OutboxEvent.STATUS_PENDING, available_at=now, created_at=now,
    )
    assert get_request_id() == ""
    process_outbox_once(limit=10)
    assert get_request_id() == ""
    downstream = OutboxEvent.objects.filter(topic="ChargeItemCreated").order_by(
        "-created_at", "pk",
    ).first()
    assert downstream is not None
    assert downstream.payload_json["request_id"] == "trace-async-001"
    assert downstream.payload_json["correlation_id"] == "trace-async-001"
