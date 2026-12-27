"""FHIR 认证、对象鉴权、搜索分页、包含与 $everything 测试。"""

from __future__ import annotations

import pytest
from django.db import DataError, DatabaseError, IntegrityError, transaction
from django.utils import timezone

from apps.diagnostics.models import AccessPolicy
from apps.diagnostics.tests.helpers import register_patient
from apps.interop_research import facade
from apps.interop_research.models import FHIROperationLog
from apps.interop_research.services import fhir_runtime, fhir_service
from dawn_his.exceptions import DomainError

from .helpers import (
    fhir_scope, make_fhir_client, make_user, setup_interop,
)


@pytest.mark.django_db(transaction=True)
def test_fhir_auth_client_binding_scopes_and_permissions(settings):
    ctx = setup_interop("fauth")
    pid = ctx["patient_id"]
    admin = ctx["admin"]
    base = fhir_scope(admin)

    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid)
    assert exc.value.code == "FHIR_NOT_AUTHENTICATED" and exc.value.status_code == 401
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, request={"Authorization": "Bearer bogus"})
    assert exc.value.code == "FHIR_NOT_AUTHENTICATED" and exc.value.status_code == 401
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, request={"Authorization": "Basic abc"})
    assert exc.value.status_code == 401

    # 有认证但角色无 fhir.* 权限
    front = make_user("fauth_front", "front_desk", ctx["ed"])
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, scope=fhir_scope(front))
    assert exc.value.code == "FHIR_SCOPE_INVALID" and exc.value.status_code == 403

    # scope 语法与上限校验
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, actor=admin, smart_scopes=["user/Patient.read", "bad;scope"])
    assert exc.value.code == "FHIR_SCOPE_INVALID" and exc.value.status_code == 403
    limited = make_fhir_client(
        scopes=["user/Patient.read"], mode="OAUTH2_SMART", fingerprint="fp-opt",
    )
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Encounter", ctx["encounter_id"], actor=admin, client_id=limited.client_id)
    assert exc.value.code == "FHIR_SCOPE_INVALID" and exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, actor=admin, client_id=limited.client_id,
                         smart_scopes=["user/*.read"])
    assert exc.value.code == "FHIR_SCOPE_INVALID" and exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, actor=admin, client_id=limited.client_id, tenant_id="tenant-x")
    assert exc.value.code == "FHIR_SCOPE_INVALID" and exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, actor=admin, purpose="MARKETING")
    assert exc.value.code == "FHIR_SCOPE_INVALID" and exc.value.status_code == 403

    # 未注册/禁用客户端
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, actor=admin, client_id="no-such-client", tenant_id="default")
    assert exc.value.code == "FHIR_NOT_AUTHENTICATED" and exc.value.status_code == 401
    disabled = make_fhir_client(scopes=["user/*.read"], mode="OAUTH2_SMART", fingerprint="fp-dis")
    disabled.enabled = False
    disabled.save(update_fields=["enabled"])
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, actor=admin, client_id=disabled.client_id)
    assert exc.value.code == "FHIR_NOT_AUTHENTICATED" and exc.value.status_code == 401

    # mTLS 证书绑定与 service actor 回落
    mtls = make_fhir_client(
        mode="MTLS", fingerprint="fp-mtls-01", scopes=["user/*.read"], purpose_default="CLINICAL",
    )
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, client_id=mtls.client_id)
    assert exc.value.code == "FHIR_NOT_AUTHENTICATED" and exc.value.status_code == 401
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, client_id=mtls.client_id, cert_fingerprint="wrong-fp")
    assert exc.value.code == "FHIR_NOT_AUTHENTICATED" and exc.value.status_code == 401
    result = facade.fhir_read("Patient", pid, client_id=mtls.client_id,
                              cert_fingerprint="fp-mtls-01")
    assert result["resourceType"] == "Patient" and result["id"] == pid
    assert result["meta"]["security"][0]["code"] == "RESTRICTED"
    assert result["name"] == [{"text": "[MASKED]"}]
    assert "identifier" not in result and "birthDate" not in result

    # 未映射资源与不存在对象统一 404
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("UnknownResource", pid, scope=base)
    assert exc.value.code == "FHIR_UNSUPPORTED_RESOURCE" and exc.value.status_code == 404
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", "00000000-0000-0000-0000-000000000000", scope=base)
    assert exc.value.code == "FHIR_OBJECT_NOT_FOUND" and exc.value.status_code == 404
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", "not-a-uuid", scope=base)
    assert exc.value.code == "FHIR_OBJECT_NOT_FOUND"

    # 限流
    old = getattr(settings, "FHIR_RATE_LIMIT_PER_MINUTE", 120)
    settings.FHIR_RATE_LIMIT_PER_MINUTE = 1
    fhir_runtime._RATE_BUCKETS.clear()
    try:
        facade.fhir_read("Patient", pid, scope=base)
        with pytest.raises(DomainError) as exc:
            facade.fhir_read("Patient", pid, scope=base)
        assert exc.value.code == "FHIR_RATE_LIMITED" and exc.value.status_code == 429
    finally:
        settings.FHIR_RATE_LIMIT_PER_MINUTE = old
        fhir_runtime._RATE_BUCKETS.clear()


@pytest.mark.django_db(transaction=True)
def test_fhir_per_object_masking_idor_and_audit_immutability():
    ctx = setup_interop("fread")
    pid = ctx["patient_id"]
    doc = ctx["doc"]
    admin = ctx["admin"]

    # 主管医生可见未脱敏对象
    resource = facade.fhir_read("Patient", pid, scope=fhir_scope(doc))
    assert resource["name"] and resource["name"][0]["text"] != "[MASKED]"
    assert resource["identifier"] and resource["identifier"][0]["value"] == ctx["mrn"]
    assert "security" not in resource.get("meta", {})

    # 非本科室医生越权读取统一 404（IDOR 不泄露存在性）
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, scope=fhir_scope(ctx["other_doc"]))
    assert exc.value.code == "FHIR_OBJECT_NOT_FOUND" and exc.value.status_code == 404

    # 科研角色无 FHIR 权限点（权限隔离），RESEARCH 用途由策略脱敏
    researcher = ctx["researcher"]
    with pytest.raises(DomainError) as exc:
        facade.fhir_read("Patient", pid, scope=fhir_scope(researcher, purpose="RESEARCH"))
    assert exc.value.code == "FHIR_SCOPE_INVALID" and exc.value.status_code == 403
    masked = facade.fhir_read("Patient", pid, scope=fhir_scope(admin, purpose="RESEARCH"))
    assert masked["meta"]["security"][0]["code"] == "RESTRICTED"
    assert masked["name"] == [{"text": "[MASKED]"}]
    assert ctx["mrn"] not in str(masked)

    # 管理角色强制脱敏
    admin_view = facade.fhir_read("Patient", pid, scope=fhir_scope(admin))
    assert admin_view["meta"]["security"][0]["code"] == "RESTRICTED"
    assert "identifier" not in admin_view

    # 策略依赖失败 -> 503 fail-closed
    original_eval = fhir_runtime.diagnostics.evaluate_clinical_object_access

    def boom(*args, **kwargs):
        raise RuntimeError("policy down")

    fhir_runtime.diagnostics.evaluate_clinical_object_access = boom
    try:
        with pytest.raises(DomainError) as exc:
            facade.fhir_read("Patient", pid, scope=fhir_scope(doc))
        assert exc.value.code == "FHIR_DEPENDENCY_UNAVAILABLE" and exc.value.status_code == 503
        original_snap = fhir_runtime.diagnostics.policy_snapshot
        fhir_runtime.diagnostics.policy_snapshot = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("snapshot down"))
        try:
            with pytest.raises(DomainError) as exc:
                facade.fhir_read("Patient", pid, scope=fhir_scope(doc))
            assert exc.value.code == "FHIR_DEPENDENCY_UNAVAILABLE" and exc.value.status_code == 503
        finally:
            fhir_runtime.diagnostics.policy_snapshot = original_snap
    finally:
        fhir_runtime.diagnostics.evaluate_clinical_object_access = original_eval

    # 操作日志仅含摘要不可篡改
    log = FHIROperationLog.objects.filter(operation="READ", decision="ALLOW").first()
    assert log is not None
    assert log.query_digest and len(log.query_digest) == 64
    assert ctx["mrn"] not in str(log.__dict__)
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            FHIROperationLog.objects.filter(pk=log.pk).update(decision="DENY")
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            FHIROperationLog.objects.filter(pk=log.pk).delete()
    with pytest.raises((IntegrityError, DataError)):
        with transaction.atomic():
            FHIROperationLog.objects.create(
                request_id="x" * 128 + "1", tenant_id="default", principal_subject="s",
                resource_type="Patient", operation="READ", query_digest="short",
                decision="ALLOW", object_refs_digest="0" * 64, occurred_at=timezone.now(),
            )


@pytest.mark.django_db(transaction=True)
def test_fhir_search_params_scope_filter_pagination_token_and_policy_change(settings):
    ctx = setup_interop("fsearch")
    admin = ctx["admin"]
    doc = ctx["doc"]
    pid = ctx["patient_id"]
    scope = fhir_scope(admin)

    # 非法搜索参数
    for params in (
        {"bogus": "1"}, {"_id": "not-uuid"}, {"subject.name": "x"},
        {"_include": "Encounter:bogus"}, {"_revinclude": "Patient:Observation:bogus"},
        {"_count": "abc"}, {"_count": "-1"}, {"date": "2026-13-99x"}, {"name": "a;b"},
    ):
        with pytest.raises(DomainError) as exc:
            facade.fhir_search("Encounter" if "_include" in params else "Patient",
                               params=params, scope=scope)
        assert exc.value.code == "FHIR_SEARCH_PARAM_INVALID" and exc.value.status_code == 400
    with pytest.raises(DomainError) as exc:
        facade.fhir_search("Patient", params={"_count": 101}, scope=scope)
    assert exc.value.code == "FHIR_RATE_LIMITED" and exc.value.status_code == 429

    # 患者查询与字段过滤
    found = facade.fhir_search("Patient", params={"mrn": ctx["mrn"]}, scope=scope)
    assert found["resourceType"] == "Bundle" and found["total"] == 1
    assert found["entry"][0]["resource"]["id"] == pid
    assert found["entry"][0]["resource"]["meta"]["security"][0]["code"] == "RESTRICTED"
    assert found["meta"]["policyVersion"]

    # 跨科室搜索逐对象过滤，越权对象不出现且记录 FILTERED
    other = facade.fhir_search("Encounter", params={"patient": pid},
                               scope=fhir_scope(ctx["other_doc"]))
    assert other["total"] == 0 and other["entry"] == []
    assert other["meta"]["filteredCount"] >= 1
    assert FHIROperationLog.objects.filter(operation="SEARCH", decision="FILTERED").exists()

    # 多患者分页 + 签名游标
    register_patient(admin, "PAG-SECOND-001", "分页患者", "ED")
    page1 = facade.fhir_search("Patient", params={"_count": 1}, scope=scope)
    assert page1["total"] >= 2 and len(page1["entry"]) == 1 and page1.get("page_token")
    token = page1["page_token"]
    first_id = page1["entry"][0]["resource"]["id"]
    page2 = facade.fhir_search("Patient", params={"_count": 1, "page_token": token}, scope=scope)
    assert len(page2["entry"]) == 1
    assert page2["entry"][0]["resource"]["id"] != first_id

    # 游标篡改、跨主体、过期与策略版本变化均拒绝 400
    with pytest.raises(DomainError) as exc:
        facade.fhir_search("Patient", params={"_count": 1, "page_token": token + "x"}, scope=scope)
    assert exc.value.code == "FHIR_PAGE_TOKEN_INVALID" and exc.value.status_code == 400
    with pytest.raises(DomainError) as exc:
        facade.fhir_search("Patient", params={"_count": 1, "page_token": token},
                           scope=fhir_scope(doc))
    assert exc.value.code == "FHIR_PAGE_TOKEN_INVALID" and exc.value.status_code == 400
    with pytest.raises(DomainError) as exc:
        facade.fhir_search("Patient", params={"_count": 1, "page_token": token, "mrn": ctx["mrn"]},
                           scope=scope)
    assert exc.value.code == "FHIR_PAGE_TOKEN_INVALID" and exc.value.status_code == 400
    AccessPolicy.objects.create(
        role_code="researcher", resource_type="*", action="READ", version=99,
        scope_rule={}, field_mask={}, effective_from=timezone.now(), status="ACTIVE",
    )
    with pytest.raises(DomainError) as exc:
        facade.fhir_search("Patient", params={"_count": 1, "page_token": token}, scope=scope)
    assert exc.value.code == "FHIR_PAGE_TOKEN_INVALID" and exc.value.status_code == 400

    old_ttl = getattr(settings, "FHIR_PAGE_TOKEN_TTL_MINUTES", 15)
    settings.FHIR_PAGE_TOKEN_TTL_MINUTES = -5
    try:
        expired = facade.encode_page_token({
            "subject": str(admin.pk), "tenant": "default", "query_digest": "a" * 64,
            "policy_version": "v",
        })
    finally:
        settings.FHIR_PAGE_TOKEN_TTL_MINUTES = old_ttl
    with pytest.raises(DomainError) as exc:
        facade.decode_page_token(expired, {"subject": str(admin.pk), "tenant": "default",
                                           "query_digest": "a" * 64, "policy_version": "v"})
    assert exc.value.code == "FHIR_PAGE_TOKEN_INVALID"


@pytest.mark.django_db(transaction=True)
def test_fhir_include_authorization_filtering_and_everything(monkeypatch):
    ctx = setup_interop("finc")
    pid = ctx["patient_id"]
    doc = ctx["doc"]
    admin = ctx["admin"]

    # _include 引用对象独立策略过滤
    original_authorize = fhir_service.authorize_object

    def deny_patient(scope, rtype, action, **kwargs):
        if rtype == "Patient":
            return {"allowed": False, "decision": "DENY", "reason_code": "INCLUDE_POLICY_DENIED",
                    "masked": False, "field_mask": {}}
        return original_authorize(scope, rtype, action, **kwargs)

    monkeypatch.setattr(fhir_service, "authorize_object", deny_patient)
    monkeypatch.setattr(fhir_runtime, "authorize_object", deny_patient)
    bundle = facade.fhir_search(
        "Encounter", params={"patient": pid, "_include": "Encounter:patient"},
        scope=fhir_scope(doc),
    )
    assert bundle["total"] >= 1
    assert all(e["resource"]["resourceType"] == "Encounter" for e in bundle["entry"])
    assert bundle["meta"]["filteredCount"] >= 1
    assert FHIROperationLog.objects.filter(operation="INCLUDE", decision="FILTERED").exists()
    monkeypatch.setattr(fhir_service, "authorize_object", original_authorize)
    monkeypatch.setattr(fhir_runtime, "authorize_object", original_authorize)

    # 合法 _include 返回脱敏后的引用对象
    bundle = facade.fhir_search(
        "Encounter", params={"patient": pid, "_include": "Encounter:patient"},
        scope=fhir_scope(admin),
    )
    types = [e["resource"]["resourceType"] for e in bundle["entry"]]
    assert "Encounter" in types and "Patient" in types
    patient_entry = next(e["resource"] for e in bundle["entry"]
                         if e["resource"]["resourceType"] == "Patient")
    assert patient_entry["meta"]["security"][0]["code"] == "RESTRICTED"
    assert "identifier" not in patient_entry

    # $everything 合法参数与脱敏
    everything = facade.fhir_everything(pid, scope=fhir_scope(admin))
    types = {e["resource"]["resourceType"] for e in everything["entry"]}
    assert {"Patient", "Encounter", "MedicationRequest"} <= types
    assert everything["meta"]["policyVersion"] and everything["meta"]["generatedAt"]
    patient_entry = next(e["resource"] for e in everything["entry"]
                         if e["resource"]["resourceType"] == "Patient")
    assert patient_entry["meta"]["security"][0]["code"] == "RESTRICTED"
    with pytest.raises(DomainError) as exc:
        facade.fhir_everything(pid, scope=fhir_scope(admin), params={"bogus": "1"})
    assert exc.value.code == "FHIR_SEARCH_PARAM_INVALID" and exc.value.status_code == 400
    with pytest.raises(DomainError) as exc:
        facade.fhir_everything("00000000-0000-0000-0000-000000000000", scope=fhir_scope(admin))
    assert exc.value.code == "FHIR_OBJECT_NOT_FOUND" and exc.value.status_code == 404
    with pytest.raises(DomainError) as exc:
        facade.fhir_everything(pid, scope=fhir_scope(ctx["other_doc"]))
    assert exc.value.code == "FHIR_OBJECT_NOT_FOUND" and exc.value.status_code == 404

    # $everything 部分对象被策略拒绝时保留其余并记录过滤
    def deny_med(scope, rtype, action, **kwargs):
        if rtype == "MedicationRequest":
            return {"allowed": False, "decision": "DENY", "reason_code": "ACCESS_DENIED",
                    "masked": False, "field_mask": {}}
        return original_authorize(scope, rtype, action, **kwargs)

    monkeypatch.setattr(fhir_service, "authorize_object", deny_med)
    partial = facade.fhir_everything(pid, scope=fhir_scope(admin))
    assert partial["meta"]["filteredCount"] >= 1
    assert all(e["resource"]["resourceType"] != "MedicationRequest" for e in partial["entry"])
    assert FHIROperationLog.objects.filter(operation="EVERYTHING", decision="FILTERED").exists()
    monkeypatch.setattr(fhir_service, "authorize_object", original_authorize)

    # $everything 策略失败 fail-closed 503
    def boom(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(fhir_runtime.diagnostics, "evaluate_clinical_object_access", boom)
    with pytest.raises(DomainError) as exc:
        facade.fhir_everything(pid, scope=fhir_scope(admin))
    assert exc.value.code == "FHIR_DEPENDENCY_UNAVAILABLE" and exc.value.status_code == 503
