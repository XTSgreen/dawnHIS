"""原生 ASGI SSE 处理器（不阻塞事件循环，ORM 统一 sync_to_async thread_sensitive）。"""

from __future__ import annotations

import asyncio
import json
import urllib.parse
from http.cookies import SimpleCookie
from typing import Any

from asgiref.sync import sync_to_async

from apps.realtime.services import hub, sessions
from dawn_his.exceptions import DomainError

STREAM_PATH = "/api/v3/realtime/stream"


def _headers(scope: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_key, raw_value in scope.get("headers") or []:
        key = raw_key.decode("latin1").lower()
        value = raw_value.decode("latin1")
        result[key] = value
    return result


async def _send_json(send, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


async def _wait_for_disconnect(receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


async def _send_stream(send, session, last_event_id: int) -> None:
    generator = hub.sse_stream_generator(session, last_event_id)
    try:
        async for chunk in generator:
            await send({
                "type": "http.response.body",
                "body": chunk.encode("utf-8"),
                "more_body": True,
            })
        await send({"type": "http.response.body", "body": b"", "more_body": False})
    finally:
        await generator.aclose()


def _extract_ticket(scope: dict[str, Any], query: dict[str, list[str]]) -> str | None:
    headers = _headers(scope)
    header_ticket = headers.get("x-sse-ticket")
    if header_ticket:
        return header_ticket
    ticket_values = query.get("ticket")
    if ticket_values and ticket_values[0]:
        return ticket_values[0]
    cookie_header = headers.get("cookie", "")
    if cookie_header:
        jar = SimpleCookie()
        try:
            jar.load(cookie_header)
        except Exception:
            jar = SimpleCookie()
        morsel = jar.get("dawn_sse_ticket")
        if morsel is not None and morsel.value:
            return morsel.value
    return None


async def handle_stream(scope, receive, send) -> None:
    """处理 /api/v3/realtime/stream 长连接。"""
    query = urllib.parse.parse_qs(scope.get("query_string", b"").decode("latin1"))
    headers = _headers(scope)
    ticket = _extract_ticket(scope, query)
    if not ticket:
        await _send_json(
            send,
            401,
            {"code": "SSE_TICKET_INVALID", "message": "缺少 SSE 票据", "detail": {}},
        )
        return
    try:
        session = await sync_to_async(
            sessions.resolve_active_session, thread_sensitive=True
        )(ticket=ticket, session_id=(query.get("session_id") or [None])[0])
    except DomainError as exc:
        code = exc.code
        if code not in {"SESSION_INVALID", "SESSION_REVOKED", "SESSION_EXPIRED"}:
            code = "SSE_TICKET_INVALID"
        if exc.code == "SESSION_EXPIRED":
            code = "SSE_TICKET_EXPIRED"
        await _send_json(send, 401, {"code": code, "message": exc.message, "detail": {}})
        return
    try:
        raw_last = headers.get("last-event-id")
        if raw_last in (None, ""):
            raw_last = (query.get("after_seq") or [None])[0]
        last_event_id = hub.parse_last_event_id(raw_last)
    except DomainError as exc:
        await _send_json(send, exc.status_code, {"code": exc.code, "message": exc.message, "detail": {}})
        return

    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"text/event-stream; charset=utf-8"),
                (b"cache-control", b"no-cache, no-store"),
                (b"x-accel-buffering", b"no"),
                (b"connection", b"keep-alive"),
            ],
        }
    )
    stream = asyncio.create_task(_send_stream(send, session, last_event_id))
    disconnect = asyncio.create_task(_wait_for_disconnect(receive))
    try:
        done, _ = await asyncio.wait((stream, disconnect), return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except OSError:  # ASGI 发送端已关闭连接。
        pass
    finally:
        stream.cancel()
        disconnect.cancel()
        await asyncio.gather(stream, disconnect, return_exceptions=True)


class RealtimeASGIApplication:
    """包装 Django ASGI 应用，优先拦截实时 SSE 流路径。"""

    def __init__(self, django_app):
        self.django_app = django_app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = str(scope.get("path", ""))
            if path in {STREAM_PATH, STREAM_PATH + "/"}:
                await handle_stream(scope, receive, send)
                return
        await self.django_app(scope, receive, send)
