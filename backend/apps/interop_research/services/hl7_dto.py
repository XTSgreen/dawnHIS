"""HL7 DTO、ACK 组装、收件箱视图与审计辅助。"""

from __future__ import annotations

from uuid import uuid4

from apps.kernel import facade as kernel

from ..models import HL7AckLog
from .common import digest_text, now_utc, utc_iso


def _audit(action, sender, result, *, detail=None, resource_id=""):
    actor_uuid = str(sender.pk) if sender is not None else "00000000-0000-0000-0000-000000000000"
    payload = {
        "action": f"HL7_{action}", "resource_type": "hl7_inbox",
        "resource_id": str(resource_id or "hl7"), "result": result,
        "detail": detail if isinstance(detail, dict) else {},
    }
    try:
        kernel.record_audit(
            actor_id=actor_uuid,
            actor_name=str(getattr(sender, "sender_code", "") or "hl7-gateway"),
            actor_role="hl7-sender", action=payload["action"],
            resource_type="hl7_inbox", resource_id=payload["resource_id"],
            result=result, purpose_of_use="CLINICAL", detail=payload["detail"],
        )
    except Exception:
        pass


def _peek_header(raw_bytes):
    try:
        text = bytes(raw_bytes).decode("latin-1")
        first = text.replace("\r\n", "\r").replace("\n", "\r").split("\r", 1)[0]
        if first.startswith("\x0b"):
            first = first[1:]
        sep = first[3] if len(first) > 3 else "|"
        parts = first.split(sep)
        msh9 = parts[8] if len(parts) > 8 else ""
        comps = msh9.split("^")
        mtype = (comps[0] if comps else "UNKNOWN").upper()[:16] or "UNKNOWN"
        trigger = (comps[1] if len(comps) > 1 else "").upper()[:16]
        control = (parts[9] if len(parts) > 9 else "").strip()[:128]
        version = (parts[11] if len(parts) > 11 else "").strip()[:16]
        return {"message_type": mtype, "trigger_event": trigger,
                "message_control_id": control, "version": version,
                "sending_app": parts[2] if len(parts) > 2 else "",
                "sending_facility": parts[3] if len(parts) > 3 else ""}
    except Exception:
        return {"message_type": "UNKNOWN", "trigger_event": "",
                "message_control_id": "", "version": "", "sending_app": "", "sending_facility": ""}


def _ack_text(value, limit=120):
    text = str(value or "").replace("\r", " ").replace("\n", " ").replace("|", " ").strip()
    return text[:limit]


def build_ack_string(sender, header, ack_code, control_id, ack_text="", trigger="", ack_control_id=None):
    now = now_utc().strftime("%Y%m%d%H%M%S")
    ack_control = ack_control_id or f"ACK-{uuid4().hex[:20]}"
    sending_app = (header or {}).get("sending_app") or (getattr(sender, "app", "") if sender else "") or ""
    sending_facility = (header or {}).get("sending_facility") or (
        getattr(sender, "facility", "") if sender else "") or ""
    msg_type = f"ACK^{trigger}" if trigger else "ACK"
    msh = "|".join([
        "MSH", "^~\\&", "DAWN", "HIS", str(sending_app)[:128], str(sending_facility)[:128],
        now, "", msg_type, ack_control, "P", "2.5.1",
    ])
    msa = "|".join(["MSA", str(ack_code), str(control_id or ""), _ack_text(ack_text)])
    return f"{msh}\r{msa}\r", ack_control


def _record_ack(inbox, sender, ack_code, ack_text, header, trigger=""):
    ack_control = f"ACK-{uuid4().hex[:20]}"
    ack, _ = build_ack_string(sender, header, ack_code, inbox.message_control_id,
                              ack_text, trigger=trigger, ack_control_id=ack_control)
    HL7AckLog.objects.create(
        inbox=inbox, ack_code=ack_code, ack_control_id=ack_control,
        sender_id=sender.pk, sent_at=now_utc(), response_digest=digest_text(ack),
    )
    return ack


def inbox_dto(inbox):
    mappings = []
    for row in inbox.mappings.all().order_by("created_at"):
        mappings.append({
            "id": str(row.pk), "mapping_id": str(row.pk), "resource_type": row.resource_type,
            "target_id": str(row.target_id) if row.target_id else None,
            "target_module": row.target_module, "command_id": row.command_id,
            "outcome": row.outcome, "reason_code": row.reason_code,
            "business_key": row.business_key, "request_digest": row.request_digest,
        })
    ack_logs = [{
        "id": str(log.pk), "ack_code": log.ack_code, "ack_control_id": log.ack_control_id,
        "sender_id": str(log.sender_id), "sent_at": utc_iso(log.sent_at),
        "response_digest": log.response_digest,
    } for log in inbox.ack_logs.all().order_by("created_at")]
    return {
        "id": str(inbox.pk), "inbox_id": str(inbox.pk),
        "sender_id": str(inbox.sender_id), "tenant_id": inbox.tenant_id,
        "message_type": inbox.message_type, "trigger_event": inbox.trigger_event,
        "message_version": inbox.message_version,
        "message_control_id": inbox.message_control_id, "dedupe_key": inbox.dedupe_key,
        "raw_sha256": inbox.raw_sha256, "encoding": inbox.encoding,
        "status": inbox.status, "business_key": inbox.business_key,
        "ack_code": inbox.ack_code, "ack_text": inbox.ack_text,
        "quarantine_reason": inbox.quarantine_reason, "attempts": int(inbox.attempts or 0),
        "next_attempt_at": utc_iso(inbox.next_attempt_at),
        "received_at": utc_iso(inbox.received_at), "processed_at": utc_iso(inbox.processed_at),
        "version": int(inbox.version or 0), "mappings": mappings, "mapped_refs": mappings,
        "ack_logs": ack_logs,
    }


def _result(inbox, header, ack_code, *, error_code=None, reason_code=None, ack="",
            ack_text="", duplicate=False, stale=False, late=False, created=False,
            extra=None):
    data = {
        "ok": ack_code == "AA", "inbox_id": str(inbox.pk) if inbox else None,
        "id": str(inbox.pk) if inbox else None,
        "status": inbox.status if inbox else "REJECTED",
        "ack_code": ack_code, "ack_text": ack_text, "ack": ack,
        "error_code": error_code, "code": error_code, "reason_code": reason_code,
        "quarantine_reason": inbox.quarantine_reason if inbox else None,
        "duplicate": bool(duplicate), "stale": bool(stale),
        "late_after_stop": bool(late),
        "message_type": (inbox.message_type if inbox else (header or {}).get("message_type") or ""),
        "trigger_event": (inbox.trigger_event if inbox else (header or {}).get("trigger_event") or ""),
        "message_control_id": (inbox.message_control_id if inbox else
                               (header or {}).get("message_control_id") or ""),
        "dedupe_key": inbox.dedupe_key if inbox else None,
        "raw_sha256": inbox.raw_sha256 if inbox else None,
        "business_key": inbox.business_key if inbox else "",
        "created": bool(created), "mappings": inbox_dto(inbox)["mappings"] if inbox else [],
        "mapped_refs": inbox_dto(inbox)["mappings"] if inbox else [],
    }
    if extra:
        data.update(extra)
    return data


def _duplicate_result(existing, header, *, raw_sha=None, sender=None):
    ack_code = existing.ack_code or "AA"
    ack_text = existing.ack_text or ("OK" if ack_code == "AA" else "")
    ack, _ = build_ack_string(sender or existing.sender, header, ack_code,
                              existing.message_control_id, ack_text,
                              trigger=existing.trigger_event)
    conflict = bool(raw_sha and raw_sha != existing.raw_sha256)
    result = _result(existing, header, ack_code, error_code="HL7_DUPLICATE",
                     reason_code="HL7_DUPLICATE", ack=ack, ack_text=ack_text,
                     duplicate=True, extra={"raw_conflict": conflict})
    _audit("DUPLICATE", sender, "SUCCESS", detail={
        "inbox_id": str(existing.pk), "raw_conflict": conflict,
    }, resource_id=existing.pk)
    return result


