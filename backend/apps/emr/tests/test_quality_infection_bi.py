"""五级质控、院感人工确认不可变上报与院长 BI 权限/隐私测试。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.emr import facade
from apps.emr.models import (
    BIExportJob, DirectorBIFact, EMRQualityDefect, InfectionAlert, InfectionReport,
    QCRulePackage, QualityRectification,
)
from apps.kernel.models import AuditLog, EventLog, OutboxEvent
from .helpers import make_department, make_user, setup_clinical, sign_sample_note, uid


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_quality_scan_idempotent_rectify_dual_review_and_immutability():
    ctx = setup_clinical("qc")
    _draft, signed = sign_sample_note(
        ctx, key="qc-note", content={"chief_complaint": "胸痛主诉敏感文本"},
    )
    scan = facade.scan_emr_defects(
        encounter_id=ctx["encounter_id"], actor=ctx["admin"], idempotency_key="qc-scan",
    )
    assert scan["created"] >= 2 and scan["scanned"] == 1
    codes = {item["rule_code"] for item in scan["defects"]}
    assert "EMR_DIAGNOSIS_MISSING" in codes and "EMR_PLAN_MISSING" in codes
    assert EMRQualityDefect.objects.count() == scan["created"]
    # 不改写已签病历
    from apps.emr.models import ClinicalNoteVersion

    version = ClinicalNoteVersion.objects.get(pk=uid(signed["version_id"]))
    assert version.content_json == {"chief_complaint": "胸痛主诉敏感文本"}
    assert bytes(version.snapshot_hash).hex() == signed["snapshot_hash"]
    again = facade.scan_emr_defects(
        encounter_id=ctx["encounter_id"], actor=ctx["admin"], idempotency_key="qc-scan-2",
    )
    assert again["created"] == 0 and again["skipped"] >= 2
    with pytest.raises(facade.DomainError) as exc:
        facade.scan_emr_defects(actor=ctx["admin"], idempotency_key="qc-scan-broad")
    assert exc.value.code == "QC_SCAN_SCOPE_TOO_BROAD_422"
    with pytest.raises(facade.DomainError) as exc:
        facade.scan_emr_defects(
            encounter_id=ctx["encounter_id"], rule_version="BAD_VERSION", actor=ctx["admin"],
            idempotency_key="qc-scan-bad-rule",
        )
    assert exc.value.code == "QC_RULE_VERSION_INVALID_422"
    defect = EMRQualityDefect.objects.get(
        pk=uid(scan["defects"][0]["defect_id"]),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.rectify_defect(
            defect.pk, evidence_refs=[], expected_version=defect.version, actor=ctx["doc"],
            idempotency_key="qc-rect-empty",
        )
    assert exc.value.code == "QC_EVIDENCE_MISSING_422"
    rect = facade.rectify_defect(
        defect.pk, evidence_refs=["EMR-SCAN-1"], summary="已补充诊断",
        expected_version=defect.version, actor=ctx["doc"], idempotency_key="qc-rect-1",
    )
    assert rect["status"] == "RECTIFYING"
    with pytest.raises(facade.DomainError) as exc:
        facade.rectify_defect(
            defect.pk, evidence_refs=["EMR-SCAN-2"], summary="自审",
            expected_version=rect["version"], actor=ctx["doc"], idempotency_key="qc-self-review",
        )
    assert exc.value.code == "DEFECT_SELF_REVIEW_403"
    closed = facade.rectify_defect(
        defect.pk, evidence_refs=["EMR-SCAN-3"], summary="复核通过",
        expected_version=rect["version"], actor=ctx["admin"], idempotency_key="qc-close",
    )
    assert closed["status"] == "CLOSED"
    with pytest.raises(facade.DomainError) as exc:
        facade.rectify_defect(
            defect.pk, evidence_refs=["x"], expected_version=closed["version"], actor=ctx["admin"],
            idempotency_key="qc-closed-again",
        )
    assert exc.value.code == "DEFECT_CLOSED_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.appeal_defect(
            defect.pk, reason="不服", evidence_refs=["x"], expected_version=closed["version"],
            actor=ctx["doc"], idempotency_key="qc-appeal-closed",
        )
    assert exc.value.code == "DEFECT_NOT_APPEALABLE_409"
    # 自定义规则包复议闭环
    QCRulePackage.objects.create(
        code="QC-PKG", version=1, status="PUBLISHED",
        dsl_json={"rules": [{"code": "CUSTOM_ALLERGY", "required_fields": ["allergy"],
                             "severity": "HIGH"}]},
    )
    custom = facade.scan_emr_defects(
        encounter_id=ctx["encounter_id"], rule_package="QC-PKG", actor=ctx["admin"],
        idempotency_key="qc-scan-custom",
    )
    assert any(item["rule_code"] == "CUSTOM_ALLERGY" for item in custom["defects"])
    custom_defect = EMRQualityDefect.objects.get(rule_code="CUSTOM_ALLERGY")
    appealed = facade.appeal_defect(
        custom_defect.pk, reason="患者无过敏史", evidence_refs=["DOC-1"],
        expected_version=custom_defect.version, actor=ctx["doc"], idempotency_key="qc-appeal",
    )
    assert appealed["status"] == "APPEALED"
    rect_table = QualityRectification._meta.db_table
    msg = _raw_error(f'UPDATE "{rect_table}" SET status = %s', ["REJECTED"])
    assert "immutable" in msg
    msg = _raw_error(f'DELETE FROM "{rect_table}"', [])
    assert "immutable" in msg


@pytest.mark.django_db(transaction=True)
def test_infection_screen_manual_confirm_and_report_immutability():
    ctx = setup_clinical("inf")
    sign_sample_note(
        ctx, key="inf-note",
        content={"chief_complaint": "发热患者姓名敏感", "temperature": 39.2,
                 "diagnosis": "脓毒症诊断原文"},
    )
    screen = facade.screen_infection(
        encounter_id=ctx["encounter_id"], actor=ctx["nurse"], idempotency_key="inf-screen",
    )
    assert screen["created"] >= 2
    assert InfectionReport.objects.count() == 0
    alert_codes = {item["rule_code"] for item in screen["alerts"]}
    assert "INFECTION_FEVER" in alert_codes
    again = facade.screen_infection(
        encounter_id=ctx["encounter_id"], actor=ctx["nurse"], idempotency_key="inf-screen-2",
    )
    assert again["created"] == 0 and again["skipped"] >= 2
    alert_id = next(item["alert_id"] for item in screen["alerts"] if item["rule_code"] == "INFECTION_FEVER")
    for actor in (ctx["nurse"],):
        with pytest.raises(facade.DomainError) as exc:
            facade.confirm_infection_report(
                alert_id, content_json={"note": "确认"}, actor=actor,
                idempotency_key=f"inf-confirm-{actor.username}",
            )
        assert exc.value.code == "INFECTION_NOT_CONFIRMED_403"
    report = facade.confirm_infection_report(
        alert_id, content_json={"case_summary": "疑似院内感染病例"}, actor=ctx["admin"],
        idempotency_key="inf-confirm",
    )
    assert report["status"] == "REPORTED"
    assert InfectionAlert.objects.get(pk=uid(alert_id)).status == "REPORTED"
    with pytest.raises(facade.DomainError) as exc:
        facade.confirm_infection_report(
            alert_id, content_json={"x": 1}, actor=ctx["admin"], idempotency_key="inf-confirm-2",
        )
    assert exc.value.code == "INFECTION_ALERT_STALE_409"
    report_table = InfectionReport._meta.db_table
    msg = _raw_error(f'UPDATE "{report_table}" SET status = %s', ["CORRECTED"])
    assert "immutable" in msg
    msg = _raw_error(f'DELETE FROM "{report_table}"', [])
    assert "immutable" in msg


@pytest.mark.django_db(transaction=True)
def test_director_bi_scope_k_anonymity_export_and_zero_pii_ledger():
    ctx = setup_clinical("bi")
    researcher = make_user("bi_researcher", "researcher", ctx["ed"])
    doctor = ctx["other_doc"]
    now = timezone.now()
    start, end = now - timedelta(days=1), now + timedelta(days=1)
    for _ in range(3):
        DirectorBIFact.objects.create(
            metric_code="QC_PASS_RATE", metric_version=1, org_key="ED",
            period_start=start, period_end=end, metric_value=Decimal("90.00"),
            sample_count=1, as_of=now,
        )
    hidden = facade.director_bi_query(
        metrics=["QC_PASS_RATE"], start=start, end=end, org_key="ED",
        actor=ctx["director"],
    )
    assert hidden["deidentified"] is True
    assert hidden["results"][0]["suppressed"] is True
    assert hidden["metrics"]["QC_PASS_RATE"] is None
    assert "QC_PASS_RATE" in hidden["suppressed_metrics"]
    for _ in range(2):
        DirectorBIFact.objects.create(
            metric_code="QC_PASS_RATE", metric_version=1, org_key="ED",
            period_start=start, period_end=end, metric_value=Decimal("90.00"),
            sample_count=1, as_of=now,
        )
    visible = facade.director_bi_query(
        metrics=["QC_PASS_RATE"], start=start, end=end, org_key="ED",
        actor=ctx["director"],
    )
    assert visible["results"][0]["suppressed"] is False
    assert visible["metrics"]["QC_PASS_RATE"] == "450.00"
    for actor, code in ((doctor, "BI_SCOPE_FORBIDDEN_403"), (researcher, "BI_SCOPE_FORBIDDEN_403")):
        with pytest.raises(facade.DomainError) as exc:
            facade.director_bi_query(metrics=["QC_PASS_RATE"], actor=actor)
        assert exc.value.code == code
    with pytest.raises(facade.DomainError) as exc:
        facade.director_bi_query(
            metrics=["QC_PASS_RATE"], org_key="OPD", actor=ctx["director"],
        )
    assert exc.value.code == "BI_SCOPE_FORBIDDEN_403"
    with pytest.raises(facade.DomainError) as exc:
        facade.director_bi_query(metrics=["NOT_A_METRIC"], actor=ctx["director"])
    assert exc.value.code == "BI_METRIC_UNKNOWN_422"
    with pytest.raises(facade.DomainError) as exc:
        facade.request_bi_export(
            metrics=["QC_PASS_RATE"], actor=doctor, idempotency_key="bi-export-unauth",
        )
    assert exc.value.code == "BI_EXPORT_FORBIDDEN_403"
    with pytest.raises(facade.DomainError) as exc:
        facade.request_bi_export(
            metrics=["QC_PASS_RATE"], include_pii=True, actor=ctx["director"],
            idempotency_key="bi-export-pii",
        )
    assert exc.value.code == "BI_EXPORT_PII_BLOCKED_422"
    export = facade.request_bi_export(
        metrics=["QC_PASS_RATE"], start=start, end=end, org_key="ED",
        reason="院长月会导出敏感理由", actor=ctx["director"], idempotency_key="bi-export",
    )
    assert export["status"] == "PENDING" and export["watermark_id"].startswith("WM-")
    assert export["http_status"] == 202
    job = BIExportJob.objects.get(pk=uid(export["export_job_id"]))
    assert job.status == "PENDING" and job.watermark_id == export["watermark_id"]
    replay = facade.request_bi_export(
        metrics=["QC_PASS_RATE"], start=start, end=end, org_key="ED",
        reason="院长月会导出敏感理由", actor=ctx["director"], idempotency_key="bi-export",
    )
    assert replay["export_job_id"] == export["export_job_id"]
    # 审计/事件/Outbox 零 PII 与自由文本泄露
    secrets = ["胸痛主诉敏感文本", "发热患者姓名敏感", "脓毒症诊断原文", "敏感理由",
               "会诊原因敏感文本", "取消原因敏感文本", "患者姓名"]
    ledger_dump = " ".join(
        [str(list(EventLog.objects.values_list("payload_json", flat=True))),
         str(list(OutboxEvent.objects.values_list("payload_json", flat=True))),
         str(list(AuditLog.objects.values_list("detail_json", flat=True)))]
    )
    for secret in secrets:
        assert secret not in ledger_dump, secret
