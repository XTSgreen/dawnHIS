"""Gateway 组合根全量集成测试：发药闸门、Outbox Worker、AI 上下文、种子与角色隔离。"""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.ai_twin import facade as ai_twin
from apps.ai_twin.dto import GuardrailContextSnapshot
from apps.ai_twin.models import AIInvocationLog, AIPluginSlot
from apps.billing import facade as billing
from apps.billing.services.channel_adapter import StaticChannelAdapter
from apps.billing.models import ChargeItem, FeeCatalogItem
from apps.diagnostics import facade as diagnostics
from apps.emr import facade as emr
from apps.gateway.services.ai_orchestrator import invoke_ai_with_context
from apps.gateway.services.dispense_orchestrator import dispense_with_billing_gate
from apps.kernel import facade as kernel
from apps.kernel.models import (
    Department, EventLog, OutboxEvent, StaffUser,
)
from apps.orders_med import facade as orders
from apps.orders_med.models import (
    DrugCatalog, DrugInventoryBatch, PharmacyDispense,
)
from apps.patient_resource import facade as pr
from apps.patient_resource.models import (
    Bed, Encounter, Patient, QueueTicket,
)
from apps.realtime import facade as realtime
from apps.realtime.models import PublicBoardProjection, RealtimeEvent
from apps.realtime.sanitizer import PUBLIC_FORBIDDEN_FIELDS
from dawn_his.exceptions import DomainError

STRONG = "Prod#Admin2026x"
LICENSE_ROLES = {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}


def _dept(code: str, name: str | None = None) -> Department:
    dept, _ = Department.objects.get_or_create(
        code=code, defaults={"name": name or code, "is_active": True},
    )
    return dept


def _user(username: str, role: str, dept: Department, **extra) -> StaffUser:
    if role in LICENSE_ROLES:
        extra.setdefault("license_no", "LIC-2026-0001")
    extra.setdefault("display_name", username)
    extra.setdefault("assigned_store_codes", ["OPD_PHARM", "IPD_PHARM"])
    return StaffUser.objects.create_user(
        username=username, password=STRONG, staff_no=f"EMP-{username}",
        role=role, department=dept, is_demo_account=True, **extra,
    )


def _auth(user: StaffUser) -> dict[str, str]:
    dto = kernel.authenticate(username=user.username, password=STRONG)
    return {"HTTP_AUTHORIZATION": f"Bearer {dto.access_token}"}


def _register(admin: StaffUser, identifier: str, name: str) -> dict:
    identifier = identifier.replace("_", "").upper()
    dept_code = admin.department.code if admin.department else "ED"
    return pr.match_or_register_patient(
        [{"id_type": "PASSPORT", "issuer": "CN", "value": identifier}],
        name, "1990-01-01", "M", channel="STAFF", actor=admin,
        department_code=dept_code, idempotency_key=f"reg-{identifier}",
    )


def _slot_cmd(slot_key: str, mode: str = "AI_SHADOW") -> dict:
    return {
        "slot_key": slot_key, "mode": mode, "fallback_mode": "RULE_ONLY",
        "input_schema": {"type": "object", "properties": {"task": {"type": "string"}}},
        "output_schema": {"type": "object"}, "data_scope": {},
        "evidence_required": True, "min_confidence": "0.0000",
        "model_version": "dawn-med-14b-ft", "prompt_version": "p1",
        "timeout_ms": 3000, "cost_budget": "1.0000", "owner": "test",
        "whitelist_tags": [], "enabled": True,
    }


def _prepare_dispense_case(prefix: str, charge_qty: str | None = None) -> dict:
    ed = _dept("ED", "急诊科")
    admin = _user(f"{prefix}_admin", "sys_admin", ed)
    doc = _user(f"{prefix}_doc", "outpatient_doc", ed)
    pharmacist = _user(f"{prefix}_pharm", "pharmacist", ed)
    patient = _register(admin, f"{prefix.upper()}P001", f"{prefix}患者")
    encounter = pr.create_encounter(
        patient["patient_id"], "ED", mode="OUTPATIENT",
        attending_id=doc.pk, actor=admin, idempotency_key=f"{prefix}-enc",
    )
    drug_code = f"DRUG-{prefix.upper()}"
    DrugCatalog.objects.create(
        drug_code=drug_code, drug_name=drug_code, dose_min=Decimal("0"),
        dose_max=Decimal("1000"), daily_max_dose=Decimal("0"), unit="mg",
        status="ACTIVE", version=1,
    )
    batch = DrugInventoryBatch.objects.create(
        drug_code=drug_code, warehouse_id="OPD_PHARM",
        batch_no=f"B-{prefix}", expiry_date=timezone.localdate() + timedelta(days=60),
        on_hand=Decimal("100"), reserved=Decimal("0"), status="AVAILABLE", version=1,
    )
    draft = orders.draft_order(
        encounter["encounter_id"], drug_code, "10", dose_unit="mg", route="PO",
        freq_code="TEMP", max_doses=1, total_doses=1,
        actor=doc, idempotency_key=f"{prefix}-draft",
    )
    verified = orders.verify_order(
        draft["order_id"], expected_version=draft["version"], opinion="ok",
        actor=doc, idempotency_key=f"{prefix}-verify",
    )
    activated = orders.activate_order(
        draft["order_id"], expected_version=verified["version"],
        actor=doc, idempotency_key=f"{prefix}-activate",
    )
    orders.review_order(
        activated["order_id"], decision="APPROVED", opinion="ok",
        expected_version=activated["version"], actor=pharmacist,
        idempotency_key=f"{prefix}-review",
    )
    FeeCatalogItem.objects.create(
        code=drug_code, name=drug_code, charge_kind="DRUG",
        unit_price=Decimal("50.00"), is_active=True, version=1,
    )
    charge = billing.post_charge(
        encounter_id=encounter["encounter_id"], source_type="ORDER",
        source_id=activated["order_id"], charge_kind="DRUG",
        catalog_code=drug_code, qty=charge_qty or activated["authorized_qty"], actor=admin,
        idempotency_key=f"{prefix}-charge",
    )
    return {
        "admin": admin, "doc": doc, "pharmacist": pharmacist,
        "patient": patient, "encounter": encounter, "drug_code": drug_code,
        "batch": batch, "order": activated, "charge": charge,
    }


@pytest.mark.django_db(transaction=True)
def test_dispense_with_billing_gate_allows_settled_and_blocks_refunded():
    ok = _prepare_dispense_case("gate_ok")
    billing.settle_charge(
        ok["charge"]["charge_item_id"], actor=ok["admin"],
        idempotency_key="gate-ok-settle",
    )
    result = dispense_with_billing_gate(
        ok["pharmacist"], ok["order"]["order_id"], warehouse_id="OPD_PHARM",
        idempotency_key="gate-ok-dispense",
    )
    assert result["warehouse_id"] == "OPD_PHARM"
    assert result["billing_gate"]["allowed"] is True
    ok["batch"].refresh_from_db()
    assert ok["batch"].on_hand == Decimal("90")

    bad = _prepare_dispense_case("gate_bad")
    svc_code = "SVC-UNRELATED"
    FeeCatalogItem.objects.create(
        code=svc_code, name="无关服务", charge_kind="SERVICE",
        unit_price=Decimal("80.00"), is_active=True, version=1,
    )
    billing.post_charge(
        encounter_id=bad["encounter"]["encounter_id"], source_type="ORDER",
        source_id=uuid4(), charge_kind="SERVICE", catalog_code=svc_code,
        qty="1", actor=bad["admin"], idempotency_key="gate-bad-unrelated",
    )
    refund = billing.request_refund(
        charge_item_id=bad["charge"]["charge_item_id"], amount="50.00",
        breakdown={"self_pay": "50.00"}, reason="演示全额退费",
        refund_idempotency_key="gate-bad-refund", actor=bad["admin"],
    )
    billing.submit_refund(
        refund_id=refund["refund_id"], actor=bad["admin"],
        adapter=StaticChannelAdapter(refund_submit=lambda r, p: {
            "status": "ACCEPTED", "channel_refund_no": "CH-GATE-BAD-1",
        }),
    )
    billing.query_refund(
        refund_id=refund["refund_id"], actor=bad["admin"],
        adapter=StaticChannelAdapter(refund_query=lambda r, p: {
            "status": "SUCCESS", "channel_refund_no": "CH-GATE-BAD-1", "amount": "50.00",
        }),
    )
    with pytest.raises(DomainError) as exc:
        dispense_with_billing_gate(
            bad["pharmacist"], bad["order"]["order_id"], warehouse_id="OPD_PHARM",
            idempotency_key="gate-bad-dispense",
        )
    assert exc.value.code == "BILL_DISPENSE_BLOCKED_REFUNDED"
    assert exc.value.status_code == 409
    bad["batch"].refresh_from_db()
    assert bad["batch"].on_hand == Decimal("100")
    assert PharmacyDispense.objects.filter(order_id=bad["order"]["order_id"]).count() == 0


@pytest.mark.django_db(transaction=True)
def test_outbox_worker_once_projects_public_board_and_staff_events():
    ed = _dept("ED", "急诊科")
    admin = _user("out_admin", "sys_admin", ed)
    doc = _user("out_doc", "outpatient_doc", ed)
    nurse = _user("out_nurse", "nurse", ed)
    patient = _register(admin, "OUTP0001", "张秘密")
    encounter = pr.create_encounter(
        patient["patient_id"], "ED", mode="OUTPATIENT",
        attending_id=doc.pk, actor=admin, idempotency_key="out-enc",
    )
    now = timezone.now()
    queue_event = OutboxEvent.objects.create(
        topic="QueueCalled", aggregate_type="queue", aggregate_id=str(uuid4()),
        payload_json={
            "ticket_no": 12, "department_code": "ED", "room_id": "R1",
            "encounter_id": encounter["encounter_id"], "patient_name": "张秘密",
            "phone": "13800138000", "diagnosis": "隐私诊断",
        },
        status=OutboxEvent.STATUS_PENDING, available_at=now, created_at=now,
    )
    critical_event = OutboxEvent.objects.create(
        topic="diagnostics.critical.deliver", aggregate_type="critical_delivery",
        aggregate_id=str(uuid4()),
        payload_json={
            "delivery_id": str(uuid4()), "department_code": "ED",
            "target_doctor_id": str(doc.pk), "patient_name": "张秘密",
            "phone": "13800138000", "value_snapshot": {"result": "SECRET-RESULT"},
        },
        status=OutboxEvent.STATUS_PENDING, available_at=now, created_at=now,
    )
    session = realtime.create_session(nurse, "NURSE-01", department_code="ED")
    call_command("dawn_worker", "--once", verbosity=0)
    queue_event.refresh_from_db()
    critical_event.refresh_from_db()
    assert queue_event.status == OutboxEvent.STATUS_PUBLISHED
    assert critical_event.status == OutboxEvent.STATUS_PUBLISHED
    assert RealtimeEvent.objects.filter(event_type="QUEUE_CALLED").exists()
    assert RealtimeEvent.objects.filter(event_type="CRITICAL_VALUE_DELIVERED").exists()
    projection = PublicBoardProjection.objects.get(board_type="QUEUE")
    assert projection.ticket_no == "12" and "*" in projection.masked_name
    serialized = json.dumps({
        "board": {
            "ticket_no": projection.ticket_no, "masked_name": projection.masked_name,
            "department_code": projection.department_code,
        },
        "public_events": list(
            RealtimeEvent.objects.filter(is_public_safe=True).values_list(
                "safe_payload", flat=True,
            )
        ),
        "staff_events": list(
            RealtimeEvent.objects.filter(is_public_safe=False).values_list(
                "safe_payload", flat=True,
            )
        ),
    }, ensure_ascii=False)
    for secret in ("张秘密", "13800138000", "隐私诊断", "SECRET-RESULT"):
        assert secret not in serialized
    assert not (set(PUBLIC_FORBIDDEN_FIELDS) & set(projection.__dict__.keys()))
    replay = realtime.replay_events(session.session_id, after_seq=0, limit=200)
    assert any(item["event_type"] == "CRITICAL_VALUE_DELIVERED" for item in replay["events"])
    assert "13800138000" not in json.dumps(replay, ensure_ascii=False)

    # 手动 tick 仅 sys_admin / ops_director 可触发
    client = APIClient()
    client.force_authenticate(user=doc)
    assert client.post("/api/v3/gateway/worker/tick", {}, format="json").status_code == 403
    client.force_authenticate(user=admin)
    tick = client.post("/api/v3/gateway/worker/tick", {}, format="json")
    assert tick.status_code == 200 and "outbox" in tick.json()


@pytest.mark.django_db(transaction=True)
def test_invoke_ai_with_context_assembles_guardrail_snapshot():
    ed = _dept("ED", "急诊科")
    admin = _user("ai_admin", "sys_admin", ed)
    doc = _user("ai_doc", "outpatient_doc", ed)
    patient = _register(admin, "AIP0001", "患者甲")
    encounter = pr.create_encounter(
        patient["patient_id"], "ED", mode="OUTPATIENT",
        attending_id=doc.pk, actor=admin, idempotency_key="ai-enc",
    )
    draft = emr.save_note_draft(
        encounter["encounter_id"], "OUTPATIENT",
        content_json={"chief_complaint": "胸痛", "assessment": "心绞痛", "plan": "检查"},
        actor=doc, idempotency_key="ai-note-draft",
    )
    emr.sign_note(
        draft["note_id"], expected_version=draft["version"],
        password=STRONG, actor=doc, idempotency_key="ai-note-sign",
    )
    ai_twin.register_slot(admin, _slot_cmd("DOC_SIGN_CONTEXT", "AI_SHADOW"))

    def adapter(slot, payload):
        return {
            "output": {"suggestion": "ok"}, "evidence": [{"ref": "ev-1"}],
            "confidence": "0.95", "cost": "0",
        }

    result = invoke_ai_with_context(
        doc, slot_key="DOC_SIGN_CONTEXT",
        payload={
            "task": "sign", "document_id": draft["note_id"],
            "document_version": 1, "encounter_id": encounter["encounter_id"],
        },
        purpose="DOCUMENT_SIGN", adapter=adapter, idempotency_key="ai-ctx-1",
    )
    assert result["status"] == "SUCCEEDED" and result["mode_used"] == "AI_SHADOW"
    log = AIInvocationLog.objects.get(pk=result["invocation_id"])
    snapshot = GuardrailContextSnapshot.from_obj(log.guardrail_context)
    assert snapshot is not None and snapshot.valid is True
    assert snapshot.facts["document_signed"] is True
    assert snapshot.facts["document_version"] == 1
    assert "insurance_status" in snapshot.facts
    assert len(snapshot.digest) == 64


@pytest.mark.django_db(transaction=True)
def test_seed_hospital_demo_idempotent_and_production_forbidden():
    call_command("seed_hospital", verbosity=0)
    counts_first = {
        "departments": Department.objects.count(),
        "staff": StaffUser.objects.count(),
        "patients": Patient.objects.count(),
        "encounters": Encounter.objects.count(),
        "beds": Bed.objects.count(),
        "board": PublicBoardProjection.objects.count(),
        "events": RealtimeEvent.objects.count(),
        "dispenses": PharmacyDispense.objects.count(),
        "charges": ChargeItem.objects.count(),
        "outbox": OutboxEvent.objects.count(),
        "event_log": EventLog.objects.count(),
    }
    call_command("seed_hospital", verbosity=0)
    counts_second = {
        "departments": Department.objects.count(),
        "staff": StaffUser.objects.count(),
        "patients": Patient.objects.count(),
        "encounters": Encounter.objects.count(),
        "beds": Bed.objects.count(),
        "board": PublicBoardProjection.objects.count(),
        "events": RealtimeEvent.objects.count(),
        "dispenses": PharmacyDispense.objects.count(),
        "charges": ChargeItem.objects.count(),
        "outbox": OutboxEvent.objects.count(),
        "event_log": EventLog.objects.count(),
    }
    assert counts_first == counts_second
    assert counts_first["departments"] == 10 and counts_first["beds"] == 12
    assert counts_first["patients"] >= 4 and counts_first["dispenses"] >= 2
    assert counts_first["board"] >= 2 and counts_first["charges"] >= 2
    assert StaffUser.objects.filter(username__in=kernel.DEMO_USERNAMES).count() == 10
    assert AIPluginSlot.objects.filter(enabled=True, mode="RULE_ONLY").exists()
    assert AIPluginSlot.objects.filter(enabled=True, mode="AI_SHADOW").exists()
    assert AIPluginSlot.objects.filter(enabled=True, mode="AI_HITL").exists()
    assert FeeCatalogItem.objects.filter(code="ATOR-20", charge_kind="DRUG").exists()
    for code, name in (("LAB-CBC", "血常规"), ("LAB-TROP", "肌钙蛋白I"), ("IMG-CT", "胸部CT平扫")):
        catalog = DrugCatalog.objects.get(drug_code=code)
        assert catalog.drug_name == name
        assert catalog.pack_dose == Decimal("1")
        assert catalog.unit == "次"
        assert catalog.status == "ACTIVE"
    assert PublicBoardProjection.objects.filter(board_type="PHARMACY").exists()
    assert PublicBoardProjection.objects.filter(board_type="QUEUE").exists()
    call_command("seed_hospital", "--force", verbosity=0)
    assert Department.objects.count() == counts_first["departments"]
    assert Patient.objects.count() == counts_first["patients"]

    with override_settings(DAWN_DEMO_MODE=False):
        with pytest.raises(CommandError) as exc:
            call_command("seed_hospital", verbosity=0)
        assert "生产模式禁止执行 seed_hospital" in str(exc.value)


@pytest.mark.django_db(transaction=True)
def test_workstation_summary_role_and_department_isolation():
    card = _dept("CARD", "心内科")
    resp = _dept("RESP", "呼吸内科")
    medrec = _dept("MEDREC", "病案科研科")
    admin = _user("sum_admin", "sys_admin", card)
    doc_card = _user("sum_doc_card", "outpatient_doc", card)
    doc_resp = _user("sum_doc_resp", "outpatient_doc", resp)
    nurse_resp = _user("sum_nurse_resp", "nurse", resp)
    researcher = _user("sum_researcher", "researcher", medrec)

    for index in range(2):
        patient = _register(admin, f"SUMC{index}", f"心内患者{index}")
        encounter = pr.create_encounter(
            patient["patient_id"], "CARD", mode="OUTPATIENT",
            attending_id=doc_card.pk, actor=admin, idempotency_key=f"sum-card-enc-{index}",
        )
        pr.enqueue_ticket(
            encounter["encounter_id"], department_code="CARD", room_id="R1",
            ticket_no=index + 1, actor=doc_card, idempotency_key=f"sum-card-q-{index}",
        )
    patient_r = _register(admin, "SUMR0", "呼吸患者")
    encounter_r = pr.create_encounter(
        patient_r["patient_id"], "RESP", mode="INPATIENT",
        attending_id=doc_resp.pk, actor=admin, idempotency_key="sum-resp-enc",
    )
    pr.enqueue_ticket(
        encounter_r["encounter_id"], department_code="RESP", room_id="R2",
        ticket_no=3, actor=doc_resp, idempotency_key="sum-resp-q",
    )

    client = APIClient()
    client.force_authenticate(user=doc_card)
    card_summary = client.get("/api/v3/gateway/workstation-summary")
    assert card_summary.status_code == 200
    card_data = card_summary.json()
    assert card_data["role"] == "outpatient_doc"
    assert card_data["department_code"] == "CARD"
    assert card_data["queue"]["waiting"] == 2
    assert "beds" not in card_data["sections"]

    client.force_authenticate(user=doc_resp)
    resp_data = client.get("/api/v3/gateway/workstation-summary").json()
    assert resp_data["department_code"] == "RESP"
    assert resp_data["queue"]["waiting"] == 1

    client.force_authenticate(user=nurse_resp)
    nurse_data = client.get("/api/v3/gateway/workstation-summary").json()
    assert "diagnostics" in nurse_data["sections"] and "billing" not in nurse_data["sections"]

    client.force_authenticate(user=researcher)
    research_data = client.get("/api/v3/gateway/workstation-summary").json()
    assert set(research_data["sections"].keys()) == {"research"}
    assert "billing" not in research_data and "queue" not in research_data
    assert "患者" not in json.dumps(research_data, ensure_ascii=False)

    client.force_authenticate(user=None)
    assert client.get("/api/v3/gateway/workstation-summary").status_code == 401

