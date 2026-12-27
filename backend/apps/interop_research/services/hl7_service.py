"""HL7 入站编排：发送方认证、去重落箱、解析、同步映射、ACK 与重试。"""

from __future__ import annotations

import hashlib
import time
from collections import defaultdict, deque
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import IntegrityError, transaction

from dawn_his.exceptions import DomainError

from ..models import HL7Inbox, HL7ParseResult
from .hl7_auth import authenticate_sender, require_auth_error
from .hl7_dto import (
    _ack_text, _audit, _duplicate_result, _peek_header, _record_ack, _result,
    build_ack_string, inbox_dto,
)
from .common import digest_json, digest_text, now_utc, parse_dt, utc_iso, uuid_or_none
from .hl7_mapping import process_message, record_mapping
from .hl7_parser import (
    HL7MessageError, parse_message, validate_supported,
)

_RATE_BUCKETS: dict[str, deque] = defaultdict(deque)
QUARANTINE_CODES = {
    "HL7_IDENTITY_UNKNOWN", "HL7_PATIENT_MISMATCH", "HL7_MAPPING_INVALID",
    "HL7_PARSE_ERROR", "HL7_STOPPED_ORDER_LATE",
}


def _hdr(request, name):
    if request is None:
        return ""
    if isinstance(request, dict):
        return str(request.get(name) or request.get(name.lower()) or
                   request.get("HTTP_" + name.upper().replace("-", "_")) or "")
    meta = getattr(request, "META", None) or {}
    value = meta.get("HTTP_" + name.upper().replace("-", "_"))
    if value:
        return str(value)
    try:
        value = request.headers.get(name)
        return str(value or "")
    except Exception:
        return ""


def _rate_limited(sender):
    limit = int(getattr(settings, "HL7_RATE_LIMIT_PER_MINUTE", 120) or 120)
    bucket = _RATE_BUCKETS[str(sender.pk)]
    now = time.time()
    while bucket and now - bucket[0] > 60:
        bucket.popleft()
    if len(bucket) >= limit:
        return True
    bucket.append(now)
    return False


def _mapping_type_for(message_type):
    if message_type == "ADT":
        return "ADT_EVENT", "patient_resource"
    if message_type == "ORM":
        return "ORDER", "orders_med"
    return "LAB_REPORT", "diagnostics"


def _classify(exc):
    if isinstance(exc, HL7MessageError):
        return exc.code, exc.ack_code, exc.status_hint, exc.message
    if isinstance(exc, DomainError):
        code = str(exc.code)
        status = int(getattr(exc, "status_code", 500) or 500)
        message = str(exc.message)
        if code in QUARANTINE_CODES:
            return code, "AE", "QUARANTINED", message
        if code in ("EMPI_NOT_FOUND_404", "EMPI_MULTIPLE_MATCH_409"):
            return "HL7_IDENTITY_UNKNOWN", "AE", "QUARANTINED", "外部标识无法唯一映射"
        if code == "HL7_DEPENDENCY_UNAVAILABLE" or status >= 500 or code.startswith(
            ("ACCESS_DEPENDENCY", "SERVICE", "DEPENDENCY", "TIMEOUT")
        ):
            return "HL7_DEPENDENCY_UNAVAILABLE", "AE", "FAILED", "目标领域门面暂不可用"
        if 400 <= status < 500:
            return "HL7_MAPPING_INVALID", "AE", "QUARANTINED", message
    return "HL7_DEPENDENCY_UNAVAILABLE", "AE", "FAILED", "目标领域门面暂不可用"


def _retry_delay(attempts):
    base = int(getattr(settings, "HL7_RETRY_BASE_SECONDS", 2) or 2)
    return min(300, base * (2 ** max(0, int(attempts or 1) - 1)))


def _process_inbox(inbox, parsed, sender, *, channel=None, overrides=None):
    header = {"sending_app": parsed.get("sending_app"), "sending_facility": parsed.get("sending_facility")}
    attempts = int(inbox.attempts or 0) + 1
    HL7Inbox.objects.filter(pk=inbox.pk).update(
        status="PROCESSING", attempts=attempts, processed_at=None, next_attempt_at=None,
    )
    inbox.refresh_from_db()
    now = now_utc()
    try:
        summary = process_message(inbox, parsed, sender, channel=channel, overrides=overrides)
    except Exception as exc:
        code, ack_code, status_hint, message = _classify(exc)
        mapping_type, target_module = _mapping_type_for(str(parsed.get("message_type") or ""))
        request_digest = digest_json({"inbox": str(inbox.pk), "error": code,
                                      "control_id": parsed.get("control_id")})
        text = _ack_text(f"{code}: {message}")
        if status_hint == "FAILED":
            max_attempts = int(getattr(settings, "HL7_MAX_ATTEMPTS", 5) or 5)
            exhausted = attempts >= max_attempts
            status = "QUARANTINED" if exhausted else "FAILED"
            reason = "HL7_RETRY_EXHAUSTED" if exhausted else None
            next_at = None if exhausted else now + timedelta(seconds=_retry_delay(attempts))
            processing_ok = False
            outcome = "QUARANTINED" if exhausted else "FAILED"
            record_mapping(inbox, resource_type=mapping_type, business_key=str(parsed.get("control_id"))[:128],
                           outcome=outcome, target_module=target_module,
                           command_id=f"failed:{parsed.get('control_id')}"[:128],
                           request_digest=request_digest, reason_code=reason)
            HL7Inbox.objects.filter(pk=inbox.pk).update(
                status=status, ack_code=ack_code, ack_text=text,
                quarantine_reason=reason, processed_at=now, next_attempt_at=next_at,
            )
            inbox.refresh_from_db()
            ack = _record_ack(inbox, sender, ack_code, text, header, parsed.get("trigger_event") or "")
            _audit("PROCESS_FAILED", sender, "FAILURE", detail={
                "inbox_id": str(inbox.pk), "error_code": code, "attempts": attempts,
            }, resource_id=inbox.pk)
            return _result(inbox, header, ack_code,
                           error_code=reason if exhausted else code,
                           reason_code=reason, ack=ack, ack_text=text,
                           extra={"retryable": not exhausted})
        reason_text = _ack_text(f"{code}: {message}", 500)
        record_mapping(inbox, resource_type=mapping_type, business_key=str(parsed.get("control_id"))[:128],
                       outcome="QUARANTINED", target_module=target_module,
                       command_id=f"quarantine:{parsed.get('control_id')}"[:128],
                       request_digest=request_digest, reason_code=code)
        HL7Inbox.objects.filter(pk=inbox.pk).update(
            status="QUARANTINED", ack_code=ack_code, ack_text=text,
            quarantine_reason=reason_text, processed_at=now, next_attempt_at=None,
        )
        inbox.refresh_from_db()
        ack = _record_ack(inbox, sender, ack_code, text, header, parsed.get("trigger_event") or "")
        _audit("QUARANTINED", sender, "DENIED", detail={
            "inbox_id": str(inbox.pk), "error_code": code,
        }, resource_id=inbox.pk)
        return _result(inbox, header, ack_code, error_code=code, reason_code=code,
                       ack=ack, ack_text=text)
    ack_text = "OK"
    HL7Inbox.objects.filter(pk=inbox.pk).update(
        status="APPLIED", ack_code="AA", ack_text=ack_text,
        quarantine_reason=None, business_key=summary.get("business_key") or "",
        processed_at=now, next_attempt_at=None,
    )
    inbox.refresh_from_db()
    ack = _record_ack(inbox, sender, "AA", ack_text, header, parsed.get("trigger_event") or "")
    audit_result = "SUCCESS" if not summary.get("stale") else "FILTERED"
    _audit("PROCESSED", sender, audit_result, detail={
        "inbox_id": str(inbox.pk), "business_key": inbox.business_key,
        "late_after_stop": bool(summary.get("late_after_stop")),
        "stale": bool(summary.get("stale")),
    }, resource_id=inbox.pk)
    extra = dict(summary.get("extra") or {})
    return _result(inbox, header, "AA", error_code=summary.get("error_code"),
                   reason_code=summary.get("error_code"), ack=ack, ack_text=ack_text,
                   duplicate=bool(summary.get("duplicate")), stale=bool(summary.get("stale")),
                   late=bool(summary.get("late_after_stop")), extra=extra)


def _receive_times(received_at):
    if received_at in (None, ""):
        return now_utc()
    parsed = parse_dt(received_at)
    return parsed or now_utc()


def hl7_receive(raw=None, **kwargs):
    raw_value = raw
    for key in ("raw_bytes", "payload", "message", "raw_message", "body"):
        if raw_value is None and kwargs.get(key) is not None:
            raw_value = kwargs.get(key)
    request = kwargs.get("request")
    try:
        if raw_value is None:
            raise HL7MessageError("HL7_PARSE_ERROR", "缺少报文内容")
        if isinstance(raw_value, str):
            raw_bytes = raw_value.encode("utf-8")
        elif isinstance(raw_value, (bytes, bytearray, memoryview)):
            raw_bytes = bytes(raw_value)
        else:
            raise HL7MessageError("HL7_PARSE_ERROR", "报文类型非法")
        received = _receive_times(kwargs.get("received_at"))
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
        auth_ctx = kwargs.get("auth_context") if isinstance(kwargs.get("auth_context"), dict) else {}
        if auth_ctx.get("auth_error"):
            require_auth_error(auth_ctx)
        cert = (kwargs.get("cert_fingerprint") or kwargs.get("sender_cert") or
                auth_ctx.get("cert_fingerprint"))
        remote = (kwargs.get("remote_addr") or kwargs.get("remote_ip") or kwargs.get("sender_ip") or
                  auth_ctx.get("remote_addr") or
                  (request.META.get("REMOTE_ADDR") if request is not None and hasattr(request, "META") else "") or "")
        tenant = kwargs.get("tenant_id") or kwargs.get("tenant") or _hdr(request, "X-Tenant-Id") or None
        hmac_ctx = {k: (kwargs.get(k) if kwargs.get(k) is not None else auth_ctx.get(k)) for k in (
            "hmac_signature", "hmac_timestamp", "hmac_sender_code", "hmac_raw", "hmac_key_id",
        )}
        try:
            sender = authenticate_sender(
                cert, sender_id=kwargs.get("sender_id"), sender_code=kwargs.get("sender_code"),
                tenant_id=tenant, remote_addr=remote or None, **hmac_ctx,
            )
        except HL7MessageError as exc:
            header = _peek_header(raw_bytes)
            ack, _ = build_ack_string(None, header, exc.ack_code,
                                      header.get("message_control_id") or "", exc.code,
                                      trigger=header.get("trigger_event") or "")
            _audit("REJECTED", None, "DENIED", detail={"error_code": exc.code})
            return _result(None, header, exc.ack_code, error_code=exc.code,
                           reason_code=exc.code, ack=ack, ack_text=exc.code)
        if _rate_limited(sender):
            header = _peek_header(raw_bytes)
            ack, _ = build_ack_string(sender, header, "AE", header.get("message_control_id") or "",
                                      "HL7_RATE_LIMITED", trigger=header.get("trigger_event") or "")
            _audit("RATE_LIMITED", sender, "DENIED", detail={"error_code": "HL7_RATE_LIMITED"})
            return _result(None, header, "AE", error_code="HL7_RATE_LIMITED",
                           reason_code="HL7_RATE_LIMITED", ack=ack, ack_text="HL7_RATE_LIMITED")
        parsed = None
        parse_exc = None
        support_exc = None
        try:
            parsed = parse_message(raw_bytes, received_at=received)
        except HL7MessageError as exc:
            parse_exc = exc
        except Exception:
            parse_exc = HL7MessageError("HL7_PARSE_ERROR", "HL7 报文解析失败")
        if parsed is not None:
            try:
                validate_supported(parsed, sender.allowed_message_types)
            except HL7MessageError as exc:
                support_exc = exc
        header = parsed if parsed is not None else _peek_header(raw_bytes)
        control = str(header.get("control_id") or header.get("message_control_id") or "").strip()
        mtype = str(header.get("message_type") or "UNKNOWN").upper()[:16] or "UNKNOWN"
        trigger = str(header.get("trigger_event") or "").upper()[:16]
        if not control:
            control = f"UNKNOWN-{raw_sha[:16]}"
        control = control[:128]
        dedupe_key = digest_text(f"{sender.pk}|{control}|{mtype}|{trigger}")
        existing = HL7Inbox.objects.filter(dedupe_key=dedupe_key).first()
        if existing is not None:
            return _duplicate_result(existing, header, raw_sha=raw_sha, sender=sender)
        if parse_exc is not None or support_exc is not None:
            exc = parse_exc or support_exc
            status = exc.status_hint if exc.status_hint in ("REJECTED", "QUARANTINED") else "QUARANTINED"
            ack_code = exc.ack_code
            ack_text = _ack_text(f"{exc.code}: {exc.message}")
            now = now_utc()
            try:
                with transaction.atomic():
                    inbox = HL7Inbox.objects.create(
                        sender=sender, tenant_id=sender.tenant_id, message_type=mtype,
                        trigger_event=trigger, message_version="2.5.1",
                        message_control_id=control, dedupe_key=dedupe_key,
                        raw_sha256=raw_sha, raw_payload=raw_bytes,
                        encoding=(parsed or {}).get("encoding") or "UTF-8",
                        status=status, business_key="",
                        ack_code=ack_code, ack_text=ack_text,
                        quarantine_reason=(ack_text[:500] if status == "QUARANTINED" else None),
                        attempts=0, received_at=received, processed_at=now, version=0,
                    )
                    if parsed is not None:
                        HL7ParseResult.objects.create(
                            inbox=inbox, segments=parsed.get("segments") or [],
                            parsed_message=parsed, warnings=parsed.get("warnings") or [],
                        )
            except IntegrityError:
                existing = HL7Inbox.objects.filter(dedupe_key=dedupe_key).first()
                if existing is not None:
                    return _duplicate_result(existing, header, raw_sha=raw_sha, sender=sender)
                raise
            ack = _record_ack(inbox, sender, ack_code, ack_text, header, trigger)
            _audit("REJECTED" if status == "REJECTED" else "PARSE_QUARANTINED", sender, "DENIED",
                   detail={"inbox_id": str(inbox.pk), "error_code": exc.code},
                   resource_id=inbox.pk)
            return _result(inbox, header, ack_code, error_code=exc.code, reason_code=exc.code,
                           ack=ack, ack_text=ack_text, created=True)
        now = now_utc()
        try:
            with transaction.atomic():
                inbox = HL7Inbox.objects.create(
                    sender=sender, tenant_id=sender.tenant_id, message_type=mtype,
                    trigger_event=trigger, message_version="2.5.1",
                    message_control_id=control, dedupe_key=dedupe_key,
                    raw_sha256=raw_sha, raw_payload=raw_bytes,
                    encoding=parsed.get("encoding") or "UTF-8", status="RECEIVED",
                    business_key="", ack_code=None, ack_text="", quarantine_reason=None,
                    attempts=0, received_at=received, processed_at=None, version=0,
                )
                HL7ParseResult.objects.create(
                    inbox=inbox, segments=parsed.get("segments") or [],
                    parsed_message=parsed, warnings=parsed.get("warnings") or [],
                )
                HL7Inbox.objects.filter(pk=inbox.pk).update(status="PARSED", version=1)
        except IntegrityError:
            existing = HL7Inbox.objects.filter(dedupe_key=dedupe_key).first()
            if existing is not None:
                return _duplicate_result(existing, header, raw_sha=raw_sha, sender=sender)
            raise
        inbox.refresh_from_db()
        result = _process_inbox(inbox, parsed, sender, channel=kwargs.get("channel"),
                                overrides=kwargs.get("overrides"))
        result["created"] = True
        return result
    except HL7MessageError as exc:
        header = _peek_header(raw_value if isinstance(raw_value, (bytes, bytearray, str)) else b"")
        ack, _ = build_ack_string(None, header, exc.ack_code,
                                  header.get("message_control_id") or "", exc.code,
                                  trigger=header.get("trigger_event") or "")
        return _result(None, header, exc.ack_code, error_code=exc.code,
                       reason_code=exc.code, ack=ack, ack_text=exc.code)


def process_inbox(inbox_id, *, channel=None, overrides=None):
    key = uuid_or_none(inbox_id)
    inbox = HL7Inbox.objects.filter(pk=key).first() if key else None
    if inbox is None:
        raise DomainError("HL7_NOT_FOUND_404", "HL7 收件记录不存在", 404)
    if inbox.status in ("APPLIED", "REJECTED"):
        return _result(inbox, {"sending_app": "", "sending_facility": ""}, inbox.ack_code or "AA",
                       error_code="HL7_DUPLICATE" if inbox.status == "APPLIED" else None,
                       duplicate=True, ack_text=inbox.ack_text or "")
    if inbox.status == "QUARANTINED":
        return _result(inbox, {"sending_app": "", "sending_facility": ""}, inbox.ack_code or "AE",
                       error_code=inbox.quarantine_reason, ack_text=inbox.ack_text or "")
    parse_row = HL7ParseResult.objects.filter(inbox=inbox).first()
    sender = inbox.sender
    if parse_row is None:
        try:
            parsed = parse_message(bytes(inbox.raw_payload), received_at=inbox.received_at)
        except HL7MessageError as exc:
            return _result(inbox, {"sending_app": "", "sending_facility": ""}, exc.ack_code,
                           error_code=exc.code, ack_text=exc.message)
        HL7ParseResult.objects.get_or_create(
            inbox=inbox, defaults={"segments": parsed.get("segments") or [],
                                   "parsed_message": parsed, "warnings": parsed.get("warnings") or []},
        )
    else:
        parsed = parse_row.parsed_message
    return _process_inbox(inbox, parsed, sender, channel=channel, overrides=overrides)


def retry_inbox(inbox_id, *, force=True, channel=None, overrides=None):
    key = uuid_or_none(inbox_id)
    inbox = HL7Inbox.objects.filter(pk=key).first() if key else None
    if inbox is None:
        raise DomainError("HL7_NOT_FOUND_404", "HL7 收件记录不存在", 404)
    if inbox.status in ("APPLIED", "REJECTED"):
        return _result(inbox, {"sending_app": "", "sending_facility": ""}, inbox.ack_code or "AA",
                       duplicate=True, ack_text=inbox.ack_text or "")
    if inbox.status == "QUARANTINED":
        return _result(inbox, {"sending_app": "", "sending_facility": ""}, inbox.ack_code or "AE",
                       error_code=inbox.quarantine_reason, ack_text=inbox.ack_text or "")
    if not force and inbox.next_attempt_at is not None and inbox.next_attempt_at > now_utc():
        header = _peek_header(bytes(inbox.raw_payload))
        return _result(inbox, header, inbox.ack_code or "AE", error_code="HL7_RETRY_BACKOFF",
                       ack_text=inbox.ack_text or "", extra={"next_attempt_at": utc_iso(inbox.next_attempt_at)})
    parse_row = HL7ParseResult.objects.filter(inbox=inbox).first()
    parsed = parse_row.parsed_message if parse_row else parse_message(
        bytes(inbox.raw_payload), received_at=inbox.received_at)
    if parse_row is None:
        HL7ParseResult.objects.get_or_create(
            inbox=inbox, defaults={"segments": parsed.get("segments") or [],
                                   "parsed_message": parsed, "warnings": parsed.get("warnings") or []},
        )
    return _process_inbox(inbox, parsed, inbox.sender, channel=channel, overrides=overrides)
