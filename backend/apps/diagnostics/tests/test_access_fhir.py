"""统一临床对象访问策略、REST/FHIR 等价性、IDOR、脱敏与 FHIR 写白名单测试。"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from apps.diagnostics import facade
from apps.diagnostics.models import AccessPolicy, LabReport, Specimen
from apps.kernel import facade as kernel
from apps.kernel.models import AuditLog
from .helpers import key, make_received, make_released_lab, make_user, setup_diag


def _result():
    return {"items": [{"item_code": "K", "value": "4.2", "unit": "mmol/L", "flag": "NORMAL"}]}


@pytest.mark.django_db(transaction=True)
def test_unified_access_rest_fhir_equivalence_masking_idor_and_break_glass():
    ctx = setup_diag("acc")
    specimen = make_received(ctx)
    released = make_released_lab(ctx, _result(), specimen=specimen)["report"]
    report_id = released["report_id"]
    scope = {"patient_id": ctx["patient_id"], "encounter_id": ctx["encounter_id"]}

    # REST 与 FHIR 同对象读取：授权/脱敏结果一致
    rest = facade.get_detail(ctx["doc"], "lab_report", report_id, **scope)
    fhir = facade.fhir_read(ctx["doc"], "DiagnosticReport", report_id, **scope)
    assert rest["result_json"] == fhir["result_json"] == _result()
    assert rest["masked"] is False and fhir["masked"] is False
    assert fhir["resourceType"] == "DiagnosticReport"
    listing = facade.list_objects(
        ctx["doc"], resource_type="lab_report", **scope,
    )
    bundle = facade.fhir_read(
        ctx["doc"], "DiagnosticReport", **scope,
    )
    assert listing["count"] >= 1 and bundle["resourceType"] == "Bundle"
    assert bundle["total"] >= 1
    assert listing["items"][0]["result_json"] == bundle["entry"][0]["resource"]["result_json"]
    assert listing["masked"] == bundle["masked"] is False

    # 缺范围 400
    missing = facade.evaluate_clinical_object_access(ctx["doc"], "lab_report", "READ")
    assert missing.allowed is False and missing.reason_code == "ACCESS_SCOPE_MISSING"
    assert missing.status_code == 400

    # 跨患者/跨就诊 IDOR 拒绝且审计
    for actor in (ctx["other_doc"], ctx["other_ed_doc"]):
        with pytest.raises(facade.DomainError) as exc:
            facade.get_detail(actor, "lab_report", report_id, **scope)
        assert exc.value.status_code in (403, 404)
        with pytest.raises(facade.DomainError) as exc2:
            facade.fhir_read(actor, "DiagnosticReport", report_id)
        assert exc2.value.status_code in (403, 404)
    with pytest.raises(facade.DomainError) as exc:
        facade.get_detail(
            ctx["doc"], "lab_report", report_id,
            patient_id=ctx["patient_id"], encounter_id=str(uuid4()),
        )
    assert exc.value.status_code in (403, 404)
    denied = AuditLog.objects.filter(
        action__startswith="ACCESS_DENY_READ", result="DENIED",
    )
    assert denied.exists()
    detail = denied.first().detail_json
    assert detail["resource_type"] == "lab_report"
    assert detail["decision"] in ("DENY", "NOT_FOUND")

    # 非诊疗关系角色字段脱敏
    admin_view = facade.get_detail(ctx["admin"], "lab_report", report_id, **scope)
    assert admin_view["masked"] is True
    assert admin_view["result_json"] == "[MASKED]"
    assert "4.2" not in str(admin_view)
    admin_list = facade.list_objects(ctx["admin"], resource_type="lab_report", **scope)
    assert admin_list["masked"] is True
    assert admin_list["items"][0]["result_json"] == "[MASKED]"
    research_view = facade.get_detail(
        ctx["researcher"], "lab_report", report_id, purpose="RESEARCH", **scope,
    )
    assert research_view["masked"] is True
    with pytest.raises(facade.DomainError):
        facade.get_detail(ctx["researcher"], "lab_report", report_id, purpose="CLINICAL", **scope)

    # 破窗只读授权可临时读取并留破窗审计
    kernel.open_break_glass(
        actor=ctx["other_ed_doc"], patient_ref=ctx["patient_id"],
        reason="紧急抢救需要调阅检验结果", ttl_minutes=15, idempotency_key=key("bg"),
    )
    emergency = facade.get_detail(ctx["other_ed_doc"], "lab_report", report_id, **scope)
    assert emergency["masked"] is False and emergency["result_json"] == _result()
    bg_audit = AuditLog.objects.filter(
        action__startswith="ACCESS_", break_glass=True, result="SUCCESS",
    )
    assert bg_audit.exists() and bg_audit.first().break_glass_reason

    # 趋势时间窗上限、指标越权与跨患者趋势拒绝
    now = timezone.now()
    trend = facade.get_trend(
        ctx["doc"], metric_code="K", start=now - timedelta(days=5), end=now + timedelta(minutes=5),
        **scope,
    )
    assert trend["points"]
    assert trend["points"][0]["value"] == "4.2"
    with pytest.raises(facade.DomainError) as exc:
        facade.get_trend(
            ctx["doc"], metric_code="K", start=now - timedelta(days=200),
            end=now + timedelta(minutes=1), **scope,
        )
    assert exc.value.code == "ACCESS_TREND_RANGE_TOO_WIDE" and exc.value.status_code == 422
    with pytest.raises(facade.DomainError) as exc:
        facade.get_trend(ctx["doc"], metric_code="patient_name", **scope)
    assert exc.value.code == "ACCESS_DENIED" and exc.value.status_code == 403
    with pytest.raises(facade.DomainError) as exc:
        facade.get_trend(ctx["other_doc"], metric_code="K", **scope)
    assert exc.value.status_code == 403

    # 派发与标本列表均经同一守卫
    assert facade.list_specimens(ctx["doc"], **scope)["count"] >= 1
    assert facade.list_dispatch(ctx["doc"], **scope)["count"] >= 1
    with pytest.raises(facade.DomainError):
        facade.list_specimens(ctx["other_doc"], **scope)
    with pytest.raises(facade.DomainError):
        facade.list_dispatch(ctx["other_doc"], **scope)

    # AccessPolicy 动态生效与版本优先级（允许→拒绝）
    pharmacist = make_user(f"ph_{uuid4().hex[:6]}", "pharmacist", ctx["ed"])
    AccessPolicy.objects.create(
        role_code="pharmacist", resource_type="lab_report", action="READ",
        scope_rule={"allow": True}, field_mask={"result_json": "MASK"},
        effective_from=now - timedelta(hours=1), status="ACTIVE", version=1,
    )
    allowed = facade.get_detail(pharmacist, "lab_report", report_id, **scope)
    assert allowed["masked"] is True and allowed["result_json"] == "[MASKED]"
    AccessPolicy.objects.create(
        role_code="pharmacist", resource_type="lab_report", action="READ",
        scope_rule={"allow": False}, field_mask={},
        effective_from=now, status="ACTIVE", version=2,
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.get_detail(pharmacist, "lab_report", report_id, **scope)
    assert exc.value.status_code == 403


@pytest.mark.django_db(transaction=True)
def test_fhir_write_whitelist_cross_patient_denied_and_amend_versioning():
    ctx = setup_diag("fhwrite")
    specimen = make_received(ctx)
    released = make_released_lab(ctx, _result(), specimen=specimen)["report"]
    report_id = released["report_id"]
    scope = {"patient_id": ctx["patient_id"], "encounter_id": ctx["encounter_id"]}

    with pytest.raises(facade.DomainError) as exc:
        facade.fhir_write(ctx["doc"], "Patient", "update", {"name": "hack"}, **scope)
    assert exc.value.code == "ACCESS_FHIR_UNSUPPORTED" and exc.value.status_code == 422
    with pytest.raises(facade.DomainError) as exc:
        facade.fhir_write(ctx["doc"], "DiagnosticReport", "delete",
                          {"report_id": report_id}, **scope)
    assert exc.value.code == "ACCESS_WRITE_FORBIDDEN" and exc.value.status_code == 403

    # 跨患者/无诊疗关系 FHIR 写拒绝，且原报告不变
    with pytest.raises(facade.DomainError) as exc:
        facade.fhir_write(
            ctx["other_doc"], "DiagnosticReport", "amend",
            {"report_id": report_id, "result_json": {"items": []}},
            patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
            idempotency_key=key("cross-amend"),
        )
    assert exc.value.status_code == 403
    assert LabReport.objects.get(pk=report_id).result_json == _result()

    amended = facade.fhir_write(
        ctx["doc"], "DiagnosticReport", "revise",
        {"report_id": report_id, "result_json": {"items": [{"item_code": "K", "value": "4.5"}]},
         "change_reason": "复测"},
        **scope, idempotency_key=key("fhir-amend"),
    )
    assert amended["resourceType"] == "DiagnosticReport"
    assert amended["version"] == 2 and amended["status"] == "DRAFT"
    old = LabReport.objects.get(pk=report_id)
    assert old.current is True and old.status == "RELEASED"
    facade.verify_lab_report(amended["report_id"], expected_version=2, actor=ctx["tech"],
                             idempotency_key=key("fv"))
    facade.release_lab_report(amended["report_id"], expected_version=2, actor=ctx["tech"],
                              idempotency_key=key("fr"))
    old.refresh_from_db()
    assert old.current is False

    # Specimen 状态命令白名单 + 跨患者拒绝
    applied = facade.apply_specimen(
        ctx["order_id"], patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
        actor=ctx["nurse"], idempotency_key=key("fh-apply"),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.fhir_write(
            ctx["other_doc"], "Specimen", "collect",
            {"specimen_id": applied["specimen_id"], "barcode": "FHIR-X"},
            patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
            idempotency_key=key("cross-collect"),
        )
    assert exc.value.status_code == 403
    assert Specimen.objects.get(pk=applied["specimen_id"]).status == "APPLIED"
    collected = facade.fhir_write(
        ctx["nurse"], "Specimen", "collect",
        {"specimen_id": applied["specimen_id"], "barcode": f"FHIR-{uuid4().hex[:8]}"},
        **scope, idempotency_key=key("fhir-collect"),
    )
    assert collected["status"] == "COLLECTED" and collected["resourceType"] == "Specimen"
