"""声明式微插件 DSL 安全、生命周期、双点熔断与 Gateway CPOE 草稿链路回归测试。"""

from __future__ import annotations

import copy
from decimal import Decimal
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.ai_twin import facade as ai_twin
from apps.ai_twin.models import MicroPluginAuditRun, MicroPluginDefinition
from apps.diagnostics.models import LabReport, Specimen
from apps.emr.models import ClinicalNote
from apps.kernel.models import Department, StaffUser
from apps.orders_med.models import ClinicalOrder, DrugCatalog, OrderSafetySnapshot
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

STRONG = "Prod#Admin2026x"


def _dept(code: str, name: str) -> Department:
    dept, _ = Department.objects.get_or_create(
        code=code, defaults={"name": name, "is_active": True},
    )
    return dept


def _user(username: str, role: str, dept: Department) -> StaffUser:
    extra = {}
    if role in {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}:
        extra["license_no"] = "LIC-V31-2A2-0001"
    return StaffUser.objects.create_user(
        username=username, password=STRONG,
        staff_no=f"EMP-{username}-{uuid4().hex[:6]}",
        role=role, department=dept, display_name=username,
        is_demo_account=True, **extra,
    )


def _client(user: StaffUser) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _lab_report(patient_id: str, encounter_id: str) -> LabReport:
    patient_uuid = pr.get_patient_min(patient_id)["patient_id"]
    encounter_uuid = pr.get_encounter(encounter_id)["encounter_id"]
    now = timezone.now()
    specimen = Specimen.objects.create(
        barcode=f"MP-SPEC-{uuid4().hex[:12]}", order_id=uuid4(),
        patient_id=patient_uuid, encounter_id=encounter_uuid,
        status="RECEIVED", item_codes=["K", "BNP", "CR"], version=1,
    )
    return LabReport.objects.create(
        specimen=specimen, order_id=uuid4(),
        patient_id=patient_uuid, encounter_id=encounter_uuid,
        version=1, status="RELEASED",
        result_json={
            "items": [
                {"item_code": "K", "value": 5.8, "unit": "mmol/L",
                 "flag": "HIGH", "reference_range": "3.5-5.0"},
                {"item_code": "BNP", "value": 420, "unit": "pg/mL",
                 "flag": "HIGH", "reference_range": "0-100"},
                {"item_code": "CR", "value": 126, "unit": "umol/L",
                 "flag": "HIGH", "reference_range": "57-111"},
            ],
        },
        snapshot_hash="a" * 64, current=True, late_after_stop=False,
        published_at=now, updated_at=now,
    )


def _setup(prefix: str) -> dict:
    card = _dept("CARD", "心内科")
    resp = _dept("RESP", "呼吸内科")
    ops = _dept("OPS", "院办运营科")
    admin = _user(f"{prefix}_admin", "sys_admin", ops)
    card_doc = _user(f"{prefix}_card_doc", "outpatient_doc", card)
    resp_doc = _user(f"{prefix}_resp_doc", "outpatient_doc", resp)
    identifier = f"MP{uuid4().hex[:12].upper()}"
    patient = pr.match_or_register_patient(
        [{"id_type": "PASSPORT", "issuer": "CN", "value": identifier}],
        f"{prefix}患者", "1980-01-01", "M", channel="STAFF",
        actor=admin, department_code="CARD",
        idempotency_key=f"{prefix}-reg-{identifier}",
    )
    encounter = pr.create_encounter(
        patient["patient_id"], "CARD", mode="OUTPATIENT",
        attending_id=card_doc.pk, actor=admin,
        idempotency_key=f"{prefix}-enc-{identifier}",
    )
    _lab_report(patient["patient_id"], encounter["encounter_id"])
    DrugCatalog.objects.create(
        drug_code="ATOR-20", drug_name="阿托伐他汀钙片", dose_min=Decimal("0"),
        dose_max=Decimal("80"), daily_max_dose=Decimal("80"), unit="mg",
        pack_dose=Decimal("20"), route="PO", status="ACTIVE", version=1,
    )
    plugin = ai_twin.ensure_demo_cardiology_plugin(
        owner_id=str(admin.pk), owner_name="系统种子", department_code="CARD",
    )
    return {
        "admin": admin, "card_doc": card_doc, "resp_doc": resp_doc,
        "patient_id": patient["patient_id"],
        "encounter_id": encounter["encounter_id"], "plugin": plugin,
    }


def _dsl_with_expr(expr: str) -> dict:
    dsl = copy.deepcopy(ai_twin.DEMO_CARDIOLOGY_PLUGIN_DSL)
    dsl["metrics"] = [{"key": "probe", "title": "probe", "expr": expr}]
    dsl["alerts"] = []
    dsl["widgets"] = []
    dsl["draft_templates"] = []
    return dsl


def _assert_rejected(fn, code: str):
    with pytest.raises(DomainError) as exc:
        fn()
    assert exc.value.code == code
    assert exc.value.status_code == 400


@pytest.mark.django_db(transaction=True)
def test_dsl_injection_unknown_fields_and_sandbox_limits_rejected_400():
    ctx = _setup("mpdsl")
    base = copy.deepcopy(ai_twin.DEMO_CARDIOLOGY_PLUGIN_DSL)
    for expr in ("eval('1+1')", "context['__class__']"):
        bad = _dsl_with_expr(expr)
        _assert_rejected(lambda d=bad: ai_twin.validate_plugin_dsl(d), "PLUGIN_DSL_INVALID")
    scripted = copy.deepcopy(base)
    scripted["title"] = "<script>alert(1)</script>"
    _assert_rejected(
        lambda d=scripted: ai_twin.validate_plugin_dsl(d), "PLUGIN_DSL_INVALID",
    )
    unknown = copy.deepcopy(base)
    unknown["unexpected_field"] = "x"
    _assert_rejected(
        lambda d=unknown: ai_twin.validate_plugin_dsl(d), "PLUGIN_DSL_INVALID",
    )
    client = _client(ctx["card_doc"])
    api_bad = client.post(
        "/api/v3/ai/plugins",
        {"plugin_key": "bad_dsl", "name": "bad", "dsl_json": scripted}, format="json",
    )
    assert api_bad.status_code == 400 and api_bad.json()["code"] == "PLUGIN_DSL_INVALID"

    deep_expr = "abs(" * 9 + "1" + ")" * 9
    _assert_rejected(
        lambda: ai_twin.preview_plugin_synthetic(
            ctx["admin"], dsl_json=_dsl_with_expr(deep_expr),
        ),
        "PLUGIN_DSL_AST_DEPTH_EXCEEDED",
    )
    steps_expr = "max(" + ",".join(["0"] * 250) + ")"
    _assert_rejected(
        lambda: ai_twin.preview_plugin_synthetic(
            ctx["admin"], dsl_json=_dsl_with_expr(steps_expr),
        ),
        "PLUGIN_DSL_STEP_LIMIT_EXCEEDED",
    )
    collection_expr = "max([" + ",".join(["1"] * 101) + "])"
    _assert_rejected(
        lambda: ai_twin.preview_plugin_synthetic(
            ctx["admin"], dsl_json=_dsl_with_expr(collection_expr),
        ),
        "PLUGIN_DSL_COLLECTION_LIMIT_EXCEEDED",
    )


@pytest.mark.django_db(transaction=True)
def test_generate_endpoint_builds_candidate_dsl_with_synthetic_preview():
    ctx = _setup("mpgen")
    client = _client(ctx["card_doc"])
    response = client.post(
        "/api/v3/ai/plugins/generate",
        {
            "prompt": "当血钾超过 5.5 mmol/L 时提示高钾风险",
            "department_code": "CARD", "name": "血钾风险提示",
            "plugin_key": "nl_k_risk_v1",
        },
        format="json",
    )
    assert response.status_code == 200
    body = response.json()
    assert body["used_synthetic_only"] is True
    assert body["plugin_key"] == "nl_k_risk_v1"
    assert body["dsl_json"]["schema_version"] == "micro_plugin_dsl_v1"
    assert "血钾" in body["dsl_json"]["title"]
    assert body["synthetic_preview"]["metrics"]
    assert any(a["key"] == "hyperkalemia" for a in body["synthetic_preview"]["alerts"])


@pytest.mark.django_db(transaction=True)
def test_cross_department_doctor_run_approved_plugin_returns_403():
    ctx = _setup("mpcross")
    client = _client(ctx["resp_doc"])
    response = client.post(
        f"/api/v3/gateway/plugins/{ctx['plugin']['plugin_id']}/run",
        {"encounter_id": ctx["encounter_id"]}, format="json",
    )
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN_403"


@pytest.mark.django_db(transaction=True)
def test_patch_approved_plugin_downgrades_to_private_and_bumps_version():
    ctx = _setup("mppatch")
    plugin_id = ctx["plugin"]["plugin_id"]
    assert ctx["plugin"]["scope_level"] == "HOSPITAL_APPROVED"
    client = _client(ctx["admin"])
    response = client.patch(
        f"/api/v3/ai/plugins/{plugin_id}",
        {"description": "经修改后需重新审批", "dsl_json": ctx["plugin"]["dsl_json"]},
        format="json",
    )
    assert response.status_code == 200
    body = response.json()
    assert body["scope_level"] == "PRIVATE"
    assert body["version"] == int(ctx["plugin"]["version"]) + 1
    assert body["approved_at"] is None and body["approved_by"] == ""


@pytest.mark.django_db(transaction=True)
def test_trip_blocks_both_gateway_run_and_apply_draft_with_409():
    ctx = _setup("mptrip")
    plugin_id = ctx["plugin"]["plugin_id"]
    doc = _client(ctx["card_doc"])
    first_run = doc.post(
        f"/api/v3/gateway/plugins/{plugin_id}/run",
        {"encounter_id": ctx["encounter_id"]}, format="json",
    )
    assert first_run.status_code == 200
    admin = _client(ctx["admin"])
    tripped = admin.post(
        f"/api/v3/ai/plugins/{plugin_id}/trip",
        {"reason": "规则误报，立即熔断"}, format="json",
    )
    assert tripped.status_code == 200 and tripped.json()["status"] == "TRIPPED"
    run = doc.post(
        f"/api/v3/gateway/plugins/{plugin_id}/run",
        {"encounter_id": ctx["encounter_id"]}, format="json",
    )
    assert run.status_code == 409 and run.json()["code"] == "PLUGIN_TRIPPED"
    applied = doc.post(
        f"/api/v3/gateway/plugins/{plugin_id}/apply-draft",
        {
            "encounter_id": ctx["encounter_id"], "action_type": "note_draft",
            "run_id": first_run.json()["run_id"], "plugin_version": ctx["plugin"]["version"],
            "note_type": "OUTPATIENT", "expected_version": ctx["plugin"]["version"],
            "content_json": {"chief_complaint": "胸闷", "assessment": "风险", "plan": "复查"},
        },
        format="json",
    )
    assert applied.status_code == 409 and applied.json()["code"] == "PLUGIN_TRIPPED"


@pytest.mark.django_db(transaction=True)
def test_legal_doctor_runs_demo_plugin_and_applies_note_and_order_drafts():
    ctx = _setup("mplegal")
    plugin_id = ctx["plugin"]["plugin_id"]
    doc = _client(ctx["card_doc"])
    listed = doc.get("/api/v3/ai/plugins")
    assert listed.status_code == 200
    assert any(item["plugin_key"] == "cardio_lab_trend_risk_v1" for item in listed.json())
    detail = doc.get(f"/api/v3/ai/plugins/{plugin_id}")
    assert detail.status_code == 200 and detail.json()["plugin_id"] == plugin_id
    preview = doc.post(f"/api/v3/ai/plugins/{plugin_id}/preview", {}, format="json")
    assert preview.status_code == 200 and preview.json()["used_synthetic_only"] is True

    run = doc.post(
        f"/api/v3/gateway/plugins/{plugin_id}/run/",
        {"encounter_id": ctx["encounter_id"], "context_epoch": "epoch-mp-1"},
        format="json",
    )
    assert run.status_code == 200, run.content
    run_body = run.json()
    assert run_body["context_epoch_echo"] == "epoch-mp-1"
    metrics = {item["key"]: item["value"] for item in run_body["metrics"]}
    assert metrics["k_latest"] == 5.8 and metrics["bnp_latest"] == 420
    alert_keys = {item["key"] for item in run_body["alerts"]}
    assert {"hyperkalemia", "bnp_elevated", "renal_watch"} <= alert_keys
    assert {item["action_type"] for item in run_body["draft_suggestions"]} == {
        "note_draft", "order_prefill",
    }

    note = doc.post(
        f"/api/v3/gateway/plugins/{plugin_id}/apply-draft/",
        {
            "encounter_id": ctx["encounter_id"], "action_type": "note_draft",
            "run_id": run_body["run_id"], "plugin_version": run_body["plugin_version"],
            "note_type": "OUTPATIENT", "expected_version": ctx["plugin"]["version"],
            "idempotency_key": "mp-note-draft-1",
            "content_json": {
                "chief_complaint": "活动后胸闷 2 周",
                "assessment": "心衰风险伴高钾血症待排",
                "plan": "复查血钾、BNP、肌酐并心内科随访",
            },
        },
        format="json",
    )
    assert note.status_code == 201, note.content
    note_body = note.json()
    assert note_body["action_type"] == "note_draft"
    note_row = ClinicalNote.objects.get(pk=note_body["note_id"])
    assert str(note_row.encounter_id) == ctx["encounter_id"]
    assert note_row.status == "DRAFT"

    order = doc.post(
        f"/api/v3/gateway/plugins/{plugin_id}/apply-draft",
        {
            "encounter_id": ctx["encounter_id"], "action_type": "order_prefill",
            "run_id": run_body["run_id"], "plugin_version": run_body["plugin_version"],
            "expected_version": ctx["plugin"]["version"],
            "idempotency_key": "mp-order-prefill-1",
            "drug_code": "ATOR-20", "dose": "20", "dose_unit": "mg",
            "route": "PO", "freq_code": "QD", "total_doses": 1, "max_doses": 1,
        },
        format="json",
    )
    assert order.status_code == 201, order.content
    order_body = order.json()
    assert order_body["action_type"] == "order_prefill"
    order_row = ClinicalOrder.objects.get(pk=order_body["order_id"])
    assert order_row.status == "DRAFT" and order_row.drug_code == "ATOR-20"
    assert OrderSafetySnapshot.objects.filter(order=order_row).count() >= 1
    successful = MicroPluginAuditRun.objects.filter(plugin_id=plugin_id, mode="DRAFT_APPLY", status="SUCCEEDED")
    assert successful.count() >= 2


@pytest.mark.django_db(transaction=True)
def test_dsl_sandbox_rejects_sequence_mult_and_prunes_undeclared_inputs():
    ctx = _setup("mpdos")
    _assert_rejected(lambda: ai_twin.preview_plugin_synthetic(
        ctx["admin"], dsl_json=_dsl_with_expr("count('abc' * 10000)")), "PLUGIN_DSL_UNSAFE_OP")
    pruned = _dsl_with_expr("context['patient_context']"); pruned["inputs"] = []
    preview = ai_twin.preview_plugin_synthetic(ctx["admin"], dsl_json=pruned)
    assert preview["metrics"][0]["value"] is None
    _assert_rejected(lambda: ai_twin.preview_plugin_synthetic(
        ctx["admin"], dsl_json=_dsl_with_expr("context")), "PLUGIN_DSL_UNSAFE_OP")

@pytest.mark.django_db(transaction=True)
def test_trip_survives_edit_and_stale_promote_returns_409_conflict():
    ctx = _setup("mptripedit"); doc = _client(ctx["card_doc"]); admin = _client(ctx["admin"])
    dsl = ctx["plugin"]["dsl_json"]
    p = doc.post("/api/v3/ai/plugins", {"plugin_key": "trip_keep_v1", "name": "trip keep", "dsl_json": dsl}, format="json")
    assert p.status_code == 201, p.content; pid = p.json()["plugin_id"]
    assert admin.post(f"/api/v3/ai/plugins/{pid}/trip", {"reason": "熔断保留"}, format="json").status_code == 200
    patched = doc.patch(f"/api/v3/ai/plugins/{pid}", {"description": "编辑不得解熔断", "dsl_json": dsl}, format="json")
    assert patched.status_code == 200, patched.content; body = patched.json()
    assert body["status"] == "TRIPPED" and body["tripped_reason"] == "熔断保留" and body["version"] == 2
    row = MicroPluginDefinition.objects.get(plugin_id=pid)
    assert row.status == "TRIPPED" and row.tripped_reason == "熔断保留"
    active = doc.post("/api/v3/ai/plugins", {"plugin_key": "promote_stale_v1", "name": "stale", "dsl_json": dsl}, format="json").json()
    apid = active["plugin_id"]
    assert doc.patch(f"/api/v3/ai/plugins/{apid}", {"description": "v2", "dsl_json": dsl}, format="json").status_code == 200
    stale = doc.post(f"/api/v3/ai/plugins/{apid}/promote", {"target_scope": "DEPT_SHARED", "expected_version": 1}, format="json")
    assert stale.status_code == 409 and stale.json()["code"] == "PLUGIN_VERSION_CONFLICT"
    for payload in ({"target_scope": "DEPT_SHARED"}, {"target_scope": "DEPT_SHARED", "expected_version": None, "plugin_version": 1}):
        r = doc.post(f"/api/v3/ai/plugins/{apid}/promote", payload, format="json")
        assert r.status_code == 422 and r.json()["code"] == "PLUGIN_VERSION_REQUIRED"

@pytest.mark.django_db(transaction=True)
def test_apply_draft_requires_matching_run_and_declared_template():
    ctx = _setup("mprun"); pid = ctx["plugin"]["plugin_id"]; doc = _client(ctx["card_doc"])
    url = f"/api/v3/gateway/plugins/{pid}/apply-draft"
    base = {"encounter_id": ctx["encounter_id"], "action_type": "note_draft", "note_type": "OUTPATIENT",
            "content_json": {"chief_complaint": "胸痛", "assessment": "风险", "plan": "复查"}}
    missing = doc.post(url, base, format="json")
    assert missing.status_code == 422 and missing.json()["code"] == "PLUGIN_RUN_REQUIRED"
    run = doc.post(f"/api/v3/gateway/plugins/{pid}/run", {"encounter_id": ctx["encounter_id"]}, format="json")
    assert run.status_code == 200, run.content; run_body = run.json()
    payload = {**base, "run_id": run_body["run_id"], "plugin_version": run_body["plugin_version"]}
    other = _client(ctx["admin"]).post(url, payload, format="json")
    assert other.status_code == 409 and other.json()["code"] == "PLUGIN_RUN_INVALID"
    enc2 = pr.create_encounter(ctx["patient_id"], "CARD", mode="OUTPATIENT", attending_id=ctx["card_doc"].pk,
                               actor=ctx["admin"], idempotency_key=f"mp-run-{uuid4().hex[:8]}")
    other_enc = doc.post(url, {**payload, "encounter_id": enc2["encounter_id"]}, format="json")
    assert other_enc.status_code == 409 and other_enc.json()["code"] == "PLUGIN_RUN_INVALID"
    bad_action = doc.post(url, {**payload, "action_type": "discharge_draft"}, format="json")
    assert bad_action.status_code == 400 and bad_action.json()["code"] == "PLUGIN_TEMPLATE_NOT_FOUND"
    ok = doc.post(url, payload, format="json")
    assert ok.status_code == 201, ok.content
    assert ok.json()["status"] == "APPLIED" and ok.json()["action_type"] == "note_draft"

@pytest.mark.django_db(transaction=True)
def test_department_binding_blocks_cross_dept_share_and_hides_prompt_summary():
    ctx = _setup("mpdept"); doc = _client(ctx["card_doc"]); resp = _client(ctx["resp_doc"]); admin = _client(ctx["admin"])
    secret = "SECRET_PATIENT_HISTORY_张三身份证110101199001011234"
    dsl = ctx["plugin"]["dsl_json"]
    created = doc.post("/api/v3/ai/plugins", {"plugin_key": "dept_force_v1", "name": "dept force",
        "department_code": "SURG", "prompt_summary": secret, "dsl_json": dsl}, format="json")
    assert created.status_code == 201, created.content; body = created.json(); pid = body["plugin_id"]
    assert body["department_code"] == "CARD" and body["prompt_summary"] == secret
    cross = resp.post(f"/api/v3/ai/plugins/{pid}/promote", {"target_scope": "DEPT_SHARED", "expected_version": 1}, format="json")
    assert cross.status_code == 403 and cross.json()["code"] == "FORBIDDEN_403"
    patched = doc.patch(f"/api/v3/ai/plugins/{pid}", {"department_code": "RESP", "dsl_json": dsl}, format="json")
    assert patched.status_code == 200 and patched.json()["department_code"] == "CARD"
    promoted = doc.post(f"/api/v3/ai/plugins/{pid}/promote",
        {"target_scope": "DEPT_SHARED", "expected_version": patched.json()["version"]}, format="json")
    assert promoted.status_code == 200 and promoted.json()["scope_level"] == "DEPT_SHARED"
    card2 = _user(f"mpdept_card2_{uuid4().hex[:5]}", "outpatient_doc", _dept("CARD", "心内科"))
    c2 = _client(card2)
    listing = c2.get("/api/v3/ai/plugins"); assert listing.status_code == 200
    item = next(row for row in listing.json() if row["plugin_id"] == pid)
    assert "prompt_summary" not in item and item["inputs"] == dsl["inputs"]
    assert secret not in listing.content.decode("utf-8")
    detail = c2.get(f"/api/v3/ai/plugins/{pid}")
    assert detail.status_code == 200 and "prompt_summary" not in detail.json()
    assert secret not in detail.content.decode("utf-8") and secret not in admin.get("/api/v3/ai/plugins").content.decode("utf-8")
    gen = doc.post("/api/v3/ai/plugins/generate", {"prompt": f"患者张三 {secret} 血钾超过 5.5", "department_code": "CARD"}, format="json")
    assert gen.status_code == 200
    summary = gen.json()["prompt_summary"]
    assert "张三" not in summary and "110101" not in summary and "K" in summary

@pytest.mark.django_db(transaction=True)
def test_seed_reference_data_creates_demo_plugin_idempotently():
    from apps.gateway.services.seed_data import seed_reference_data

    seed_reference_data()
    seed_reference_data()
    rows = MicroPluginDefinition.objects.filter(
        plugin_key="cardio_lab_trend_risk_v1",
    )
    assert rows.count() == 1
    plugin = rows.first()
    assert plugin.name == "心内科检验趋势与风险提示"
    assert plugin.scope_level == "HOSPITAL_APPROVED"
    assert plugin.status == "ACTIVE"


@pytest.mark.django_db(transaction=True)
def test_actor_context_refreshes_department_and_missing_staff_returns_401():
    ctx = _setup("mpctx"); doc = _client(ctx["card_doc"]); dsl = ctx["plugin"]["dsl_json"]
    peer = _user(f"mpctx_peer_{uuid4().hex[:5]}", "outpatient_doc", ctx["card_doc"].department)
    created = doc.post("/api/v3/ai/plugins", {"plugin_key": f"ctx_{uuid4().hex[:8]}", "name": "ctx", "dsl_json": dsl}, format="json")
    assert created.status_code == 201, created.content; new_id = created.json()["plugin_id"]
    promoted = doc.post(f"/api/v3/ai/plugins/{new_id}/promote", {"target_scope": "DEPT_SHARED", "expected_version": created.json()["version"]}, format="json")
    assert promoted.status_code == 200 and promoted.json()["scope_level"] == "DEPT_SHARED"
    assert peer.department.code == "CARD"
    StaffUser.objects.filter(pk=peer.pk).update(department=None); assert new_id not in [row["plugin_id"] for row in ai_twin.list_visible_plugins(peer)]
    StaffUser.objects.filter(pk=peer.pk).delete()
    with pytest.raises(DomainError) as exc: ai_twin.list_visible_plugins(peer)
    assert exc.value.code == "AUTH_REQUIRED" and exc.value.status_code == 401
