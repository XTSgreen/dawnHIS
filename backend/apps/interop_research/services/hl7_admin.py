"""HL7 管理面：原始报文受控读取、状态查询、隔离复核重放与 ACK 查询。"""

from __future__ import annotations

import base64

from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from ..models import HL7Inbox, HL7ParseResult
from .common import actor_dict, actor_from_request, actor_id, actor_name, actor_role, uuid_or_none
from .hl7_dto import _result, build_ack_string, inbox_dto
from .hl7_parser import HL7MessageError, parse_message, validate_supported


def _resolve_actor(actor=None, request=None):
    if actor is not None:
        return actor_dict(actor) if not isinstance(actor, dict) else actor
    if request is not None:
        return actor_from_request(request, required=False)
    return None


def _require_actor_permission(actor, permission, *, code="HL7_FORBIDDEN"):
    if actor is None:
        return
    role = actor_role(actor)
    if not role:
        raise DomainError(code, "缺少有效角色", 403)
    try:
        kernel.require_permission(actor, permission)
    except DomainError as exc:
        if str(exc.code) == "PERMISSION_DENIED":
            raise DomainError(code, "权限不足", 403) from exc
        raise


def _audit_admin(actor, action, resource_id, result="SUCCESS", detail=None):
    try:
        kernel.record_audit(
            actor_id=actor_id(actor) if actor is not None else "system",
            actor_name=actor_name(actor) if actor is not None else "system",
            actor_role=actor_role(actor) or "system", action=f"HL7_{action}",
            resource_type="hl7_inbox", resource_id=str(resource_id or "hl7"),
            result=result, purpose_of_use="CLINICAL",
            detail=detail if isinstance(detail, dict) else {},
        )
    except Exception:
        pass


def _get_inbox(inbox_id):
    key = uuid_or_none(inbox_id)
    inbox = HL7Inbox.objects.filter(pk=key).first() if key else None
    if inbox is None:
        raise DomainError("HL7_NOT_FOUND_404", "HL7 收件记录不存在", 404)
    return inbox


def hl7_status(inbox_id=None, sender_id=None, status=None, limit=50, offset=0,
               actor=None, request=None, **kwargs):
    resolved = _resolve_actor(actor, request)
    if resolved is not None:
        allowed = False
        for perm in ("hl7.ingest", "hl7.raw.read", "hl7.quarantine.review", "fhir.read"):
            try:
                _require_actor_permission(resolved, perm)
                allowed = True
                break
            except DomainError:
                continue
        if not allowed:
            raise DomainError("HL7_FORBIDDEN", "无权查询 HL7 状态", 403)
    if inbox_id is not None:
        return inbox_dto(_get_inbox(inbox_id))
    qs = HL7Inbox.objects.all()
    if sender_id:
        key = uuid_or_none(sender_id)
        qs = qs.filter(sender_id=key) if key else qs.none()
    if status:
        qs = qs.filter(status=str(status).upper())
    if kwargs.get("tenant_id"):
        qs = qs.filter(tenant_id=str(kwargs["tenant_id"]))
    total = qs.count()
    offset = max(0, int(offset or 0))
    limit = max(1, min(int(limit or 50), 200))
    items = [inbox_dto(row) for row in qs.order_by("-received_at")[offset:offset + limit]]
    return {"count": total, "total": total, "items": items}


def hl7_get_raw(inbox_id, actor=None, request=None, reason="", **kwargs):
    inbox = _get_inbox(inbox_id)
    resolved = _resolve_actor(actor, request)
    if resolved is not None:
        _require_actor_permission(resolved, "hl7.raw.read", code="HL7_RAW_FORBIDDEN")
    _audit_admin(resolved, "RAW_READ", inbox.pk, detail={
        "reason": str(reason or "")[:120], "raw_sha256": inbox.raw_sha256,
    })
    raw = bytes(inbox.raw_payload)
    try:
        text = raw.decode("utf-8")
        encoding = "UTF-8"
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
        encoding = "ISO-8859-1"
    return {
        "inbox_id": str(inbox.pk), "id": str(inbox.pk),
        "raw_payload": raw, "raw_bytes": raw, "raw_text": text,
        "raw_base64": base64.b64encode(raw).decode("ascii"),
        "raw_sha256": inbox.raw_sha256, "encoding": inbox.encoding or encoding,
        "message_type": inbox.message_type, "trigger_event": inbox.trigger_event,
        "message_control_id": inbox.message_control_id, "status": inbox.status,
        "ack_code": inbox.ack_code, "quarantine_reason": inbox.quarantine_reason,
    }


def hl7_review_quarantine(inbox_id, decision="REPLAY", actor=None, request=None,
                          overrides=None, note="", **kwargs):
    inbox = _get_inbox(inbox_id)
    resolved = _resolve_actor(actor, request)
    if resolved is not None:
        _require_actor_permission(resolved, "hl7.quarantine.review")
    if inbox.status != "QUARANTINED":
        raise DomainError("HL7_STATE_INVALID", "仅隔离状态消息可人工复核", 409)
    action = str(decision or kwargs.get("action") or "REPLAY").strip().upper()
    if action in ("REJECT", "CLOSE", "DISCARD", "DENY"):
        HL7Inbox.objects.filter(pk=inbox.pk).update(status="REJECTED")
        inbox.refresh_from_db()
        _audit_admin(resolved, "QUARANTINE_REJECT", inbox.pk, detail={
            "reason": str(note or inbox.quarantine_reason or "")[:200],
        })
        header = {"sending_app": "", "sending_facility": ""}
        ack, _ = build_ack_string(inbox.sender, header, inbox.ack_code or "AE",
                                  inbox.message_control_id, inbox.ack_text or "",
                                  trigger=inbox.trigger_event)
        return _result(inbox, header, inbox.ack_code or "AE", error_code="HL7_QUARANTINE_REJECTED",
                       ack=ack, ack_text=inbox.ack_text or "")
    parse_row = HL7ParseResult.objects.filter(inbox=inbox).first()
    if parse_row is None:
        try:
            parsed = parse_message(bytes(inbox.raw_payload), received_at=inbox.received_at)
            validate_supported(parsed, inbox.sender.allowed_message_types)
        except HL7MessageError as exc:
            return _result(inbox, {"sending_app": "", "sending_facility": ""}, inbox.ack_code or exc.ack_code,
                           error_code=exc.code, ack_text=inbox.ack_text or "")
        HL7ParseResult.objects.create(
            inbox=inbox, segments=parsed.get("segments") or [], parsed_message=parsed,
            warnings=parsed.get("warnings") or [],
        )
    else:
        parsed = parse_row.parsed_message
    _audit_admin(resolved, "QUARANTINE_REPLAY", inbox.pk, detail={
        "decision": action, "note": str(note or "")[:120],
    })
    from .hl7_service import _process_inbox
    data = dict(overrides or {})
    for key in ("patient_id", "patient", "encounter_id", "order_id", "channel"):
        if kwargs.get(key) is not None and key not in data:
            data[key] = kwargs[key]
    return _process_inbox(inbox, parsed, inbox.sender, channel=data.get("channel"), overrides=data)


def hl7_retry(inbox_id, force=True, actor=None, request=None, **kwargs):
    resolved = _resolve_actor(actor, request)
    if resolved is not None:
        allowed = False
        for perm in ("hl7.quarantine.review", "hl7.ingest"):
            try:
                _require_actor_permission(resolved, perm)
                allowed = True
                break
            except DomainError:
                continue
        if not allowed:
            raise DomainError("HL7_FORBIDDEN", "无权重试 HL7 消息", 403)
    from .hl7_service import retry_inbox
    result = retry_inbox(inbox_id, force=bool(force), channel=kwargs.get("channel"),
                         overrides=kwargs.get("overrides"))
    _audit_admin(resolved, "RETRY", result.get("inbox_id"), detail={
        "status": result.get("status"), "error_code": result.get("error_code"),
    })
    return result


def hl7_ack(inbox_id=None, raw=None, **kwargs):
    if inbox_id is not None:
        inbox = _get_inbox(inbox_id)
        header = {"sending_app": "", "sending_facility": ""}
        parsed = HL7ParseResult.objects.filter(inbox=inbox).first()
        if parsed is not None:
            msg = parsed.parsed_message or {}
            header = {"sending_app": msg.get("sending_app"), "sending_facility": msg.get("sending_facility")}
        ack, _ = build_ack_string(inbox.sender, header, inbox.ack_code or ("AA" if inbox.status == "APPLIED" else "AE"),
                                  inbox.message_control_id, inbox.ack_text or "",
                                  trigger=inbox.trigger_event)
        return ack
    if raw is None:
        raise DomainError("HL7_PARSE_ERROR", "缺少报文或收件箱标识", 422)
    try:
        parsed = parse_message(raw)
    except HL7MessageError as exc:
        raise DomainError(exc.code, exc.message, 422, {"ack_code": exc.ack_code}) from exc
    ack, _ = build_ack_string(None, parsed, "AA", parsed.get("control_id") or "",
                              "OK", trigger=parsed.get("trigger_event") or "")
    return ack


def parse_hl7(raw, *, validate=True, allowed_types=None):
    try:
        parsed = parse_message(raw)
        if validate:
            validate_supported(parsed, allowed_types)
        return parsed
    except HL7MessageError as exc:
        status = 422 if exc.code in ("HL7_PARSE_ERROR", "HL7_UNSUPPORTED_MESSAGE") else 409
        raise DomainError(exc.code, exc.message, status,
                          {"ack_code": exc.ack_code, "detail": exc.detail}) from exc
