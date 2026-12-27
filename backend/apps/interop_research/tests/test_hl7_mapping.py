"""HL7 ORM/ORU 映射、重试退避、隔离复核与管理面测试。"""

from __future__ import annotations

import pytest

from apps.diagnostics import facade as diagnostics
from apps.diagnostics.tests.helpers import key, make_user, register_patient
from apps.interop_research import facade
from apps.interop_research.models import (
    HL7Inbox, HL7Mapping, HL7ParseResult,
)
from apps.interop_research.services import hl7_oru, hl7_service
from apps.orders_med import facade as orders
from apps.diagnostics.models import LabReport
from dawn_his.exceptions import DomainError

from .helpers import (
    hl7_msg, make_received, make_sender, pid_segment, setup_interop,
)


def _receive(sender, raw, **kwargs):
    return facade.hl7_receive(
        raw, cert_fingerprint=sender.cert_fingerprint, remote_addr="127.0.0.1", **kwargs,
    )


def _oru_raw(control, mrn, barcode, value, timestamp, *, with_obr=True):
    segments = [f"PID|1||{mrn}^^^ISS^MR||患者^测试||19900101|M"]
    if with_obr:
        segments.append(f"OBR|1||{barcode}||K^钾|")
        segments.append(f"SPM|1|{barcode}")
    segments.append(f"OBX|1|NM|K^钾||{value}|mmol/L|3.5-5.1|N|||F|||{timestamp}")
    return hl7_msg("ORU^R01", control, pid_segments=segments, timestamp=timestamp)


@pytest.mark.django_db(transaction=True)
def test_hl7_orm_order_creation_duplicate_and_invalid_mappings():
    ctx = setup_interop("horm")
    sender = make_sender(ctx, code="HORM", fingerprint="fp-horm")
    drug = ctx["drug_code"]
    created = _receive(sender, hl7_msg(
        "ORM^O01", "CTRL-ORM-1", pid_segments=[pid_segment(ctx)],
        extra_segments=["ORC|NW|ORM-ORD-001", f"RXO|{drug}^^^|5||mg|PO|QD"],
    ))
    assert created["status"] == "APPLIED" and created["ack_code"] == "AA"
    order_map = HL7Mapping.objects.filter(inbox_id=created["inbox_id"],
                                          resource_type="ORDER").first()
    assert order_map is not None and order_map.outcome == "APPLIED"
    assert order_map.target_module == "orders_med" and order_map.target_id is not None
    order = orders.get_order_by_external_no("ORM-ORD-001")
    assert order is not None and order["patient_id"] == ctx["patient_id"]
    assert order["drug_code"] == drug and float(order["dose"]) == 5.0
    assert order["status"] == "ACTIVE"

    # 新控制号但同业务键：目标模块幂等返回已存在，映射 IGNORED
    duplicate = _receive(sender, hl7_msg(
        "ORM^O01", "CTRL-ORM-DUP", pid_segments=[pid_segment(ctx)],
        extra_segments=["ORC|NW|ORM-ORD-001", f"RXO|{drug}^^^|5||mg|PO|QD"],
    ))
    assert duplicate["status"] == "APPLIED" and duplicate["ack_code"] == "AA"
    assert duplicate["duplicate"] is True and duplicate["error_code"] == "HL7_DUPLICATE"
    dup_map = HL7Mapping.objects.filter(inbox_id=duplicate["inbox_id"],
                                        resource_type="ORDER").first()
    assert dup_map.outcome == "IGNORED" and dup_map.reason_code == "HL7_DUPLICATE"
    assert orders.search_orders_dto(order_no="ORM-ORD-001")["count"] == 1

    # 缺少药品代码
    no_drug = _receive(sender, hl7_msg(
        "ORM^O01", "CTRL-ORM-NODRUG", pid_segments=[pid_segment(ctx)],
        extra_segments=["ORC|NW|ORM-BAD-NODRUG"],
    ))
    assert no_drug["status"] == "QUARANTINED" and no_drug["ack_code"] == "AE"
    assert no_drug["error_code"] == "HL7_MAPPING_INVALID"

    # 缺少医嘱号
    no_no = _receive(sender, hl7_msg(
        "ORM^O01", "CTRL-ORM-NONO", pid_segments=[pid_segment(ctx)],
        extra_segments=["ORC|NW", f"RXO|{drug}^^^|5||mg|PO|QD"],
    ))
    assert no_no["status"] == "QUARANTINED"
    assert no_no["error_code"] == "HL7_MAPPING_INVALID"

    # 患者无就诊：隔离
    fresh = register_patient(ctx["admin"], "ORM-NOENC", "无就诊", "ED")
    no_enc = _receive(sender, hl7_msg(
        "ORM^O01", "CTRL-ORM-NOENC", pid_segments=[f"PID|1||{fresh['mrn']}^^^ISS^MR||无就诊"],
        extra_segments=["ORC|NW|ORM-BAD-NOENC", f"RXO|{drug}^^^|5||mg|PO|QD"],
    ))
    assert no_enc["status"] == "QUARANTINED"
    assert no_enc["error_code"] == "HL7_MAPPING_INVALID"
    assert not HL7Mapping.objects.filter(inbox_id=no_enc["inbox_id"],
                                         outcome="APPLIED").exists()


@pytest.mark.django_db(transaction=True)
def test_hl7_oru_lab_pacs_duplicate_stale_mismatch_and_stopped_late():
    ctx = setup_interop("horu")
    sender = make_sender(ctx, code="HORU", fingerprint="fp-horu")
    spec = make_received(ctx)
    barcode = spec["barcode"]

    first = _receive(sender, _oru_raw("CTRL-ORU-1", ctx["mrn"], barcode, "4.5",
                                      "20260101120000"))
    assert first["status"] == "APPLIED" and first["ack_code"] == "AA"
    assert first["error_code"] is None and first["channel"] == "LIS"
    report_id = first["report_id"]
    report = diagnostics.get_report_ref(report_id)
    assert report is not None and report["patient_id"] == ctx["patient_id"]
    assert report["status"] == "DRAFT"
    lab_map = HL7Mapping.objects.filter(inbox_id=first["inbox_id"],
                                        resource_type="LAB_REPORT").first()
    assert lab_map.outcome == "APPLIED" and str(lab_map.target_id) == report_id
    assert len(lab_map.request_digest) == 64

    # 跨 Inbox 同业务内容重复：IGNORED 且不重复落报告
    duplicate = _receive(sender, _oru_raw("CTRL-ORU-DUP", ctx["mrn"], barcode, "4.5",
                                          "20260101120000"))
    assert duplicate["status"] == "APPLIED" and duplicate["ack_code"] == "AA"
    assert duplicate["duplicate"] is True and duplicate["error_code"] == "HL7_DUPLICATE"
    assert duplicate["report_id"] == report_id
    dup_map = HL7Mapping.objects.filter(inbox_id=duplicate["inbox_id"],
                                        resource_type="LAB_REPORT").first()
    assert dup_map.outcome == "IGNORED" and dup_map.reason_code == "HL7_DUPLICATE"
    assert LabReport.objects.filter(specimen_id=spec["specimen_id"]).count() == 1

    # 旧时序结果：IGNORED，不覆盖新报告
    stale = _receive(sender, _oru_raw("CTRL-ORU-STALE", ctx["mrn"], barcode, "7.0",
                                      "20260101110000"))
    assert stale["status"] == "APPLIED" and stale["ack_code"] == "AA"
    assert stale["stale"] is True and stale["error_code"] == "HL7_STALE_OR_OUT_OF_ORDER"
    stale_map = HL7Mapping.objects.filter(inbox_id=stale["inbox_id"],
                                          resource_type="LAB_REPORT").first()
    assert stale_map.outcome == "IGNORED"
    assert LabReport.objects.filter(specimen_id=spec["specimen_id"]).count() == 1

    # 患者不匹配：隔离
    other = register_patient(ctx["admin"], "ORU-OTHER", "他人", "ED")
    mismatch = _receive(sender, _oru_raw("CTRL-ORU-MIS", other["mrn"], barcode, "4.6",
                                         "20260102120000"))
    assert mismatch["status"] == "QUARANTINED" and mismatch["ack_code"] == "AE"
    assert mismatch["error_code"] == "HL7_PATIENT_MISMATCH"
    mis_map = HL7Mapping.objects.filter(inbox_id=mismatch["inbox_id"],
                                        resource_type="LAB_REPORT").first()
    assert mis_map.outcome == "QUARANTINED"
    assert mis_map.reason_code == "HL7_PATIENT_MISMATCH"

    # 缺少 OBR：映射非法隔离
    no_obr = _receive(sender, _oru_raw("CTRL-ORU-NOOBR", ctx["mrn"], barcode, "4.7",
                                       "20260102130000", with_obr=False))
    assert no_obr["status"] == "QUARANTINED"
    assert no_obr["error_code"] == "HL7_MAPPING_INVALID"

    # PACS 影像通道
    pacs = _receive(sender, _oru_raw("CTRL-ORU-PACS", ctx["mrn"], barcode, "4.8",
                                     "20260103120000"), channel="PACS")
    assert pacs["status"] == "APPLIED" and pacs["ack_code"] == "AA"
    assert pacs["channel"] == "PACS"
    pacs_map = HL7Mapping.objects.filter(inbox_id=pacs["inbox_id"],
                                         resource_type="IMAGING_REPORT").first()
    assert pacs_map is not None and pacs_map.outcome == "APPLIED"
    img_report = diagnostics.get_report_ref(pacs["report_id"], "imaging")
    assert img_report is not None and img_report["report_type"] == "imaging"

    # 停嘱后迟到结果：保留报告并标记，不恢复医嘱
    ctx2 = setup_interop("hlate")
    sender2 = make_sender(ctx2, code="HLATE", fingerprint="fp-hlate")
    spec2 = make_received(ctx2)
    orders.discontinue_order(
        ctx2["order_id"], reason_code="CLINICAL_CHANGE",
        expected_version=ctx2["order"]["version"], actor=ctx2["doc"],
        idempotency_key=key("hlate-disc"),
    )
    late = _receive(sender2, _oru_raw("CTRL-LATE-1", ctx2["mrn"], spec2["barcode"],
                                      "5.5", "20260101120000"))
    assert late["status"] == "APPLIED" and late["ack_code"] == "AA"
    assert late["late_after_stop"] is True
    assert late["error_code"] == "HL7_STOPPED_ORDER_LATE"
    late_map = HL7Mapping.objects.filter(inbox_id=late["inbox_id"],
                                         resource_type="LAB_REPORT").first()
    assert late_map.outcome == "APPLIED"
    assert late_map.reason_code == "HL7_STOPPED_ORDER_LATE"
    assert orders.get_order_ref(ctx2["order_id"])["status"] == "DISCONTINUED"
    late_report = diagnostics.get_report_ref(late["report_id"])
    assert late_report is not None and late_report["status"] == "LATE_AFTER_STOP"


@pytest.mark.django_db(transaction=True)
def test_hl7_retry_backoff_exhaustion_quarantine_review_and_admin(settings, monkeypatch):
    ctx = setup_interop("hretry")
    sender = make_sender(ctx, code="HRETRY", fingerprint="fp-hretry")
    spec = make_received(ctx)
    raw = _oru_raw("CTRL-RETRY-1", ctx["mrn"], spec["barcode"], "4.5", "20260101120000")

    old_limit = settings.HL7_RATE_LIMIT_PER_MINUTE
    old_max = settings.HL7_MAX_ATTEMPTS
    old_base = settings.HL7_RETRY_BASE_SECONDS
    settings.HL7_MAX_ATTEMPTS = 2
    settings.HL7_RETRY_BASE_SECONDS = 30
    hl7_service._RATE_BUCKETS.clear()
    original_ingest = hl7_oru.diagnostics.ingest_hl7_result

    def boom(*args, **kwargs):
        raise DomainError("DIAG_DEPENDENCY_DOWN", "诊断门面不可用", 503)

    monkeypatch.setattr(hl7_oru.diagnostics, "ingest_hl7_result", boom)
    try:
        first = _receive(sender, raw)
        assert first["status"] == "FAILED" and first["ack_code"] == "AE"
        assert first["error_code"] == "HL7_DEPENDENCY_UNAVAILABLE"
        assert first["retryable"] is True
        inbox_id = first["inbox_id"]
        inbox = HL7Inbox.objects.get(pk=inbox_id)
        assert inbox.attempts == 1 and inbox.next_attempt_at is not None
        assert inbox.processed_at >= inbox.received_at
        fail_map = HL7Mapping.objects.filter(inbox=inbox, resource_type="LAB_REPORT").first()
        assert fail_map.outcome == "FAILED"

        # 退避期内 force=False 不执行
        backoff = facade.hl7_retry(inbox_id, force=False, actor=ctx["tech"])
        assert backoff["error_code"] == "HL7_RETRY_BACKOFF"
        assert backoff["status"] == "FAILED"
        inbox.refresh_from_db()
        assert inbox.attempts == 1

        # 强制重试达上限：隔离并记录耗尽
        exhausted = facade.hl7_retry(inbox_id, force=True, actor=ctx["tech"])
        assert exhausted["status"] == "QUARANTINED" and exhausted["ack_code"] == "AE"
        assert exhausted["error_code"] == "HL7_RETRY_EXHAUSTED"
        assert exhausted["retryable"] is False
        inbox.refresh_from_db()
        assert inbox.attempts == 2 and inbox.next_attempt_at is None
        assert inbox.quarantine_reason == "HL7_RETRY_EXHAUSTED"
        fail_map.refresh_from_db()
        assert fail_map.outcome == "QUARANTINED"
        assert fail_map.reason_code == "HL7_RETRY_EXHAUSTED"

        # 隔离后普通重试不直接执行，需人工复核
        blocked = facade.hl7_retry(inbox_id, force=True, actor=ctx["tech"])
        assert blocked["status"] == "QUARANTINED"
        assert blocked["error_code"] == "HL7_RETRY_EXHAUSTED"
        assert HL7AckLog_count(inbox_id) >= 2

        # 依赖恢复后人工重放成功
        monkeypatch.setattr(hl7_oru.diagnostics, "ingest_hl7_result", original_ingest)
        replayed = facade.hl7_review_quarantine(
            inbox_id, decision="REPLAY", actor=ctx["auditor"], note="依赖恢复",
        )
        assert replayed["status"] == "APPLIED" and replayed["ack_code"] == "AA"
        assert replayed["ok"] is True
        inbox.refresh_from_db()
        assert inbox.attempts == 3 and inbox.quarantine_reason is None
        assert HL7ParseResult.objects.filter(inbox=inbox).exists()
    finally:
        monkeypatch.setattr(hl7_oru.diagnostics, "ingest_hl7_result", original_ingest)
        settings.HL7_RATE_LIMIT_PER_MINUTE = old_limit
        settings.HL7_MAX_ATTEMPTS = old_max
        settings.HL7_RETRY_BASE_SECONDS = old_base
        hl7_service._RATE_BUCKETS.clear()

    # 权限：原始报文读取与状态查询
    front = make_user("hretry_front", "front_desk", ctx["ed"])
    with pytest.raises(DomainError) as exc:
        facade.hl7_get_raw(inbox_id, actor=ctx["researcher"])
    assert exc.value.code == "HL7_RAW_FORBIDDEN" and exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.hl7_get_raw(inbox_id, actor=ctx["tech"])
    assert exc.value.code == "HL7_RAW_FORBIDDEN" and exc.value.status_code == 403
    raw_dto = facade.hl7_get_raw(inbox_id, actor=ctx["auditor"], reason="复核")
    assert raw_dto["raw_bytes"] == raw.encode()
    assert len(raw_dto["raw_sha256"]) == 64
    assert raw_dto["raw_text"].startswith("MSH|")
    with pytest.raises(DomainError) as exc:
        facade.hl7_get_raw("00000000-0000-0000-0000-000000000000", actor=ctx["auditor"])
    assert exc.value.code == "HL7_NOT_FOUND_404" and exc.value.status_code == 404
    with pytest.raises(DomainError) as exc:
        facade.hl7_status(actor=front)
    assert exc.value.code == "HL7_FORBIDDEN" and exc.value.status_code == 403
    status = facade.hl7_status(inbox_id, actor=ctx["tech"])
    assert status["status"] == "APPLIED" and status["message_version"] == "2.5.1"
    assert status["ack_logs"] and len(status["ack_logs"][0]["response_digest"]) == 64
    listing = facade.hl7_status(status="APPLIED", actor=ctx["auditor"], limit=10)
    assert listing["count"] >= 1 and listing["items"]

    # 人工复核：权限、重放修正、拒绝终态
    q_replay = _receive(sender, hl7_msg(
        "ADT^A08", "CTRL-REV-REPLAY",
        pid_segments=["PID|1||UNKNOWN-REV-1||复核^重放||19900101|M"],
    ))
    assert q_replay["status"] == "QUARANTINED"
    with pytest.raises(DomainError) as exc:
        facade.hl7_review_quarantine(q_replay["inbox_id"], actor=ctx["researcher"])
    assert exc.value.code == "HL7_FORBIDDEN" and exc.value.status_code == 403
    fixed = facade.hl7_review_quarantine(
        q_replay["inbox_id"], decision="REPLAY", actor=ctx["auditor"],
        overrides={"patient_id": ctx["patient_id"]},
    )
    assert fixed["status"] == "APPLIED" and fixed["ack_code"] == "AA"
    with pytest.raises(DomainError) as exc:
        facade.hl7_review_quarantine(q_replay["inbox_id"], actor=ctx["auditor"])
    assert exc.value.code == "HL7_STATE_INVALID" and exc.value.status_code == 409

    q_reject = _receive(sender, hl7_msg(
        "ADT^A08", "CTRL-REV-REJECT",
        pid_segments=["PID|1||UNKNOWN-REV-2||复核^拒绝||19900101|M"],
    ))
    assert q_reject["status"] == "QUARANTINED"
    rejected = facade.hl7_review_quarantine(
        q_reject["inbox_id"], decision="REJECT", actor=ctx["auditor"], note="身份无法确认",
    )
    assert rejected["status"] == "REJECTED"
    assert rejected["error_code"] == "HL7_QUARANTINE_REJECTED"
    assert HL7Inbox.objects.get(pk=q_reject["inbox_id"]).status == "REJECTED"

    # ACK 查询与权限
    ack = facade.hl7_ack(inbox_id)
    assert "MSA|AA|" in ack and "|CTRL-RETRY-1|" in ack
    raw_ack = facade.hl7_ack(raw=_oru_raw("CTRL-ACK-RAW", ctx["mrn"], spec["barcode"], "1",
                                          "20260101120000"))
    assert "MSA|AA|CTRL-ACK-RAW|" in raw_ack
    with pytest.raises(DomainError) as exc:
        facade.hl7_ack()
    assert exc.value.code == "HL7_PARSE_ERROR" and exc.value.status_code == 422
    with pytest.raises(DomainError) as exc:
        facade.hl7_retry(inbox_id, actor=front)
    assert exc.value.code == "HL7_FORBIDDEN" and exc.value.status_code == 403


def HL7AckLog_count(inbox_id):
    from apps.interop_research.models import HL7AckLog

    return HL7AckLog.objects.filter(inbox_id=inbox_id).count()
