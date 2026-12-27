"""科研队列/导出所有者、诊断编码/科室归一化与失败下载不耗令牌回归测试。"""

from __future__ import annotations

import os

import pytest

from apps.interop_research import facade
from apps.interop_research.models import ExportArtifact, ExportToken
from dawn_his.exceptions import DomainError
from .helpers import key, make_approved_export, make_cohort, make_user, setup_interop


@pytest.mark.django_db(transaction=True)
def test_research_dsl_diagnosis_code_and_department_normalization():
    parsed = facade.parse_natural_language(
        "age >= 60 AND diagnosis_code = 'I10' AND department: CARDIOLOGY",
    )
    fields = {item["field"]: item for item in parsed["conditions"]}
    assert fields["age"]["value"] == 60
    assert fields["diagnosis"]["value"] == "I10"
    assert fields["department"]["value"] == "CARD"

    checked = facade.validate_criteria({"conditions": [
        {"field": "diagnosis_code", "op": "eq", "value": "I10"},
        {"field": "department_code", "op": "eq", "value": "RESPIRATORY"},
    ]})
    normalized = {item["field"]: item["value"] for item in checked["conditions"]}
    assert normalized["diagnosis"] == "I10" and normalized["department"] == "RESP"

    chinese = facade.parse_natural_language("呼吸内科 哮喘")
    cfields = {item["field"]: item for item in chinese["conditions"]}
    assert cfields["department"]["value"] == "RESP"
    assert cfields["diagnosis"]["value"] == "J45"


@pytest.mark.django_db(transaction=True)
def test_cohort_and_export_ownership_unified_across_researcher_operations():
    ctx = setup_interop("b2own")
    cohort = make_cohort(ctx)
    other = make_user("b2own_other_res", "researcher", ctx["opd"])
    cid = cohort["cohort_id"]
    criteria = {"conditions": [{"field": "age", "op": "gt", "value": 10}]}
    calls = [
        lambda: facade.build_cohort(
            {"name": "篡改", "criteria": criteria, "cohort_id": cid}, actor=other,
        ),
        lambda: facade.activate_cohort(cid, actor=other),
        lambda: facade.archive_cohort(cid, actor=other),
        lambda: facade.preview_cohort(cid, actor=other),
        lambda: facade.request_export(
            cid, fields=["sex"], format="CSV", actor=other, idempotency_key=key("b2-x"),
        ),
    ]
    for call in calls:
        with pytest.raises(DomainError) as exc:
            call()
        assert exc.value.code == "RES_SCOPE_DENIED" and exc.value.status_code == 403

    export = facade.request_export(
        cid, fields=["sex"], format="CSV", actor=ctx["researcher"],
        idempotency_key=key("b2-own-exp"),
    )
    other_list = facade.list_exports(actor=other)
    assert export["export_id"] not in {item["export_id"] for item in other_list["items"]}
    with pytest.raises(DomainError) as exc:
        facade.get_export(export["export_id"], actor=other)
    assert exc.value.code == "RES_SCOPE_DENIED"
    with pytest.raises(DomainError) as exc:
        facade.execute_export(export["export_id"], actor=other)
    assert exc.value.code == "RES_SCOPE_DENIED"
    admin_view = facade.list_exports(actor=ctx["admin"])
    assert export["export_id"] in {item["export_id"] for item in admin_view["items"]}
    assert facade.get_export(export["export_id"], actor=ctx["admin"])["export_id"] == (
        export["export_id"]
    )


@pytest.mark.django_db(transaction=True)
def test_ready_export_issues_applicant_token_and_failed_download_keeps_token(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr("django.conf.settings.RESEARCH_EXPORT_DIR", str(tmp_path))
    ctx = setup_interop("b2dl")
    _, approved, _fields = make_approved_export(ctx, fmt="CSV")
    eid = approved["export_id"]
    artifact = facade.execute_export(eid, actor=ctx["researcher"])
    token = artifact.get("token") or artifact.get("download_token")
    assert token and token != approved["token"]
    stored = ExportArtifact.objects.get(export_id=eid)
    original = open(stored.storage_ref, "rb").read()
    with open(stored.storage_ref, "wb") as handle:
        handle.write(b"corrupted-body")
    with pytest.raises(DomainError) as exc:
        facade.download_export(eid, token=token, actor=ctx["researcher"])
    assert exc.value.code == "RES_EXPORT_TOKEN_INVALID" and exc.value.status_code == 410
    token_row = ExportToken.objects.get(export_id=eid)
    assert token_row.consumed_at is None
    with open(stored.storage_ref, "wb") as handle:
        handle.write(original)
    downloaded = facade.download_export(eid, token=token, actor=ctx["researcher"])
    assert downloaded["sha256"] == stored.sha256
    assert len(downloaded["content"]) == len(original)
    with pytest.raises(DomainError) as exc:
        facade.download_export(eid, token=token, actor=ctx["researcher"])
    assert exc.value.code == "RES_EXPORT_TOKEN_INVALID"
    assert os.path.exists(stored.storage_ref)
