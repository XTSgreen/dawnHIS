"""HL7 v2.5.1 入站、状态、原始报文与隔离复核 REST 视图（/api/v3/hl7/）。"""

from __future__ import annotations

import json

from rest_framework.response import Response
from rest_framework.views import APIView

from apps.kernel import facade as kernel_facade
from dawn_his.exceptions import DomainError

from .. import facade
from ..services.hl7_auth import extract_request_identity
from .common import actor_of, body, params


def _capture_body_bytes(request) -> bytes:
    """在任何 DRF request.data/body 访问前安全缓存底层原始请求字节。"""
    candidates = [request]
    underlying = getattr(request, "_request", None)
    if underlying is not None and underlying is not request:
        candidates.append(underlying)
    for target in candidates:
        try:
            raw = target.body
        except Exception:
            raw = None
        if raw:
            return bytes(raw)
    for target in candidates:
        cached = getattr(target, "_body", None)
        if cached:
            return bytes(cached)
    return b""


def _json_payload(raw_bytes: bytes) -> dict:
    if not raw_bytes:
        return {}
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _raw_from_bytes(raw_bytes: bytes, request):
    data = _json_payload(raw_bytes)
    fields = kernel_facade.registry.vocabularies.HL7_PAYLOAD_FIELDS
    for key in fields:
        if data.get(key) is not None:
            return data[key]
    for key in ("raw", "message", "raw_message", *fields):
        if key in request.query_params:
            return request.query_params[key]
    if raw_bytes:
        return raw_bytes
    return ""


def _raw_from_request(request):
    return _raw_from_bytes(_capture_body_bytes(request), request)


def _headers(request):
    meta = getattr(request, "META", {}) or {}
    headers = getattr(request, "headers", {})
    tenant = ""
    try:
        tenant = str(headers.get("X-Tenant-Id") or meta.get("HTTP_X_TENANT_ID") or "").strip()
    except Exception:
        tenant = ""
    return {"tenant_id": tenant or None, "remote_addr": meta.get("REMOTE_ADDR") or None}


def _raw_bytes(raw) -> bytes:
    if isinstance(raw, bytes):
        return raw
    if isinstance(raw, bytearray):
        return bytes(raw)
    if isinstance(raw, str):
        return raw.encode("utf-8")
    return b""


class HL7IngestView(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        raw_body = _capture_body_bytes(request)
        data = _json_payload(raw_body)
        raw = _raw_from_bytes(raw_body, request)
        headers = _headers(request)
        auth_context = extract_request_identity(request, _raw_bytes(raw))
        remote = headers["remote_addr"]
        result = facade.hl7_receive(
            raw,
            auth_context=auth_context,
            tenant_id=data.get("tenant_id") or headers["tenant_id"],
            remote_addr=remote,
            received_at=data.get("received_at"),
            channel=data.get("channel"),
            overrides=data.get("overrides"),
            request=request,
        )
        status = 200
        if result.get("error_code") in ("HL7_AUTH_REQUIRED",):
            status = 401
        elif result.get("error_code") == "HL7_SENDER_UNTRUSTED":
            status = 403
        elif result.get("error_code") == "HL7_RATE_LIMITED":
            status = 429
        elif result.get("error_code") == "HL7_DEPENDENCY_UNAVAILABLE":
            status = 503
        response = Response(result, status=status)
        if result.get("ack"):
            response["X-HL7-ACK-Code"] = result.get("ack_code") or ""
        return response


class HL7MessageCollectionView(APIView):
    def get(self, request):
        actor = actor_of(request)
        data = params(request)
        result = facade.hl7_status(
            sender_id=data.get("sender_id"), status=data.get("status"),
            limit=data.get("limit") or 50, offset=data.get("offset") or 0,
            actor=actor, request=request,
        )
        return Response(result, status=200)


class HL7MessageDetailView(APIView):
    def get(self, request, inbox_id):
        actor = actor_of(request)
        result = facade.hl7_status(inbox_id, actor=actor, request=request)
        if isinstance(result, dict) and "items" in result and "inbox_id" in result:
            result = result
        return Response(result, status=200)


class HL7RawView(APIView):
    def get(self, request, inbox_id):
        actor = actor_of(request)
        data = params(request)
        result = facade.hl7_get_raw(
            inbox_id, actor=actor, request=request,
            reason=data.get("reason") or request.headers.get("X-Audit-Reason") or "",
        )
        result = {k: v for k, v in result.items() if k not in ("raw_payload", "raw_bytes")}
        return Response(result, status=200)


class HL7RetryView(APIView):
    def post(self, request, inbox_id):
        actor = actor_of(request)
        data = body(request)
        result = facade.hl7_retry(
            inbox_id, force=data.get("force", True), actor=actor, request=request,
            channel=data.get("channel"), overrides=data.get("overrides"),
        )
        return Response(result, status=200)


class HL7QuarantineReviewView(APIView):
    def post(self, request, inbox_id):
        actor = actor_of(request)
        data = body(request)
        result = facade.hl7_review_quarantine(
            inbox_id, decision=data.get("decision") or data.get("action") or "REPLAY",
            actor=actor, request=request, overrides=data.get("overrides"),
            note=data.get("note") or data.get("reason") or "",
            patient_id=data.get("patient_id"), channel=data.get("channel"),
        )
        return Response(result, status=200)


class HL7AckView(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request, inbox_id):
        from ..models import HL7Inbox
        from ..services.hl7_dto import build_ack_string
        from ..services.common import uuid_or_none
        key = uuid_or_none(inbox_id)
        inbox = HL7Inbox.objects.filter(pk=key).first() if key else None
        if inbox is None:
            raise DomainError("HL7_NOT_FOUND_404", "HL7 收件记录不存在", 404)
        ack, _ = build_ack_string(
            inbox.sender, {"sending_app": "", "sending_facility": ""},
            inbox.ack_code or ("AA" if inbox.status == "APPLIED" else "AE"),
            inbox.message_control_id, inbox.ack_text or "",
            trigger=inbox.trigger_event,
        )
        return Response({"inbox_id": str(inbox.pk), "ack": ack, "ack_code": inbox.ack_code,
                         "ack_text": inbox.ack_text}, status=200)
