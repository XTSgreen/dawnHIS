"""医技 REST API 安全测试：认证、幂等、外部门禁、危急值确认与统一访问入口。"""

from __future__ import annotations

from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from apps.diagnostics import facade
from apps.diagnostics.models import CriticalValueDelivery
from apps.orders_med import facade as orders
from .helpers import STRONG, key, make_received, setup_diag, signed_payload, ts

BASE = "/api/v3/diagnostics"


def _client(user=None):
    client = APIClient()
    if user is not None:
        client.force_authenticate(user)
    return client


def _call(client, method, path, data=None, *, key_value=None, if_match=None,
          password=None, expect=200):
    kwargs = {"format": "json"} if data is not None else {}
    if data is not None:
        kwargs["data"] = data
    if key_value is not None:
        kwargs["HTTP_IDEMPOTENCY_KEY"] = key_value
    if if_match is not None:
        kwargs["HTTP_IF_MATCH"] = str(if_match)
    if password is not None:
        kwargs["HTTP_X_REAUTH_PASSWORD"] = password
    response = getattr(client, method)(BASE + path, **kwargs)
    assert response.status_code == expect, (response.status_code, response.content)
    return response.json()


@pytest.mark.django_db(transaction=True)
def test_rest_specimen_report_critical_and_access_security():
    ctx = setup_diag("api")
    anon = _client()
    nurse = _client(ctx["nurse"])
    tech = _client(ctx["tech"])
    doc = _client(ctx["doc"])
    other = _client(ctx["other_doc"])
    admin = _client(ctx["admin"])

    apply_body = {
        "order_id": ctx["order_id"], "patient_id": ctx["patient_id"],
        "encounter_id": ctx["encounter_id"], "item_codes": ["K"],
    }
    assert anon.post(f"{BASE}/specimens", apply_body, format="json").status_code == 401
    researcher = _client(ctx["researcher"])
    _call(researcher, "post", "/specimens", apply_body, key_value=key("res"), expect=403)
    applied = _call(nurse, "post", "/specimens", apply_body, key_value="api-apply", expect=201)
    replay = _call(nurse, "post", "/specimens", apply_body, key_value="api-apply", expect=201)
    assert replay["specimen_id"] == applied["specimen_id"]
    barcode = f"API-{uuid4().hex[:8].upper()}"
    collected = _call(
        nurse, "post", f"/specimens/{applied['specimen_id']}/collect",
        {"barcode": barcode}, key_value=key("col"), expect=200,
    )
    assert collected["status"] == "COLLECTED"
    _call(nurse, "post", f"/specimens/{applied['specimen_id']}/handover", {},
          key_value=key("ho"), expect=200)
    received = _call(
        tech, "post", f"/specimens/{applied['specimen_id']}/receive",
        {"barcode": barcode}, key_value=key("rcv"), expect=200,
    )
    assert received["status"] == "RECEIVED"
    # 无资质采集返回 403
    applied2 = _call(nurse, "post", "/specimens", apply_body, key_value=key("a2"), expect=201)
    _call(other, "post", f"/specimens/{applied2['specimen_id']}/collect",
          {"barcode": f"X-{uuid4().hex[:6]}"}, key_value=key("badc"), expect=403)

    # 报告核验发布 + 危急值识别/送达/再认证确认
    result = {"items": [{"item_code": "K", "value": "6.8", "flag": "CRITICAL"}]}
    draft = _call(
        tech, "post", "/reports/lab", {"specimen_id": received["specimen_id"], "result_json": result},
        key_value=key("draft"), expect=201,
    )
    verified = _call(
        tech, "post", f"/reports/lab/{draft['report_id']}/verify", {"opinion": "ok"},
        if_match=1, key_value=key("ver"), expect=200,
    )
    released = _call(
        tech, "post", f"/reports/lab/{draft['report_id']}/release", {},
        if_match=verified["version"], key_value=key("rel"), expect=200,
    )
    assert released["status"] == "RELEASED" and released["current"] is True
    delivery = CriticalValueDelivery.objects.get(
        report_id=released["report_id"], report_version=1, item_code="K",
    )
    assert delivery.status == "DELIVERED"
    delivery_id = str(delivery.pk)
    _call(tech, "post", f"/critical-values/{delivery_id}/deliver", {"channel": "IN_APP"},
          key_value=key("deliv"), expect=200)
    _call(nurse, "post", f"/critical-values/{delivery_id}/acknowledge",
          {"opinion": "已确认"}, key_value=key("ack-n"), password=STRONG, expect=403)
    _call(doc, "post", f"/critical-values/{delivery_id}/acknowledge",
          {"opinion": "未带密码"}, key_value=key("ack-nopwd"), expect=401)
    acked = _call(
        doc, "post", f"/critical-values/{delivery_id}/acknowledge",
        {"opinion": "已复核处置", "credential_method": "PASSWORD_REAUTH"},
        key_value=key("ack-ok"), password=STRONG, expect=200,
    )
    assert acked["status"] == "ACKED"

    # 统一访问 REST 入口：列表/详情/趋势/派发/标本/FHIR
    scope_q = f"patient_id={ctx['patient_id']}&encounter_id={ctx['encounter_id']}"
    obj_list = _call(doc, "get", f"/objects?resource_type=lab_report&{scope_q}", expect=200)
    assert obj_list["count"] >= 1
    obj_detail = _call(doc, "get", f"/objects/lab_report/{released['report_id']}?{scope_q}",
                       expect=200)
    assert obj_detail["result_json"]["items"][0]["item_code"] == "K"
    _call(other, "get", f"/objects/lab_report/{released['report_id']}?{scope_q}", expect=403)
    _call(doc, "get", f"/trend?metric_code=K&{scope_q}", expect=200)
    _call(doc, "get", f"/dispatch?{scope_q}", expect=200)
    specimens = _call(doc, "get", f"/specimens?{scope_q}", expect=200)
    assert specimens["count"] >= 1
    fhir = _call(doc, "get", f"/fhir/DiagnosticReport/{released['report_id']}?{scope_q}",
                 expect=200)
    assert fhir["resourceType"] == "DiagnosticReport"
    bundle = _call(doc, "get", f"/fhir/DiagnosticReport?{scope_q}", expect=200)
    assert bundle["resourceType"] == "Bundle" and bundle["total"] >= 1
    _call(other, "post", "/fhir/write",
          {"resource_type": "Patient", "operation": "update", "payload": {"name": "x"}},
          key_value=key("badfhir"), expect=422)
    _call(other, "post", "/fhir/write",
          {"resource_type": "DiagnosticReport", "operation": "amend",
           "payload": {"report_id": released["report_id"], "result_json": {"items": []}}},
          key_value=key("crossfhir"), expect=403)
    _call(other, "get", f"/objects?resource_type=lab_report&{scope_q}", expect=403)


@pytest.mark.django_db(transaction=True)
def test_rest_external_ingest_and_late_after_stop():
    ctx = setup_diag("api_ext")
    spec = make_received(ctx)
    admin = _client(ctx["admin"])
    anon = _client()
    secret = "api-sender-secret"
    code = f"API-LIS-{uuid4().hex[:6]}"
    sender = _call(
        admin, "post", "/external/senders",
        {"sender_code": code, "sender_type": "LIS", "shared_secret": secret},
        key_value=key("sender"), expect=201,
    )
    assert sender["sender_code"] == code
    body = {
        "sender_code": code, "msg_no": f"API-{uuid4().hex[:8]}",
        "msg_type": "LAB_RESULT", "order_no": ctx["order_no"],
        "patient_no": ctx["mrn"], "specimen_barcode": spec["barcode"],
        "result_json": {"items": [{"item_code": "K", "value": "4.2"}]},
    }
    signature, moment = signed_payload(secret, body, ts())
    request_body = {**body, "timestamp": moment, "signature": signature}
    accepted = _call(anon, "post", "/external/ingest", request_body, expect=200)
    assert accepted["outcome"] == "ACCEPTED" and accepted["report_id"]
    duplicate = _call(anon, "post", "/external/ingest", request_body, expect=200)
    assert duplicate["outcome"] == "DUPLICATE"
    bad_sig = _call(
        anon, "post", "/external/ingest",
        {**request_body, "msg_no": f"BAD-{uuid4().hex[:5]}", "signature": "bad"},
        expect=401,
    )
    assert bad_sig["code"] == "EXT_AUTH_FAILED"
    unknown = _call(
        anon, "post", "/external/ingest", {**request_body, "sender_code": "NOPE"},
        expect=403,
    )
    assert unknown["code"] == "EXT_SENDER_UNKNOWN"

    # 停嘱并通过 API 传播 → 迟到结果 202
    order = orders.discontinue_order(
        ctx["order_id"], reason_code="CLINICAL_CHANGE",
        expected_version=ctx["order"]["version"], actor=ctx["doc"],
        idempotency_key=key("api-disc"),
    )
    prop = _call(admin, "post", "/stop-propagations", {"order_id": ctx["order_id"]},
                 key_value=key("api-prop"), expect=201)
    assert prop["LIS"]["status"] == "PENDING" and prop["PACS"]["status"] == "PENDING"
    late_body = {
        **body, "msg_no": f"LATE-API-{uuid4().hex[:6]}",
        "result_json": {"items": [{"item_code": "K", "value": "7.0"}]},
        "stop_version": 0,
    }
    late_sig, late_ts = signed_payload(secret, late_body, ts())
    late = _call(
        anon, "post", "/external/ingest",
        {**late_body, "timestamp": late_ts, "signature": late_sig}, expect=202,
    )
    assert late["outcome"] == "LATE_AFTER_STOP" and late["late_after_stop"] is True
    # 回执与超时失败 API 状态单调
    receipt = _call(
        admin, "post", f"/stop-propagations/{prop['LIS']['stop_id']}/receipt",
        {"status": "ACKED", "ack_no": "API-ACK"}, key_value=key("receipt"), expect=200,
    )
    assert receipt["status"] == "ACKED"
    failure = _call(
        admin, "post", f"/stop-propagations/{prop['PACS']['stop_id']}/failure",
        {"error": "timeout", "timeout": True, "status_code": 504}, expect=200,
    )
    assert failure["status"] == "PENDING"
