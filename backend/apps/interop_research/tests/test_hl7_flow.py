"""HL7 入站认证、去重、不可变约束与 ADT 映射测试。"""

from __future__ import annotations

import hashlib

import pytest
from django.db import DatabaseError, transaction

from apps.interop_research import facade
from apps.interop_research.models import (
    HL7AckLog, HL7Inbox, HL7Mapping, HL7ParseResult, HL7Sender,
)
from apps.interop_research.services import hl7_service
from apps.interop_research.services.hl7_auth import sign_hl7_payload
from apps.patient_resource import facade as pr
from apps.patient_resource.models import Encounter, Patient
from dawn_his.exceptions import DomainError
from apps.diagnostics.tests.helpers import register_patient

from .helpers import hl7_msg, make_sender, pid_segment, setup_interop


def _receive(sender, raw, **kwargs):
    return facade.hl7_receive(
        raw, cert_fingerprint=sender.cert_fingerprint, remote_addr="127.0.0.1", **kwargs,
    )


@pytest.mark.django_db(transaction=True)
def test_hl7_sender_authentication_failures_and_rate_limit(settings, monkeypatch):
    ctx = setup_interop("hauth")
    raw = hl7_msg("ADT^A08", "CTRL-HAUTH-0", pid_segments=[pid_segment(ctx)])
    assert facade.hl7_receive(raw)["ack_code"] == "AR"
    assert facade.hl7_receive(raw)["error_code"] == "HL7_AUTH_REQUIRED"
    unknown = facade.hl7_receive(raw, cert_fingerprint="fp-not-registered")
    assert unknown["ack_code"] == "AR" and unknown["error_code"] == "HL7_SENDER_UNTRUSTED"
    assert unknown["inbox_id"] is None
    assert HL7Inbox.objects.count() == 0

    fp = "fp-hauth-01"
    sender = make_sender(ctx, code="HAUTH", fingerprint=fp)
    # 发送方编码/ID 查询与租户、禁用、来源 IP 限制
    with pytest.raises(Exception) as exc:
        hl7_service.authenticate_sender(sender_code="HAUTH", tenant_id="default")
    assert exc.value.code == "HL7_AUTH_REQUIRED"
    resolved = hl7_service.authenticate_sender(
        fp, sender_code="HAUTH", tenant_id="default",
    )
    assert resolved.pk == sender.pk
    with pytest.raises(Exception) as exc:
        hl7_service.authenticate_sender(cert_fingerprint=fp, tenant_id="other")
    assert exc.value.code == "HL7_SENDER_UNTRUSTED"
    disabled = make_sender(ctx, code="HDIS", fingerprint="fp-disabled")
    disabled.enabled = False
    disabled.save(update_fields=["enabled"])
    disabled_result = facade.hl7_receive(raw, cert_fingerprint="fp-disabled")
    assert disabled_result["ack_code"] == "AR"
    assert disabled_result["error_code"] == "HL7_SENDER_UNTRUSTED"

    cidr = make_sender(ctx, code="HCIDR", fingerprint="fp-cidr", allowed_ip_cidr="10.0.0.0/8")
    cidr_msg = hl7_msg("ADT^A08", "CTRL-HAUTH-CIDR", pid_segments=[pid_segment(ctx)])
    no_ip = facade.hl7_receive(cidr_msg, cert_fingerprint=cidr.cert_fingerprint)
    assert no_ip["ack_code"] == "AR" and no_ip["error_code"] == "HL7_SENDER_UNTRUSTED"
    wrong_ip = facade.hl7_receive(cidr_msg, cert_fingerprint=cidr.cert_fingerprint,
                                  remote_addr="192.168.1.9")
    assert wrong_ip["ack_code"] == "AR"
    assert HL7Inbox.objects.count() == 0
    ok = facade.hl7_receive(cidr_msg, cert_fingerprint=cidr.cert_fingerprint,
                            remote_addr="10.1.2.3")
    assert ok["ack_code"] == "AA" and ok["status"] == "APPLIED"

    # 限流：同发送方超配额返回 AE 且不落新 Inbox
    old_limit = settings.HL7_RATE_LIMIT_PER_MINUTE
    settings.HL7_RATE_LIMIT_PER_MINUTE = 1
    hl7_service._RATE_BUCKETS.clear()
    try:
        first = _receive(sender, hl7_msg("ADT^A08", "CTRL-RATE-1",
                                         pid_segments=[pid_segment(ctx)]))
        assert first["ack_code"] == "AA"
        before = HL7Inbox.objects.count()
        second = _receive(sender, hl7_msg("ADT^A08", "CTRL-RATE-2",
                                          pid_segments=[pid_segment(ctx)]))
        assert second["ack_code"] == "AE"
        assert second["error_code"] == "HL7_RATE_LIMITED"
        assert HL7Inbox.objects.count() == before
    finally:
        settings.HL7_RATE_LIMIT_PER_MINUTE = old_limit
        hl7_service._RATE_BUCKETS.clear()


@pytest.mark.django_db(transaction=True)
def test_hl7_dedupe_raw_conflict_and_immutable_constraints():
    ctx = setup_interop("hdedupe")
    sender = make_sender(ctx, code="HDEDUPE", fingerprint="fp-hdedupe")
    raw = hl7_msg(
        "ADT^A08", "CTRL-D1", pid_segments=[pid_segment(ctx, name="去重^患者")],
        timestamp="20260101120000",
    )
    first = _receive(sender, raw)
    assert first["ack_code"] == "AA" and first["status"] == "APPLIED"
    assert first["created"] is True and first["duplicate"] is False
    inbox = HL7Inbox.objects.get(pk=first["inbox_id"])
    expected_key = hashlib.sha256(f"{sender.pk}|CTRL-D1|ADT|A08".encode()).hexdigest()
    assert inbox.dedupe_key == expected_key
    assert inbox.raw_payload and inbox.raw_sha256 == hashlib.sha256(raw.encode()).hexdigest()
    kinds = {m.resource_type for m in HL7Mapping.objects.filter(inbox=inbox)}
    assert {"ADT_EVENT", "PATIENT", "ENCOUNTER"} <= kinds
    assert HL7AckLog.objects.filter(inbox=inbox).count() == 1

    # 同消息重发返回原 ACK 与原状态，不重复落库
    again = _receive(sender, raw)
    assert again["duplicate"] is True and again["error_code"] == "HL7_DUPLICATE"
    assert again["ack_code"] == "AA" and again["inbox_id"] == first["inbox_id"]
    assert again["raw_conflict"] is False
    assert HL7Inbox.objects.count() == 1
    # 同控制号但报文内容不同：去重键命中并标记冲突
    conflict = _receive(sender, raw + "NTE|1||附加说明\r")
    assert conflict["duplicate"] is True and conflict["raw_conflict"] is True
    assert HL7Inbox.objects.count() == 1

    # 原始报文/摘要/去重键不可修改
    for field, value in (
        ("raw_payload", b"tampered"), ("raw_sha256", "0" * 64), ("dedupe_key", "1" * 64),
    ):
        with pytest.raises(DatabaseError):
            with transaction.atomic():
                HL7Inbox.objects.filter(pk=inbox.pk).update(**{field: value})
    # processed_at 不得早于 received_at
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            HL7Inbox.objects.filter(pk=inbox.pk).update(
                processed_at=inbox.received_at.replace(year=2020),
            )
    # APPLIED 必须有 ACK 且存在成功/忽略映射
    now = inbox.received_at
    base = dict(
        sender=sender, tenant_id="default", message_type="ADT", trigger_event="A08",
        message_version="2.5.1", message_control_id="CTRL-BAD-APPLIED",
        dedupe_key="a" * 64, raw_sha256="b" * 64, raw_payload=b"x",
        encoding="UTF-8", status="APPLIED", ack_code="AA", received_at=now,
        processed_at=now, version=0,
    )
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            HL7Inbox.objects.create(**base)
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            HL7Inbox.objects.create(**{**base, "status": "REJECTED", "ack_code": None})

    # ACK 日志与已 APPLIED 的解析结果不可改删
    ack_log = HL7AckLog.objects.filter(inbox=inbox).first()
    assert len(ack_log.response_digest) == 64
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            HL7AckLog.objects.filter(pk=ack_log.pk).update(ack_code="AE")
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            HL7AckLog.objects.filter(pk=ack_log.pk).delete()
    parse_row = HL7ParseResult.objects.get(inbox=inbox)
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            HL7ParseResult.objects.filter(inbox=inbox).update(warnings=["x"])
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            HL7ParseResult.objects.filter(inbox=inbox).delete()
    assert parse_row.parser_version == "hl7v251-1"


@pytest.mark.django_db(transaction=True)
def test_hl7_parse_errors_and_unsupported_messages_rejected():
    ctx = setup_interop("hparse")
    sender = make_sender(ctx, code="HPARSE", fingerprint="fp-hparse")
    bad_ctrl = hl7_msg("ADT^A08", "CTRL-BADCTRL",
                       pid_segments=['PID|1||M1||Na\x01me'])
    parse_bad = _receive(sender, bad_ctrl)
    assert parse_bad["ack_code"] == "AE" and parse_bad["status"] == "QUARANTINED"
    assert parse_bad["error_code"] == "HL7_PARSE_ERROR"
    assert parse_bad["inbox_id"] is not None
    assert not HL7ParseResult.objects.filter(inbox_id=parse_bad["inbox_id"]).exists()

    bad_version = hl7_msg("ADT^A08", "CTRL-V24", version="2.4",
                          pid_segments=[pid_segment(ctx)])
    unsupported = _receive(sender, bad_version)
    assert unsupported["ack_code"] == "AR" and unsupported["status"] == "REJECTED"
    assert unsupported["error_code"] == "HL7_UNSUPPORTED_MESSAGE"
    v24_inbox = HL7Inbox.objects.get(pk=unsupported["inbox_id"])
    assert v24_inbox.message_version == "2.5.1"
    assert HL7ParseResult.objects.filter(inbox=v24_inbox).exists()
    assert not HL7Mapping.objects.filter(inbox=v24_inbox).exists()

    bad_type = hl7_msg("ADT^A03", "CTRL-A03", pid_segments=[pid_segment(ctx)])
    rejected = _receive(sender, bad_type)
    assert rejected["ack_code"] == "AR" and rejected["status"] == "REJECTED"
    assert rejected["error_code"] == "HL7_UNSUPPORTED_MESSAGE"

    limited = make_sender(ctx, code="HLIMIT", fingerprint="fp-hlimit",
                          allowed_message_types=["ORU^R01"])
    not_allowed = _receive(limited, hl7_msg("ADT^A08", "CTRL-NOTALLOWED",
                                            pid_segments=[pid_segment(ctx)]))
    assert not_allowed["ack_code"] == "AR"
    assert not_allowed["error_code"] == "HL7_UNSUPPORTED_MESSAGE"


@pytest.mark.django_db(transaction=True)
def test_hl7_adt_identity_isolation_updates_stale_and_discharge():
    ctx = setup_interop("hadt")
    sender = make_sender(ctx, code="HADT", fingerprint="fp-hadt")
    before_patients = Patient.objects.count()

    # 未知外部标识：隔离，不自动建档
    unknown = _receive(sender, hl7_msg(
        "ADT^A08", "CTRL-HADT-UNK",
        pid_segments=['PID|1||NO-SUCH-MRN||未知^患者||19900101|M'],
    ))
    assert unknown["ack_code"] == "AE" and unknown["status"] == "QUARANTINED"
    assert unknown["error_code"] == "HL7_IDENTITY_UNKNOWN"
    assert unknown["quarantine_reason"]
    assert Patient.objects.count() == before_patients
    assert HL7Mapping.objects.filter(inbox_id=unknown["inbox_id"],
                                     outcome="QUARANTINED").exists()

    # 仅姓名/生日相似，无 PID-3 标识：不得按姓名认人
    name_only = _receive(sender, hl7_msg(
        "ADT^A08", "CTRL-HADT-NAME",
        pid_segments=[f"PID|1|||{Patient.objects.get(pk=ctx['patient_id']).name}||19900101|M"],
    ))
    assert name_only["status"] == "QUARANTINED"
    assert name_only["error_code"] == "HL7_IDENTITY_UNKNOWN"
    assert Patient.objects.count() == before_patients

    # 多候选标识：隔离
    register_patient(ctx["admin"], "AMBIG-PASS-1", "候选二", "ED")
    ambiguous_pid = f"PID|1||{ctx['mrn']}^^^ISS^MR~AMBIG-PASS-1^^^CN^PASSPORT||患者^测试||19900101|M"
    ambiguous = _receive(sender, hl7_msg("ADT^A08", "CTRL-HADT-AMB",
                                         pid_segments=[ambiguous_pid]))
    assert ambiguous["status"] == "QUARANTINED"
    assert ambiguous["error_code"] == "HL7_IDENTITY_UNKNOWN"
    assert Patient.objects.count() == before_patients + 1

    # A08 更新患者信息
    updated = _receive(sender, hl7_msg(
        "ADT^A08", "CTRL-HADT-A08",
        pid_segments=['PID|1||%s^^^ISS^MR||更新^姓名||19920203|F' % ctx["mrn"],
                      "PV1|1|O|ED"],
        timestamp="20260102120000",
    ))
    assert updated["ack_code"] == "AA" and updated["status"] == "APPLIED"
    patient = Patient.objects.get(pk=ctx["patient_id"])
    assert patient.name == "更新姓名" and patient.sex == "F"
    assert str(patient.birth_date) == "1992-02-03"
    m = HL7Mapping.objects.filter(inbox_id=updated["inbox_id"], resource_type="ADT_EVENT").first()
    assert m is not None and m.outcome == "APPLIED"

    # 旧时序 A08 不覆盖新状态
    stale = _receive(sender, hl7_msg(
        "ADT^A08", "CTRL-HADT-STALE",
        pid_segments=['PID|1||%s^^^ISS^MR||旧名^旧姓||19800101|M' % ctx["mrn"]],
        timestamp="20260101120000",
    ))
    assert stale["ack_code"] == "AA" and stale["status"] == "APPLIED"
    assert stale["stale"] is True and stale["error_code"] == "HL7_STALE_OR_OUT_OF_ORDER"
    patient.refresh_from_db()
    assert patient.name == "更新姓名"
    stale_map = HL7Mapping.objects.filter(inbox_id=stale["inbox_id"],
                                          resource_type="ADT_EVENT").first()
    assert stale_map.outcome == "IGNORED"
    assert stale_map.reason_code == "HL7_STALE_OR_OUT_OF_ORDER"

    # A02 关闭就诊；重复 A02 为过期消息
    pv1 = "|".join(["PV1", "1", "O", "ED"] + [""] * 15 + [ctx["encounter_id"]])
    discharged = _receive(sender, hl7_msg(
        "ADT^A02", "CTRL-HADT-A02",
        pid_segments=[f"PID|1||{ctx['mrn']}^^^ISS^MR||更新^姓名||19920203|F", pv1],
        timestamp="20260102130000",
    ))
    assert discharged["ack_code"] == "AA" and discharged["status"] == "APPLIED"
    assert Encounter.objects.get(pk=ctx["encounter_id"]).status == "CLOSED"
    repeated = _receive(sender, hl7_msg(
        "ADT^A02", "CTRL-HADT-A02-2",
        pid_segments=[f"PID|1||{ctx['mrn']}^^^ISS^MR||更新^姓名||19920203|F", pv1],
        timestamp="20260102140000",
    ))
    assert repeated["status"] == "APPLIED" and repeated["stale"] is True
    assert repeated["error_code"] == "HL7_STALE_OR_OUT_OF_ORDER"

    # A01 为新患者创建住院就诊，A04 按门诊流程建档
    fresh = register_patient(ctx["admin"], "ADT-A01-NEW", "新入院", "ED")
    a01 = _receive(sender, hl7_msg(
        "ADT^A01", "CTRL-HADT-A01",
        pid_segments=[f"PID|1||{fresh['mrn']}^^^ISS^MR||新入院^患者||19900101|M",
                      "PV1|1|I|ED"],
        timestamp="20260103090000",
    ))
    assert a01["status"] == "APPLIED" and a01["ack_code"] == "AA"
    enc01 = Encounter.objects.filter(patient_id=fresh["patient_id"]).first()
    assert enc01 is not None and enc01.mode == "INPATIENT"
    fresh2 = register_patient(ctx["admin"], "ADT-A04-NEW", "新门诊", "ED")
    a04 = _receive(sender, hl7_msg(
        "ADT^A04", "CTRL-HADT-A04",
        pid_segments=[f"PID|1||{fresh2['mrn']}^^^ISS^MR||新门诊^患者||19900101|F",
                      "PV1|1|O|ED"],
        timestamp="20260103091000",
    ))
    assert a04["status"] == "APPLIED" and a04["ack_code"] == "AA"
    enc04 = Encounter.objects.filter(patient_id=fresh2["patient_id"]).first()
    assert enc04 is not None and enc04.mode == "OUTPATIENT"
    assert pr.get_patient_encounter_ref(fresh2["patient_id"])["count"] >= 1


@pytest.mark.django_db(transaction=True)
def test_hl7_http_ingest_requires_trusted_identity_and_rejects_replay(settings):
    import time
    from rest_framework.test import APIClient

    ctx = setup_interop("hhttp")
    sender = make_sender(ctx, code="HHTTP", fingerprint="fp-http-01")
    sender.shared_secret = "hl7-shared-secret"
    sender.save(update_fields=["shared_secret"])
    raw = hl7_msg("ADT^A08", "CTRL-HHTTP-1", pid_segments=[pid_segment(ctx)])
    client = APIClient()

    # 匿名请求体自报 sender_code/cert 一律拒绝
    forged = client.post(
        "/api/v3/hl7/messages",
        {"raw": raw, "sender_code": "HHTTP", "cert_fingerprint": sender.cert_fingerprint},
        format="json",
    )
    assert forged.status_code == 401
    assert forged.json()["error_code"] == "HL7_AUTH_REQUIRED"

    # 非可信代理伪造证书头被拒绝
    untrusted = client.post(
        "/api/v3/hl7/messages", {"raw": raw}, format="json",
        HTTP_X_CLIENT_CERT_VERIFIED="SUCCESS",
        HTTP_X_CLIENT_CERT_FINGERPRINT=sender.cert_fingerprint,
        REMOTE_ADDR="203.0.113.77",
    )
    assert untrusted.status_code == 401

    # 可信代理注入已验签客户端证书身份可入站
    trusted = client.post(
        "/api/v3/hl7/messages",
        {"raw": hl7_msg("ADT^A08", "CTRL-HHTTP-2", pid_segments=[pid_segment(ctx)])},
        format="json",
        HTTP_X_CLIENT_CERT_VERIFIED="SUCCESS",
        HTTP_X_CLIENT_CERT_FINGERPRINT=sender.cert_fingerprint,
        REMOTE_ADDR="127.0.0.1",
    )
    assert trusted.status_code == 200 and trusted.json()["ack_code"] == "AA"

    # HMAC 签名凭据放行且防重放
    moment = int(time.time())
    signed_raw = hl7_msg("ADT^A08", "CTRL-HHTTP-3", pid_segments=[pid_segment(ctx)])
    signature = sign_hl7_payload(sender.shared_secret, moment, signed_raw.encode("utf-8"))
    headers = {
        "HTTP_X_HL7_SIGNATURE": signature,
        "HTTP_X_HL7_TIMESTAMP": str(moment),
        "HTTP_X_HL7_SENDER_CODE": "HHTTP",
        "REMOTE_ADDR": "203.0.113.77",
    }
    ok = client.post("/api/v3/hl7/messages", {"raw": signed_raw}, format="json", **headers)
    assert ok.status_code == 200 and ok.json()["ack_code"] == "AA"
    replay = client.post("/api/v3/hl7/messages", {"raw": signed_raw}, format="json", **headers)
    assert replay.status_code == 403
    assert replay.json()["error_code"] == "HL7_SENDER_UNTRUSTED"


@pytest.mark.django_db(transaction=True)
def test_hl7_hmac_accepted_when_optional_mtls_reports_none():
    import time
    from rest_framework.test import APIClient

    ctx = setup_interop("hnone")
    sender = make_sender(ctx, code="HNONE", fingerprint="fp-hnone-01")
    sender.shared_secret = "hl7-hnone-secret"
    sender.save(update_fields=["shared_secret"])
    client = APIClient()
    moment = int(time.time())
    raw = hl7_msg("ADT^A08", "CTRL-HNONE-1", pid_segments=[pid_segment(ctx)])
    signature = sign_hl7_payload(sender.shared_secret, moment, raw.encode("utf-8"))
    headers = {
        "HTTP_X_CLIENT_CERT_VERIFIED": "NONE",
        "HTTP_X_CLIENT_CERT_FINGERPRINT": "",
        "HTTP_X_CLIENT_CERT_DN": "",
        "REMOTE_ADDR": "127.0.0.1",
        "HTTP_X_HL7_SIGNATURE": signature,
        "HTTP_X_HL7_TIMESTAMP": str(moment),
        "HTTP_X_HL7_SENDER_CODE": "HNONE",
    }
    ok = client.post("/api/v3/hl7/messages", {"raw": raw}, format="json", **headers)
    assert ok.status_code == 200 and ok.json()["ack_code"] == "AA"

    # 无可信证书且无合法 HMAC 仍被后端拒绝
    anonymous = client.post(
        "/api/v3/hl7/messages", {"raw": raw}, format="json",
        HTTP_X_CLIENT_CERT_VERIFIED="NONE", REMOTE_ADDR="127.0.0.1",
    )
    assert anonymous.status_code == 401
    assert anonymous.json()["error_code"] == "HL7_AUTH_REQUIRED"
