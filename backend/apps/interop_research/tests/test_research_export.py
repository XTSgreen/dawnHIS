"""科研队列、DSL、预览、审批与脱敏导出测试。"""
from __future__ import annotations

import hashlib
import json
import os

import pytest
from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone

from apps.interop_research import facade
from apps.interop_research.models import (
    CohortVersion, ExportApproval, ExportArtifact, ExportRequest, ExportToken,
    ResearchCohort,
)
from dawn_his.exceptions import DomainError

from .helpers import (
    STRONG, key, make_approved_export, make_cohort, make_user, setup_interop,
)


@pytest.mark.django_db(transaction=True)
def test_dsl_validation_parse_and_forbidden_inputs():
    parsed = facade.parse_natural_language("65岁以上女性 近2年 糖尿病 门诊")
    fields = {c["field"]: c for c in parsed["conditions"]}
    assert fields["age"]["op"] == "gte" and fields["age"]["value"] == 65
    assert fields["sex"]["value"] == "F"
    assert fields["diagnosis"]["value"] == "E11"
    assert fields["time_window"]["value"] == 730
    assert fields["visit_type"]["value"] == "OUTPATIENT"

    for bad in (
        "SELECT * FROM patients", "患者姓名 张三", "drop table users",
        "<script>alert(1)</script>", "javascript:alert(1)", "最近 严重 糖尿病",
        "",
    ):
        with pytest.raises(DomainError) as exc:
            facade.parse_natural_language(bad)
        assert exc.value.status_code in (409, 422)
        if "最近" in bad or "严重" in bad:
            assert exc.value.code == "RES_NL_AMBIGUOUS"

    for field in ("name", "mrn", "id_card", "phone", "address", "patient_name"):
        with pytest.raises(DomainError) as exc:
            facade.validate_criteria({"conditions": [{"field": field, "value": "x"}]})
        assert exc.value.code == "RES_NL_SCHEMA_INVALID" and exc.value.status_code == 422
    with pytest.raises(DomainError) as exc:
        facade.validate_criteria({"conditions": [{"field": "age", "op": "eq", "value": "x"}]})
    assert exc.value.status_code == 422
    with pytest.raises(DomainError):
        facade.validate_criteria({"conditions": [{"field": "age", "op": "eq", "value": 999}]})


@pytest.mark.django_db(transaction=True)
def test_cohort_versions_immutability_partial_active_and_state_machine():
    ctx = setup_interop("coh")
    created = make_cohort(ctx)
    cid = created["cohort_id"]
    assert created["version_no"] == 1 and created["status"] == "DRAFT"

    second = facade.build_cohort(
        {"name": "测试队列", "criteria": {"conditions": [
            {"field": "sex", "op": "eq", "value": "女"}]}, "cohort_id": cid},
        actor=ctx["researcher"],
    )
    assert second["version_no"] == 2
    activated = facade.activate_cohort(cid, version_no=1, actor=ctx["researcher"])
    assert activated["status"] == "ACTIVE" and activated["active"] is True
    assert CohortVersion.objects.get(cohort_id=cid, version_no=1).active is True
    assert CohortVersion.objects.get(cohort_id=cid, version_no=2).active is False
    facade.activate_cohort(cid, version_no=2, actor=ctx["researcher"])
    assert CohortVersion.objects.get(cohort_id=cid, version_no=1).active is False
    assert CohortVersion.objects.get(cohort_id=cid, version_no=2).active is True

    # 已固化版本 criteria/version_no 不可改（数据库触发器）
    version = CohortVersion.objects.get(cohort_id=cid, version_no=2)
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            CohortVersion.objects.filter(pk=version.pk).update(
                criteria={"conditions": [{"field": "age", "op": "gt", "value": 1}]},
            )
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            CohortVersion.objects.filter(pk=version.pk).update(version_no=9)
    # 直接写 forbidden DSL 被触发器拒绝
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            CohortVersion.objects.create(
                cohort_id=cid, version_no=7,
                criteria={"conditions": [{"field": "name", "value": "SELECT"}]},
                source_text_digest="0" * 64, created_by="x",
            )
    # 部分唯一：同队列不能两个 active
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            CohortVersion.objects.create(
                cohort_id=cid, version_no=8, criteria={"conditions": []},
                source_text_digest="0" * 64, created_by="x", active=True,
            )

    listed = facade.list_cohorts(actor=ctx["researcher"])
    assert listed["count"] >= 1 and listed["items"][0]["cohort_id"] == cid
    detail = facade.get_cohort(cid, actor=ctx["researcher"])
    assert detail["version_no"] == 2 and len(detail["versions"]) == 2
    # 其他研究者不可读非本人队列
    other = make_user("coh_other_research", "researcher", ctx["opd"])
    with pytest.raises(DomainError) as exc:
        facade.get_cohort(cid, actor=other)
    assert exc.value.code == "RES_SCOPE_DENIED"
    archived = facade.archive_cohort(cid, actor=ctx["researcher"])
    assert archived["status"] == "ARCHIVED"
    with pytest.raises(DomainError) as exc:
        facade.build_cohort(
            {"name": "x", "criteria": {"conditions": [
                {"field": "age", "op": "gt", "value": 10}]}, "cohort_id": cid},
            actor=ctx["researcher"],
        )
    assert exc.value.status_code == 409
    with pytest.raises(DomainError) as exc:
        facade.activate_cohort(cid, actor=ctx["researcher"])
    assert exc.value.status_code == 409


@pytest.mark.django_db(transaction=True)
def test_preview_small_cell_suppression_and_no_subject_identifiers():
    ctx = setup_interop("prev")
    cohort = make_cohort(ctx, criteria={"conditions": [
        {"field": "sex", "op": "eq", "value": "M"}]})
    facade.activate_cohort(cohort["cohort_id"], actor=ctx["researcher"])
    preview = facade.preview_cohort(
        cohort["cohort_id"], grouping="sex", actor=ctx["researcher"], threshold=5,
    )
    assert preview["matched_count"] >= 1
    assert preview["groups"] and all(g["suppressed"] for g in preview["groups"])
    assert all(g["count"] == 0 for g in preview["groups"])
    assert preview["suppressed_cells"] >= 1
    raw = json.dumps(preview)
    assert ctx["patient_id"] not in raw and ctx["mrn"] not in raw
    # 科研角色可读；非授权角色拒绝
    with pytest.raises(DomainError) as exc:
        facade.preview_cohort(cohort["cohort_id"], actor=ctx["nurse"])
    assert exc.value.status_code == 403


@pytest.mark.django_db(transaction=True)
def test_export_dual_approval_permissions_state_and_token():
    ctx = setup_interop("exp")
    cohort = make_cohort(ctx)
    facade.activate_cohort(cohort["cohort_id"], actor=ctx["researcher"])
    cid = cohort["cohort_id"]

    # 字段白名单与权限
    with pytest.raises(DomainError) as exc:
        facade.request_export(cid, fields=["name"], actor=ctx["researcher"])
    assert exc.value.code == "RES_FIELD_NOT_ALLOWED" and exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.request_export(cid, fields=["subject_id"], actor=ctx["nurse"])
    assert exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.request_export(
            cid, fields=["subject_id"], format="EXCEL", actor=ctx["researcher"])
    assert exc.value.status_code == 422
    with pytest.raises(DomainError) as exc:
        facade.request_export(
            cid, fields=["subject_id"], deident_policy_version="DEIDENT_V9",
            actor=ctx["researcher"])
    assert exc.value.code == "RES_EXPORT_POLICY_MISMATCH"

    idem = key("exp")
    export = facade.request_export(
        cid, fields=["subject_id", "sex", "age", "diagnosis"], format="CSV",
        purpose="RESEARCH", idempotency_key=idem, actor=ctx["researcher"],
    )
    replay = facade.request_export(
        cid, fields=["subject_id", "sex", "age", "diagnosis"], format="CSV",
        purpose="RESEARCH", idempotency_key=idem, actor=ctx["researcher"],
    )
    assert replay["export_id"] == export["export_id"] and replay["replay"] is True
    with pytest.raises(DomainError) as exc:
        facade.request_export(
            cid, fields=["sex"], format="CSV", purpose="RESEARCH",
            idempotency_key=idem, actor=ctx["researcher"],
        )
    assert exc.value.status_code == 409

    eid = export["export_id"]
    # 未审批执行拒绝
    with pytest.raises(DomainError) as exc:
        facade.execute_export(eid, actor=ctx["researcher"])
    assert exc.value.status_code == 409
    # 申请人自审拒绝
    with pytest.raises(DomainError) as exc:
        facade.approve_export(
            eid, decision="APPROVE", actor=ctx["researcher"], approver_role="sys_admin",
            reauth_at=timezone.now(),
        )
    assert exc.value.code == "RES_APPROVAL_SELF" and exc.value.status_code == 409
    # 资格与二次认证
    with pytest.raises(DomainError) as exc:
        facade.approve_export(eid, decision="APPROVE", actor=ctx["nurse"], password=STRONG)
    assert exc.value.code == "RES_APPROVAL_QUALIFICATION" and exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.approve_export(
            eid, decision="APPROVE", actor=ctx["nurse"], approver_role="sys_admin", password=STRONG,
        )
    assert exc.value.code == "RES_APPROVAL_QUALIFICATION" and exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.approve_export(
            eid, decision="APPROVE", actor=ctx["auditor"], reauth_at=timezone.now(),
        )
    assert exc.value.code == "RES_APPROVAL_QUALIFICATION" and exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.approve_export(eid, decision="APPROVE", actor=ctx["auditor"], password="wrong")
    assert exc.value.code == "RES_APPROVAL_QUALIFICATION"
    with pytest.raises(DomainError) as exc:
        facade.approve_export(
            eid, decision="APPROVE", actor=ctx["auditor"], reauth_at=timezone.now() - timezone.timedelta(minutes=30),
        )
    assert exc.value.code == "RES_APPROVAL_QUALIFICATION"

    first = facade.approve_export(
        eid, decision="APPROVE", actor=ctx["auditor"], password=STRONG,
    )
    assert first["status"] == "FIRST_APPROVED" and first["token_issued"] is False
    # 同一审批人重复
    with pytest.raises(DomainError) as exc:
        facade.approve_export(eid, decision="APPROVE", actor=ctx["auditor"], password=STRONG)
    assert exc.value.code == "RES_APPROVAL_DUPLICATE"
    # 审批序号错误
    with pytest.raises(DomainError) as exc:
        facade.approve_export(
            eid, decision="APPROVE", actor=ctx["admin"], password=STRONG, approval_seq=1)
    assert exc.value.code == "RES_APPROVAL_DUPLICATE"
    second = facade.approve_export(
        eid, decision="APPROVE", actor=ctx["admin"], password=STRONG,
    )
    assert second["status"] == "APPROVED" and second["token_issued"] is True
    token = second["token"]
    token_row = ExportToken.objects.get(export_id=eid)
    assert token_row.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in token_row.token_hash
    # 审批记录不可改删
    approval = ExportApproval.objects.filter(export_id=eid).first()
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            ExportApproval.objects.filter(pk=approval.pk).update(reason="hacked")
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            ExportApproval.objects.filter(pk=approval.pk).delete()
    # 自审与角色触发器
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            ExportApproval.objects.create(
                export_id=eid, approver_id=export["applicant_id"], approval_seq=1,
                decision="APPROVE", approver_role="sys_admin", reauth_at=timezone.now(),
            )
    # 拒绝终态
    export2 = facade.request_export(
        cid, fields=["subject_id"], format="JSON", purpose="RESEARCH",
        idempotency_key=key("exp2"), actor=ctx["researcher"],
    )
    rejected = facade.approve_export(
        export2["export_id"], decision="REJECT", actor=ctx["auditor"], password=STRONG,
        reason="no",
    )
    assert rejected["status"] == "REJECTED"
    with pytest.raises(DomainError) as exc:
        facade.approve_export(
            export2["export_id"], decision="APPROVE", actor=ctx["admin"], password=STRONG)
    assert exc.value.status_code == 409


@pytest.mark.django_db(transaction=True)
def test_export_execute_deident_download_once_expiry_and_purge(monkeypatch, tmp_path):
    monkeypatch.setattr("django.conf.settings.RESEARCH_EXPORT_DIR", str(tmp_path))
    ctx = setup_interop("run")
    cohort, approved, fields = make_approved_export(ctx, fmt="CSV")
    eid = approved["export_id"]
    token = approved["token"]

    # 跨主体执行/下载拒绝
    # 执行需要 research.export.request 权限；审计员无 request 权限
    with pytest.raises(DomainError) as exc:
        facade.execute_export(eid, actor=ctx["auditor"])
    assert exc.value.status_code == 403

    artifact = facade.execute_export(eid, token=token, actor=ctx["researcher"])
    assert artifact["row_count"] >= 1
    assert artifact["sha256"] and len(artifact["sha256"]) == 64
    stored = ExportArtifact.objects.get(export_id=eid)
    assert stored.storage_ref and os.path.exists(stored.storage_ref)
    assert stored.sha256 == artifact["sha256"]

    # 非本人持令牌下载 403
    with pytest.raises(DomainError) as exc:
        facade.download_export(eid, token=token, actor=ctx["other_doc"])
    assert exc.value.status_code == 403
    downloaded = facade.download_export(eid, token=token, actor=ctx["researcher"])
    content = downloaded["content"]
    if isinstance(content, bytes):
        content = content.decode("utf-8")
    assert hashlib.sha256(downloaded["raw_content"] if "raw_content" in downloaded else
                          (content.encode("utf-8"))).hexdigest() == artifact["sha256"]
    lines = [line for line in content.strip().splitlines() if line]
    assert len(lines) == artifact["row_count"] + 1
    header, row = lines[0].split(","), lines[1].split(",")
    assert header == fields
    assert row[0].startswith("SUBJ-") and len(row[0]) == 17
    assert ctx["patient_id"] not in content and ctx["mrn"] not in content
    # 一次性令牌重放 410
    with pytest.raises(DomainError) as exc:
        facade.download_export(eid, token=token, actor=ctx["researcher"])
    assert exc.value.code == "RES_EXPORT_TOKEN_INVALID" and exc.value.status_code == 410
    # 错误令牌
    with pytest.raises(DomainError) as exc:
        facade.download_export(eid, token="bogus", actor=ctx["researcher"])
    assert exc.value.status_code == 410

    # 过期清理保留元数据与哈希，删除文件
    ref = stored.storage_ref
    future = timezone.now() + timezone.timedelta(days=3)
    purged = facade.purge_expired_exports(now=future)
    assert purged["purged_count"] >= 1
    stored.refresh_from_db()
    assert stored.purged_at is not None and stored.storage_ref is None
    assert stored.sha256 == artifact["sha256"]
    assert not os.path.exists(ref)
    assert ExportRequest.objects.get(pk=eid).status == "PURGED"

    # 产物删除保护：未过期或未清理删除触发
    ExportArtifact.objects.filter(pk=stored.pk).update(storage_ref="/tmp/x", purged_at=None)
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            ExportArtifact.objects.filter(pk=stored.pk).delete()
    # CHECK 一致性：(purged_at IS NULL) = (storage_ref IS NOT NULL)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            ExportArtifact.objects.filter(pk=stored.pk).update(
                purged_at=timezone.now(), storage_ref="/tmp/y")


@pytest.mark.django_db(transaction=True)
def test_export_json_rare_diagnosis_suppression_and_policy_version(monkeypatch, tmp_path):
    monkeypatch.setattr("django.conf.settings.RESEARCH_EXPORT_DIR", str(tmp_path))
    ctx = setup_interop("json")
    # 高龄患者 >89 岁
    ctx["patient_id"]
    from apps.patient_resource import facade as pr
    patient = pr.get_patient_full_ref(ctx["patient_id"])
    from datetime import date
    patient_row = None
    from apps.patient_resource.models import Patient
    patient_row = Patient.objects.get(pk=ctx["patient_id"])
    patient_row.birth_date = date(1920, 1, 1)
    patient_row.save(update_fields=["birth_date"])

    from apps.emr import facade as emr
    emr.create_clinical_document(
        patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"], note_type="PROGRESS",
        content_json={"diagnoses": [{"code": "E11", "display": "2型糖尿病"}]},
        actor_id=str(ctx["doc"].pk),
    )
    cohort = make_cohort(ctx, criteria={"conditions": [
        {"field": "sex", "op": "eq", "value": "M"}]})
    facade.activate_cohort(cohort["cohort_id"], actor=ctx["researcher"])
    export = facade.request_export(
        cohort["cohort_id"], fields=["pseudonym", "age", "birth_year", "sex", "diagnosis"],
        format="JSON", purpose="RESEARCH", idempotency_key=key("json"),
        actor=ctx["researcher"],
    )
    facade.approve_export(export["export_id"], decision="APPROVE", actor=ctx["auditor"],
                          password=STRONG)
    approved = facade.approve_export(export["export_id"], decision="APPROVE",
                                     actor=ctx["admin"], password=STRONG)
    artifact = facade.execute_export(export["export_id"], token=approved["token"],
                                     actor=ctx["researcher"])
    result = facade.download_export(export["export_id"], token=approved["token"],
                                    actor=ctx["researcher"])
    raw_content = result["content"]
    if isinstance(raw_content, bytes):
        raw_content = raw_content.decode("utf-8")
    rows = json.loads(raw_content)
    assert len(rows) >= 1
    assert all(r["age"] == "90+" for r in rows)
    assert all(str(r["birth_year"]).startswith("<=") for r in rows)
    # 小样本诊断抑制为 OTHER 并计数
    assert artifact["suppressed_cells"] >= 1
    assert any(r["diagnosis"] == "OTHER" for r in rows)

    # 策略快照变化使审批令牌失配 409
    export2 = facade.request_export(
        cohort["cohort_id"], fields=["subject_id"], format="JSON", purpose="RESEARCH",
        idempotency_key=key("json2"), actor=ctx["researcher"],
    )
    facade.approve_export(export2["export_id"], decision="APPROVE", actor=ctx["auditor"],
                          password=STRONG)
    approved2 = facade.approve_export(export2["export_id"], decision="APPROVE",
                                      actor=ctx["admin"], password=STRONG)
    ExportToken.objects.filter(export_id=export2["export_id"]).update(policy_version="OLD-V")
    with pytest.raises(DomainError) as exc:
        facade.execute_export(export2["export_id"], token=approved2["token"],
                              actor=ctx["researcher"])
    assert exc.value.code == "RES_EXPORT_POLICY_MISMATCH" and exc.value.status_code == 409


@pytest.mark.django_db(transaction=True)
def test_export_purge_requires_admin_and_uses_server_cutoff(monkeypatch, tmp_path):
    from rest_framework.test import APIClient

    monkeypatch.setattr("django.conf.settings.RESEARCH_EXPORT_DIR", str(tmp_path))
    ctx = setup_interop("purge")
    cohort, approved, fields = make_approved_export(ctx, fmt="CSV")
    eid = approved["export_id"]
    facade.execute_export(eid, actor=ctx["researcher"])
    artifact = ExportArtifact.objects.get(export_id=eid)
    future = (timezone.now() + timezone.timedelta(days=3)).isoformat()

    for user in (ctx["nurse"], ctx["doc"], ctx["researcher"]):
        client = APIClient()
        client.force_authenticate(user=user)
        denied = client.post("/api/v3/research/exports/purge", {"now": future}, format="json")
        assert denied.status_code == 403
        denied_one = client.post(f"/api/v3/research/exports/{eid}/purge", {}, format="json")
        assert denied_one.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.purge_expired_exports(actor=ctx["nurse"])
    assert exc.value.status_code == 403

    admin_client = APIClient()
    admin_client.force_authenticate(user=ctx["admin"])
    response = admin_client.post("/api/v3/research/exports/purge", {"now": future}, format="json")
    assert response.status_code == 200
    assert response.json()["purged_count"] == 0
    artifact.refresh_from_db()
    assert artifact.purged_at is None and artifact.storage_ref is not None
    auditor_client = APIClient()
    auditor_client.force_authenticate(user=ctx["auditor"])
    response = auditor_client.post("/api/v3/research/exports/purge", {"now": future}, format="json")
    assert response.status_code == 200 and response.json()["purged_count"] == 0
    artifact.refresh_from_db()
    assert artifact.purged_at is None
