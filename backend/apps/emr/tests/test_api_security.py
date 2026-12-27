"""REST /api/v3/emr/ 鉴权、越权、幂等、If-Match 与零 PII 泄露测试。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.emr.models import DirectorBIFact
from apps.kernel.models import AuditLog, EventLog, OutboxEvent
from .helpers import STRONG, make_department, make_user, setup_clinical, uid

BASE = "/api/v3/emr"


def _client(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def _call(client, method, path, data=None, *, key=None, if_match=None, password=None,
          expect=200):
    kwargs = {"format": "json"} if data is not None else {}
    if data is not None:
        kwargs["data"] = data
    if key is not None:
        kwargs["HTTP_IDEMPOTENCY_KEY"] = key
    if if_match is not None:
        kwargs["HTTP_IF_MATCH"] = str(if_match)
    if password is not None:
        kwargs["HTTP_X_REAUTH_PASSWORD"] = password
    response = getattr(client, method)(BASE + path, **kwargs)
    assert response.status_code == expect, (response.status_code, response.content)
    return response.json()


@pytest.mark.django_db(transaction=True)
def test_rest_note_consult_qc_infection_bi_flow_and_zero_pii():
    ctx = setup_clinical("api")
    cardio = make_department("CARDIO", "心内科")
    invitee = make_user("api_invitee", "inpatient_doc", cardio)
    doc_c, other_c, admin_c, nurse_c, dir_c, inv_c = (
        _client(ctx["doc"]), _client(ctx["other_doc"]), _client(ctx["admin"]),
        _client(ctx["nurse"]), _client(ctx["director"]), _client(invitee),
    )
    anon = APIClient()
    secret_content = "API_SECRET_CLINICAL_TEXT_999"
    secret_reason = "API_SECRET_REASON_TEXT_888"
    assert anon.post(f"{BASE}/notes/drafts", {}, format="json").status_code == 401
    draft_body = {
        "encounter_id": ctx["encounter_id"], "note_type": "PROGRESS",
        "content_json": {"chief_complaint": secret_content},
    }
    _call(other_c, "post", "/notes/drafts", draft_body, key="api-draft-unauth", expect=403)
    _call(doc_c, "post", "/notes/drafts", draft_body, expect=422)
    draft = _call(doc_c, "post", "/notes/drafts", draft_body, key="api-draft", expect=201)
    replay = _call(doc_c, "post", "/notes/drafts", draft_body, key="api-draft", expect=201)
    assert replay["note_id"] == draft["note_id"]
    mismatch = _call(
        doc_c, "post", "/notes/drafts",
        {**draft_body, "content_json": {"chief_complaint": "different"}},
        key="api-draft", expect=409,
    )
    assert mismatch["code"] == "IDEMPOTENCY_MISMATCH_409"
    _call(doc_c, "post", f"/notes/{draft['note_id']}/sign",
          {"password": STRONG}, key="api-sign-no-mat", expect=428)
    _call(doc_c, "post", f"/notes/{draft['note_id']}/sign",
          {"password": "bad"}, if_match=draft["version"], key="api-sign-bad", expect=403)
    _call(other_c, "post", f"/notes/{draft['note_id']}/sign",
          {"password": STRONG}, if_match=draft["version"], key="api-sign-other", expect=403)
    signed = _call(
        doc_c, "post", f"/notes/{draft['note_id']}/sign", {"password": STRONG},
        if_match=draft["version"], key="api-sign", expect=200,
    )
    assert signed["status"] == "SIGNED"
    _call(other_c, "get", f"/notes/{draft['note_id']}/versions/1", expect=403)
    note_view = _call(doc_c, "get", f"/notes/{draft['note_id']}/versions/1")
    assert note_view["content_json"]["chief_complaint"] == secret_content
    tampered = _call(
        doc_c, "post", "/notes/verify",
        {"version_id": signed["version_id"], "content_json": {"extra": 1}}, expect=409,
    )
    assert tampered["code"] == "SNAPSHOT_TAMPERED_409"
    amended = _call(
        doc_c, "post", f"/notes/{draft['note_id']}/amend",
        {"content_json": {"chief_complaint": "修订后", "assessment": "诊断", "plan": "治疗"},
         "reason_code": "CORRECTION", "reason_text": secret_reason},
        if_match=signed["version"], key="api-amend", expect=200,
    )
    assert amended["version"] == 2
    # 会诊 REST：非主治 403；主管发起/受邀应答/授权写/完成回收
    consult_body = {
        "encounter_id": ctx["encounter_id"], "consult_type": "GENERAL",
        "reason": "API_SECRET_CONSULT_REASON", "invitee_ids": [str(invitee.pk)],
    }
    unauth_consult = _call(
        other_c, "post", "/consults", consult_body, key="api-consult-unauth", expect=403,
    )
    assert unauth_consult["code"] == "CONSULT_INITIATOR_NOT_ATTENDING_403"
    consult = _call(doc_c, "post", "/consults", consult_body, key="api-consult", expect=201)
    assert consult["status"] == "INVITED"
    accepted = _call(
        inv_c, "post", f"/consults/{consult['consult_id']}/respond",
        {"decision": "ACCEPT", "comment": "同意"}, if_match=consult["version"],
        key="api-respond", expect=200,
    )
    assert accepted["grant_status"] == "ACTIVE"
    revised = _call(
        inv_c, "post", f"/consults/{consult['consult_id']}/revise-note",
        {"content_json": {"opinion": "会诊意见"}}, key="api-consult-note", expect=200,
    )
    assert revised["consult_id"] == consult["consult_id"]
    _call(other_c, "get", f"/consults/{consult['consult_id']}", expect=403)
    _call(doc_c, "post", f"/consults/{consult['consult_id']}/complete",
          {"conclusion": "结论"}, if_match=accepted["version"], key="api-complete", expect=200)
    revoked = _call(
        inv_c, "post", f"/consults/{consult['consult_id']}/revise-note",
        {"note_id": revised["note_id"], "content_json": {"opinion": "完成后"}},
        key="api-consult-note-after", expect=403,
    )
    assert revoked["code"] == "CONSULT_GRANT_REVOKED_403"
    # 质控 API
    _call(nurse_c, "post", "/qc/scan", {"encounter_id": ctx["encounter_id"]},
          key="api-qc-unauth", expect=403)
    scan = _call(
        admin_c, "post", "/qc/scan", {"encounter_id": ctx["encounter_id"]},
        key="api-qc-scan", expect=200,
    )
    assert scan["created"] >= 1
    _call(other_c, "get", f"/qc/defects?encounter_id={ctx['encounter_id']}", expect=403)
    _call(admin_c, "get", f"/qc/defects?encounter_id={ctx['encounter_id']}", expect=200)
    # 新病历产生院感预警并经人工 API 确认
    draft2 = _call(
        doc_c, "post", "/notes/drafts",
        {"encounter_id": ctx["encounter_id"], "note_type": "EMERGENCY",
         "content_json": {"temperature": 39.5, "diagnosis": "肺部感染"}},
        key="api-draft2", expect=201,
    )
    _call(doc_c, "post", f"/notes/{draft2['note_id']}/sign",
          {"password": STRONG}, if_match=draft2["version"], key="api-sign2", expect=200)
    screen = _call(
        nurse_c, "post", "/infection/screen", {"encounter_id": ctx["encounter_id"]},
        key="api-inf-screen", expect=200,
    )
    assert screen["created"] >= 1
    alert_id = screen["alerts"][0]["alert_id"]
    _call(nurse_c, "post", f"/infection/alerts/{alert_id}/confirm",
          {"content": {"x": 1}}, key="api-inf-confirm-unauth", expect=403)
    confirmed = _call(
        admin_c, "post", f"/infection/alerts/{alert_id}/confirm",
        {"content": {"report": "API_SECRET_REPORT_BODY"}}, key="api-inf-confirm", expect=200,
    )
    assert confirmed["status"] == "REPORTED"
    # 院长 BI API
    now = timezone.now()
    for _ in range(5):
        DirectorBIFact.objects.create(
            metric_code="QC_PASS_RATE", org_key="ED", period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=1), metric_value=Decimal("10.00"),
            sample_count=1, as_of=now,
        )
    _call(doc_c, "get", "/bi/query?metrics=QC_PASS_RATE", expect=403)
    query = _call(dir_c, "get", "/bi/query?metrics=QC_PASS_RATE&org_key=ED")
    assert query["deidentified"] is True and query["metrics"]["QC_PASS_RATE"] == "50.00"
    _call(doc_c, "post", "/bi/export", {"metrics": ["QC_PASS_RATE"]},
          key="api-bi-export-unauth", expect=403)
    export = _call(
        dir_c, "post", "/bi/export",
        {"metrics": ["QC_PASS_RATE"], "org_key": "ED", "reason": "API_SECRET_BI_REASON"},
        key="api-bi-export", expect=202,
    )
    assert export["status"] == "PENDING" and export["watermark_id"].startswith("WM-")
    replay_export = _call(
        dir_c, "post", "/bi/export",
        {"metrics": ["QC_PASS_RATE"], "org_key": "ED", "reason": "API_SECRET_BI_REASON"},
        key="api-bi-export", expect=202,
    )
    assert replay_export["export_job_id"] == export["export_job_id"]
    # 响应与审计/事件/Outbox 均不泄露病历正文、诊断原文、患者姓名与自由文本 reason
    secrets = [
        secret_content, secret_reason, "API_SECRET_CONSULT_REASON", "API_SECRET_REPORT_BODY",
        "API_SECRET_BI_REASON", "肺部感染", str(ctx["patient"]["name"]), "api患者姓名",
    ]
    response_dump = " ".join(str(item) for item in [note_view, consult, scan, query, export])
    ledger_dump = " ".join(
        [str(list(EventLog.objects.values_list("payload_json", flat=True))),
         str(list(OutboxEvent.objects.values_list("payload_json", flat=True))),
         str(list(AuditLog.objects.values_list("detail_json", flat=True)))]
    )
    for secret in secrets:
        if secret != secret_content:
            assert secret not in response_dump, secret
        assert secret not in ledger_dump, secret
