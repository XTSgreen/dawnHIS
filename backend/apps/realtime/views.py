"""模块 02 HTTP API 视图（/api/v3/realtime/）。"""

from __future__ import annotations

from datetime import date as date_cls

from django.http import StreamingHttpResponse
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.kernel import facade
from apps.realtime.models import PublicBoardProjection
from apps.realtime.sanitizer import sanitize_public_payload
from apps.realtime.services import hub, receipts, sessions
from dawn_his.exceptions import DomainError

COOKIE_NAME = "dawn_sse_ticket"


def _is_authenticated(request) -> bool:
    user = getattr(request, "user", None)
    return bool(user is not None and getattr(user, "is_authenticated", False))


def _require_user(request):
    if not _is_authenticated(request):
        raise DomainError("AUTH_REQUIRED", "未认证", 401)
    return request.user


def _has_staff_jwt(request) -> bool:
    return _is_authenticated(request) and bool(getattr(request, "auth_payload", None))


def _extract_ticket(request, *sources) -> str | None:
    explicit = [request.headers["X-SSE-Ticket"]] if "X-SSE-Ticket" in request.headers else []
    for source in sources:
        explicit.extend(source[key] for key in ("sse_ticket", "ticket") if key in source)
    if explicit:
        ticket = explicit[0]
        if not isinstance(ticket, str) or not ticket or any(value != ticket for value in explicit):
            raise DomainError("SESSION_INVALID", "会话票据无效或不一致", 401)
        return ticket
    return request.COOKIES.get(COOKIE_NAME)


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    return str(value or "").strip().lower() in {"true", "1", "yes", "y"}


class CreateSessionView(APIView):
    permission_classes: list = []

    def post(self, request):
        data = request.data or {}
        actor = request.user if _is_authenticated(request) else None
        terminal_code = data.get("terminal_code")
        if not terminal_code:
            raise DomainError("TERMINAL_CODE_REQUIRED", "缺少终端编码", 400)
        dto = sessions.create_workstation_session(
            actor,
            str(terminal_code),
            ip_address=request.META.get("REMOTE_ADDR"),
            user_agent=request.META.get("HTTP_USER_AGENT"),
            department_code=data.get("department_code"),
            device_fingerprint=data.get("device_fingerprint"),
        )
        response = Response(dto.to_dict(), status=201)
        response.set_cookie(
            COOKIE_NAME,
            dto.sse_ticket,
            max_age=dto.ttl_seconds,
            path="/",
            httponly=True,
            samesite="Lax",
            secure=request.is_secure(),
        )
        return response


class HeartbeatView(APIView):
    permission_classes: list = []

    def post(self, request):
        data = request.data or {}
        ticket = _extract_ticket(request, data, request.query_params)
        session_ids = [
            sessions.as_uuid_or_none(source["session_id"])
            for source in (data, request.query_params) if "session_id" in source
        ]
        if None in session_ids or len(set(session_ids)) > 1:
            raise DomainError("SESSION_INVALID", "会话标识非法或不一致", 401)
        dto = sessions.heartbeat_session(
            session_id=session_ids[0] if session_ids else None, ticket=ticket,
            staff_user=request.user if _has_staff_jwt(request) else None,
        )
        return Response(dto.to_dict(), status=200)


class RecentEventsView(APIView):
    permission_classes: list = []

    def get(self, request):
        ticket = _extract_ticket(request, request.query_params)
        session = sessions.resolve_client_session(
            ticket=ticket, session_id=request.query_params.get("session_id"),
            staff_user=request.user if _has_staff_jwt(request) else None,
        )
        raw_after = (
            request.query_params.get("after_seq")
            or request.query_params.get("after")
            or request.headers.get("Last-Event-ID")
            or 0
        )
        after_seq = hub.parse_last_event_id(str(raw_after))
        raw_limit = request.query_params.get("limit", 50)
        try:
            limit = int(raw_limit)
        except (ValueError, TypeError) as exc:
            raise DomainError("VALIDATION_ERROR", "limit 非法", 422) from exc
        if limit < 1 or limit > 200:
            raise DomainError("LIMIT_EXCEEDED", "limit 必须在 1..200", 422)
        result = hub.recent_events_for_session(session, after_seq, limit=limit)
        sessions.resolve_active_session(ticket=ticket, session_id=session.id)
        result["session_id"] = str(session.id)
        return Response(result, status=200)


class CreateReceiptView(APIView):
    def post(self, request):
        if not _has_staff_jwt(request):
            raise DomainError("AUTH_REQUIRED", "员工回执需要 JWT 认证", 401)
        data = request.data or {}
        ticket = _extract_ticket(request, data)
        session_id = data.get("session_id") or request.query_params.get("session_id")
        if not session_id or not ticket:
            raise DomainError("RECEIPT_SESSION_REQUIRED", "回执需要会话标识与匹配票据", 403)
        receipt_type = data.get("receipt_type")
        if not receipt_type:
            receipt_type = (
                receipts.RECEIPT_ACKED
                if _truthy(data.get("acked", False))
                else receipts.RECEIPT_DELIVERED
            )
        dto = receipts.record_delivery_receipt(
            request.user, data.get("event_seq"), session_id, str(receipt_type),
            ticket=ticket, event_id=data.get("event_id"),
        )
        return Response(dto.to_dict(), status=201 if dto.created else 200)


class TerminalListView(APIView):
    def get(self, request):
        actor = _require_user(request)
        facade.require_permission(actor, "terminal.manage")
        rows = sessions.WorkstationTerminal.objects.all().order_by("terminal_code")
        terminals = [sessions.terminal_to_dict(row) for row in rows]
        return Response({"terminals": terminals, "count": len(terminals)}, status=200)


class TerminalEnrollView(APIView):
    def post(self, request):
        actor = _require_user(request)
        data = request.data or {}
        terminal = sessions.enroll_terminal(actor, data)
        return Response(
            {"terminal": sessions.terminal_to_dict(terminal)}, status=201
        )


def _parse_board_date(raw: str | None) -> date_cls:
    if not raw:
        return timezone.localdate()
    try:
        value = date_cls.fromisoformat(raw)
        if raw != value.isoformat():
            raise ValueError(raw)
        return value
    except ValueError as exc:
        raise DomainError("PUBLIC_BOARD_INVALID", "date 非法", 422) from exc


def _parse_board_limit(raw) -> int:
    if raw in (None, ""):
        return 100
    try:
        limit = int(raw)
    except (ValueError, TypeError) as exc:
        raise DomainError("PUBLIC_BOARD_INVALID", "limit 非法", 422) from exc
    if limit < 1 or limit > 100:
        raise DomainError("LIMIT_EXCEEDED", "公共看板单次最多 100 条", 422)
    return limit


class _PublicBoardBaseView(APIView):
    authentication_classes: list = []
    permission_classes: list = []
    board_type = "QUEUE"

    def _build_items(self, rows) -> list[dict]:
        pharmacy = self.board_type == "PHARMACY"
        event_type = "PHARMACY_CALLED" if pharmacy else "QUEUE_CALLED"
        ticket_key = "pickup_no" if pharmacy else "ticket_no"
        department_codes = facade.list_active_department_codes()
        items: list[dict] = []
        for row in rows:
            item = sanitize_public_payload(event_type, {
                ticket_key: row.ticket_no,
                "masked_name": row.masked_name,
                "department_code": row.department_code,
                "room_or_window": row.room_or_window,
                "status": row.status,
                "called_at": row.updated_at,
                "display_seq": row.display_seq,
            }, active_department_codes=department_codes)
            if item and item[ticket_key]:
                items.append(item)
        return items

    def get(self, request):
        on_date = _parse_board_date(request.query_params.get("date"))
        limit = _parse_board_limit(request.query_params.get("limit"))
        query = PublicBoardProjection.objects.filter(
            board_type=self.board_type, business_date=on_date
        )
        if self.board_type == "PHARMACY":
            # 取药大屏按最新更新/序号倒序截取最近 N 条，避免超 100 条漏显新发药
            query = query.order_by("-updated_at", "-display_seq", "-id")
        else:
            query = query.order_by("display_seq", "id")
        rows = list(query[:limit])
        items = self._build_items(rows)
        response = Response(
            {
                "board": self.board_type,
                "date": on_date.isoformat(),
                "count": len(items),
                "items": items,
            },
            status=200,
        )
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class PublicQueueBoardView(_PublicBoardBaseView):
    board_type = "QUEUE"


class PublicPharmacyBoardView(_PublicBoardBaseView):
    board_type = "PHARMACY"


class StreamFallbackView(APIView):
    """Django URL 兜底；生产长连接由 dawn_his.asgi 原生 ASGI 处理器承载。"""

    authentication_classes: list = []
    permission_classes: list = []

    def get(self, request):
        ticket = _extract_ticket(request)
        if not ticket:
            raise DomainError("SSE_TICKET_INVALID", "缺少 SSE 票据", 401)
        session = sessions.resolve_active_session(ticket=ticket)
        last_id = hub.parse_last_event_id(
            request.headers.get("Last-Event-ID"),
            request.query_params.get("after_seq"),
        )
        result = hub.recent_events_for_session(session, last_id, limit=200)

        def _gen():
            active_session = sessions.resolve_session(session_id=session.id)
            if active_session is None:
                return
            yield hub.format_connected_frame(hub.session_context(active_session))
            for event in result["events"]:
                if sessions.resolve_session(session_id=session.id) is None:
                    return
                yield hub.format_sse_event(event)

        response = StreamingHttpResponse(
            _gen(), content_type="text/event-stream; charset=utf-8"
        )
        response["Cache-Control"] = "no-cache, no-store"
        response["X-Accel-Buffering"] = "no"
        return response
