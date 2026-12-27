"""LIS/PACS 认证、去重、空结果、三元组隔离与双通道在途停嘱测试。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from apps.diagnostics import facade
from apps.diagnostics.models import (
    ExternalMessage, ExternalQuarantine, ImagingReport, LabReport,
)
from apps.kernel.models import OutboxEvent
from apps.orders_med import facade as orders
from .helpers import (
    key, make_received, register_sender, setup_diag, signed_payload, ts,
)


def _lis_payload(ctx, barcode, msg_no, result_json=None):
    return {
        "msg_no": msg_no, "msg_type": "LAB_RESULT", "order_no": ctx["order_no"],
        "patient_no": ctx["mrn"], "specimen_barcode": barcode,
        "result_json": result_json or {"items": [{"item_code": "K", "value": "4.5"}]},
        "stop_version": 0,
    }


def _pacs_payload(ctx, accession, msg_no, report_json=None):
    return {
        "msg_no": msg_no, "msg_type": "IMAGING_RESULT", "order_no": ctx["order_no"],
        "patient_no": ctx["mrn"], "accession_no": accession,
        "report_json": report_json or {"findings": "甲状腺结节", "impression": "随访"},
        "stop_version": 0,
    }


def _send(payload, sender_code, secret, **kwargs):
    signature, timestamp = signed_payload(secret, payload, ts())
    return facade.ingest_external_message(
        payload, sender_code=sender_code, signature=signature,
        timestamp=timestamp, **kwargs,
    )


@pytest.mark.django_db(transaction=True)
def test_external_auth_dedup_empty_and_triple_identity_quarantine():
    ctx = setup_diag("ext")
    spec = make_received(ctx)
    code = f"LIS-{uuid4().hex[:6]}"
    secret = "lis-secret"
    register_sender(code, "LIS", secret, actor=ctx["admin"])

    # 未登记发送方 403 / 签名失败 401 / 过期时间戳 401
    payload = _lis_payload(ctx, spec["barcode"], f"M-{uuid4().hex[:6]}")
    with pytest.raises(facade.DomainError) as exc:
        _send(payload, "UNKNOWN-SENDER", secret)
    assert exc.value.code == "EXT_SENDER_UNKNOWN" and exc.value.status_code == 403
    sig, timestamp = signed_payload(secret, payload, ts())
    with pytest.raises(facade.DomainError) as exc:
        facade.ingest_external_message(
            payload, sender_code=code, signature="bad-signature", timestamp=timestamp,
        )
    assert exc.value.code == "EXT_AUTH_FAILED" and exc.value.status_code == 401
    old_sig, old_ts = signed_payload(secret, payload, ts() - 10000)
    with pytest.raises(facade.DomainError) as exc:
        facade.ingest_external_message(
            payload, sender_code=code, signature=old_sig, timestamp=old_ts,
        )
    assert exc.value.code == "EXT_AUTH_FAILED"

    # 合法入站 -> 草稿报告；同 msg_no 幂等重复
    accepted = _send(payload, code, secret)
    assert accepted["outcome"] == "ACCEPTED" and accepted["http_status"] == 200
    report = LabReport.objects.get(pk=accepted["report_id"])
    assert report.status == "DRAFT" and not report.current and report.version == 1
    duplicate = _send(payload, code, secret)
    assert duplicate["outcome"] == "DUPLICATE" and duplicate["original_outcome"] == "ACCEPTED"
    assert duplicate["report_id"] == accepted["report_id"]
    assert ExternalMessage.objects.filter(sender_code=code, msg_no=payload["msg_no"]).count() == 1
    assert LabReport.objects.filter(specimen_id=spec["specimen_id"]).count() == 1

    # 空结果拒绝，写隔离，不生成报告
    empty_msg = f"EMPTY-{uuid4().hex[:6]}"
    empty_payload = _lis_payload(ctx, spec["barcode"], empty_msg, {"items": []})
    with pytest.raises(facade.DomainError) as exc:
        _send(empty_payload, code, secret)
    assert exc.value.code == "EXT_EMPTY_RESULT" and exc.value.status_code == 422
    quarantine = ExternalQuarantine.objects.get(reason_code="EMPTY_RESULT")
    assert quarantine.status == "OPEN"
    assert ExternalMessage.objects.get(
        sender_code=code, msg_no=empty_msg).outcome == "REJECTED_EMPTY"
    assert LabReport.objects.filter(specimen_id=spec["specimen_id"]).count() == 1

    # 错单号/错患者/错条码均隔离并 409
    cases = [
        ({**_lis_payload(ctx, spec["barcode"], f"WO-{uuid4().hex[:5]}"),
          "order_no": "NO-SUCH-ORDER"}, "EXT_ORDER_MISMATCH", "ORDER_MISMATCH"),
        ({**_lis_payload(ctx, spec["barcode"], f"WP-{uuid4().hex[:5]}"),
          "patient_no": "WRONG-MRN"}, "EXT_PATIENT_MISMATCH", "PATIENT_MISMATCH"),
        ({**_lis_payload(ctx, spec["barcode"], f"WB-{uuid4().hex[:5]}"),
          "specimen_barcode": "WRONG-BC"}, "EXT_BARCODE_MISMATCH", "BARCODE_MISMATCH"),
    ]
    for bad_payload, error_code, reason in cases:
        with pytest.raises(facade.DomainError) as exc:
            _send(bad_payload, code, secret)
        assert exc.value.code == error_code and exc.value.status_code == 409
        assert ExternalQuarantine.objects.filter(reason_code=reason).exists()
        assert exc.value.detail.get("quarantine_id")
    assert LabReport.objects.filter(specimen_id=spec["specimen_id"]).count() == 1

    # PACS accession 不匹配隔离；合法 PACS 成功建影像草稿
    pcode = f"PACS-{uuid4().hex[:6]}"
    psecret = "pacs-secret"
    register_sender(pcode, "PACS", psecret, actor=ctx["admin"])
    bad_pacs = _pacs_payload(ctx, "WRONG-ACC", f"P-{uuid4().hex[:5]}")
    with pytest.raises(facade.DomainError) as exc:
        _send(bad_pacs, pcode, psecret)
    assert exc.value.code == "EXT_BARCODE_MISMATCH"
    good_pacs = _pacs_payload(ctx, spec["barcode"], f"P-{uuid4().hex[:5]}")
    pacs_ok = _send(good_pacs, pcode, psecret)
    assert pacs_ok["outcome"] == "ACCEPTED"
    img = ImagingReport.objects.get(pk=pacs_ok["report_id"])
    assert img.status == "DRAFT" and img.accession_no == spec["barcode"]


@pytest.mark.django_db(transaction=True)
def test_lis_late_after_stop_and_pacs_inflight_stop_block_release():
    ctx = setup_diag("stop")
    spec = make_received(ctx)
    code = f"LIS-{uuid4().hex[:6]}"
    secret = "stop-secret"
    register_sender(code, "LIS", secret, actor=ctx["admin"])
    # 先发布一版合法报告
    base = facade.create_lab_report(
        spec["specimen_id"], {"items": [{"item_code": "K", "value": "4.0"}]},
        actor=ctx["tech"], idempotency_key=key("base"),
    )
    facade.verify_lab_report(base["report_id"], expected_version=1, actor=ctx["tech"],
                             idempotency_key=key("base-v"))
    facade.release_lab_report(base["report_id"], expected_version=1, actor=ctx["tech"],
                              idempotency_key=key("base-r"))
    order = orders.discontinue_order(
        ctx["order_id"], reason_code="CLINICAL_CHANGE",
        expected_version=ctx["order"]["version"], actor=ctx["doc"],
        idempotency_key=key("disc"),
    )
    late_payload = _lis_payload(
        ctx, spec["barcode"], f"LATE-{uuid4().hex[:6]}",
        {"items": [{"item_code": "K", "value": "6.9"}]},
    )
    late_payload["stop_version"] = max(0, int(order.get("version", 0)) - 1)
    late_res = _send(late_payload, code, secret)
    assert late_res["outcome"] == "LATE_AFTER_STOP" and late_res["http_status"] == 202
    late = LabReport.objects.get(pk=late_res["report_id"])
    assert late.late_after_stop is True and late.status == "LATE_AFTER_STOP"
    assert late.current is False
    with pytest.raises(facade.DomainError):
        facade.verify_lab_report(late.pk, actor=ctx["tech"], idempotency_key=key("late-v"))
    # 原有效发布版未被迟到结果覆写
    active = LabReport.objects.get(pk=base["report_id"])
    assert active.current is True and active.status == "RELEASED"

    # 在途 PACS 停嘱：StopPropagation 存在即 LATE_AFTER_STOP，不可发布有效影像
    ctx2 = setup_diag("pacs")
    spec2 = make_received(ctx2)
    pcode = f"PACS-{uuid4().hex[:6]}"
    psecret = "pacs-secret"
    register_sender(pcode, "PACS", psecret, actor=ctx2["admin"])
    prop = facade.propagate_stop(
        ctx2["order_id"], stop_version=1, channel="PACS", actor=ctx2["admin"],
        idempotency_key=key("prop"),
    )
    assert prop["PACS"]["status"] == "PENDING"
    pacs_payload = _pacs_payload(ctx2, spec2["barcode"], f"IP-{uuid4().hex[:6]}")
    p_res = _send(pacs_payload, pcode, psecret)
    assert p_res["outcome"] == "LATE_AFTER_STOP" and p_res["http_status"] == 202
    img = ImagingReport.objects.get(pk=p_res["report_id"])
    assert img.late_after_stop is True and img.status == "LATE_AFTER_STOP"
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_imaging_report(img.pk, actor=ctx2["tech"],
                                     idempotency_key=key("img-late-v"))
    assert exc.value.code == "DIAG_ILLEGAL_TRANSITION"


@pytest.mark.django_db(transaction=True)
def test_stop_propagation_receipt_monotonic_and_timeout_never_fakes_ack():
    ctx = setup_diag("prop")
    order = orders.discontinue_order(
        ctx["order_id"], reason_code="CLINICAL_CHANGE",
        expected_version=ctx["order"]["version"], actor=ctx["doc"],
        idempotency_key=key("prop-disc"),
    )
    result = facade.propagate_stop(
        ctx["order_id"], actor=ctx["admin"], idempotency_key=key("prop-call"),
    )
    assert set(result["channels"]) == {"LIS", "PACS"}
    lis = result["LIS"]
    pacs = result["PACS"]
    assert lis["status"] == "PENDING" and pacs["status"] == "PENDING"
    assert lis["outbox_event_id"] and pacs["outbox_event_id"]
    assert OutboxEvent.objects.filter(topic="diagnostics.stop.propagate").count() == 2
    replay = facade.propagate_stop(ctx["order_id"], actor=ctx["admin"], idempotency_key=key())
    assert replay["LIS"]["stop_id"] == lis["stop_id"] and replay["PACS"]["stop_id"] == pacs["stop_id"]

    # 超时/404 保持 PENDING，不伪造 ACKED
    failed = facade.record_stop_failure(
        pacs["stop_id"], error_text="timeout", timeout=True, status_code=504,
        actor=ctx["admin"],
    )
    assert failed["status"] == "PENDING" and failed["attempts"] == 1
    assert failed["status"] != "ACKED"
    failed2 = facade.record_stop_failure(
        None, order_id=ctx["order_id"], channel="PACS", stop_version=pacs["stop_version"],
        error_text="not_found", timeout=True, status_code=404, actor=ctx["admin"],
    )
    assert failed2["status"] == "PENDING" and failed2["attempts"] == 2

    # 回执单调：SENT -> ACKED 后旧回执不回退
    sent = facade.record_stop_receipt(lis["stop_id"], status="SENT", actor=ctx["admin"])
    assert sent["status"] == "SENT"
    acked = facade.record_stop_receipt(
        lis["stop_id"], status="ACKED", ack_no="ACK-LIS-1", actor=ctx["admin"],
    )
    assert acked["status"] == "ACKED" and acked["ack_no"] == "ACK-LIS-1"
    stale = facade.record_stop_receipt(lis["stop_id"], status="SENT", actor=ctx["admin"])
    assert stale["accepted"] is False and stale["reason"] == "STOP_ALREADY_ACKED"
    still = facade.record_stop_failure(lis["stop_id"], error_text="timeout", timeout=True,
                                       actor=ctx["admin"])
    assert still["status"] == "ACKED"

    # 新版本传播后，旧版本回执不覆盖最新状态
    newer_version = int(lis["stop_version"]) + 1
    newer = facade.propagate_stop(
        ctx["order_id"], stop_version=newer_version,
        channel="LIS", actor=ctx["admin"], idempotency_key=key("newer"),
    )
    assert newer["LIS"]["stop_version"] == newer_version
    stale_old_version = facade.record_stop_receipt(
        order_id=ctx["order_id"], channel="LIS", stop_version=lis["stop_version"],
        status="ACKED", ack_no="OLD-ACK", actor=ctx["admin"],
    )
    assert stale_old_version["accepted"] is False and stale_old_version["stale"] is True
    assert stale_old_version["latest_stop_version"] == newer["LIS"]["stop_version"]
    latest_row = facade.list_stop_propagations(
        order_id=ctx["order_id"], channel="LIS",
    )["items"][-1]
    assert latest_row["status"] == "PENDING"
    fresh = facade.record_stop_receipt(
        newer["LIS"]["stop_id"], status="ACKED", ack_no="NEW-ACK", actor=ctx["admin"],
    )
    assert fresh["status"] == "ACKED" and fresh["ack_no"] == "NEW-ACK"
