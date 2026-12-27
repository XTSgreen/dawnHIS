"""事件路由过滤、公共屏帧脱敏与异步 SSE 流生成器（不阻塞事件循环）。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from typing import Any, AsyncIterator

from asgiref.sync import sync_to_async
from django.conf import settings
from django.utils import timezone

from apps.realtime.models import RealtimeEvent
from apps.realtime.services import notifications, sessions
from apps.realtime.sanitizer import sanitize_public_payload
from apps.realtime.services.routing import _get, event_matches_session, session_context
from apps.realtime.services.session_support import sanitize_public_department_code
from dawn_his.exceptions import DomainError

KEEPALIVE_SECONDS = float(getattr(settings, "REALTIME_SSE_KEEPALIVE_SECONDS", 15))
POLL_INTERVAL_SECONDS = float(getattr(settings, "REALTIME_SSE_POLL_INTERVAL_SECONDS", 0.5))
_CURSOR_RE = re.compile(r"[0-9]{1,19}")
_BATCH_SIZE = 200
_RESYNC = object()
_KEEPALIVE = object()
logger = logging.getLogger(__name__)


def serialize_event_for_session(event: Any, session: Any) -> dict[str, Any] | None:
    """按会话上下文序列化；公共会话强制再次白名单脱敏并清除内部路由字段。"""
    ctx = session_context(session)
    event_type = str(_get(event, "event_type", "") or "").strip().upper()
    created_at = _get(event, "created_at", None)
    if isinstance(created_at, datetime):
        created_iso = created_at.isoformat()
    else:
        created_iso = str(created_at or "")
    safe_payload = _get(event, "safe_payload", {}) or {}
    seq = int(_get(event, "seq", 0) or 0)
    if ctx.is_public:
        if not _get(event, "is_public_safe", False):
            return None
        sanitized = sanitize_public_payload(event_type, safe_payload)
        if sanitized is None:
            return None
        return {
            "seq": seq,
            "event_type": event_type,
            "priority": str(_get(event, "priority", "ROUTINE") or "ROUTINE"),
            "created_at": created_iso,
            "is_public_safe": True,
            "safe_payload": sanitized,
            "payload": sanitized,
        }
    payload = dict(safe_payload) if isinstance(safe_payload, dict) else {}
    return {
        "seq": seq,
        "event_type": event_type,
        "priority": str(_get(event, "priority", "ROUTINE") or "ROUTINE"),
        "created_at": created_iso,
        "is_public_safe": False,
        "safe_payload": payload,
        "payload": payload,
    }


def parse_last_event_id(header: str | None, query: Any = None) -> int:
    raw = header if header not in (None, "") else query
    if raw is None or str(raw).strip() == "":
        return 0
    text = str(raw).strip()
    if not _CURSOR_RE.fullmatch(text):
        raise DomainError("INVALID_LAST_EVENT_ID", "Last-Event-ID 必须为非负整数", 400)
    value = int(text)
    if value > 9223372036854775807:
        raise DomainError("INVALID_LAST_EVENT_ID", "Last-Event-ID 超出范围", 400)
    return value


def format_sse_event(payload: dict[str, Any], *, event_name: str | None = None) -> str:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    lines: list[str] = []
    seq = payload.get("seq")
    if seq is not None:
        lines.append(f"id: {seq}")
    lines.append(f"event: {event_name or payload.get('event_type') or 'message'}")
    lines.append(f"data: {data}")
    return "\n".join(lines) + "\n\n"


def format_connected_frame(ctx) -> str:
    department_code = ctx.department_code
    if ctx.is_public:
        department_code = sanitize_public_department_code(department_code)
    return format_sse_event(
        {
            "session_id": ctx.session_id,
            "terminal_code": ctx.terminal_code,
            "terminal_type": ctx.terminal_type,
            "staff_id": ctx.staff_id,
            "active_role": ctx.staff_role,
            "department_code": department_code,
            "server_time": timezone.now().isoformat(),
        },
        event_name="connected",
    )


def recent_events_for_session(
    session: Any, after_seq: int = 0, *, limit: int = 50
) -> dict[str, Any]:
    ctx = session_context(session)
    rows = list(
        RealtimeEvent.objects.filter(pk__gt=int(after_seq)).order_by("pk")[: max(1, min(int(limit), 200))]
    )
    items: list[dict[str, Any]] = []
    last_seq = int(after_seq)
    for row in rows:
        last_seq = max(last_seq, int(row.seq))
        if not event_matches_session(row, ctx):
            continue
        payload = serialize_event_for_session(row, ctx)
        if payload is not None:
            items.append(payload)
    return {"events": items, "next_after_seq": last_seq, "count": len(items)}


def _fetch_batch(after_seq: int, through_seq: int | None = None) -> list[RealtimeEvent]:
    rows = RealtimeEvent.objects.filter(pk__gt=after_seq).order_by("pk")
    if through_seq is not None:
        rows = rows.filter(pk__lte=through_seq)
    return list(rows[:_BATCH_SIZE])


def _latest_seq() -> int:
    return RealtimeEvent.objects.order_by("-pk").values_list("pk", flat=True).first() or 0


def _revalidate_session(session_id: str | None, *, touch: bool = False):
    session = sessions.resolve_session(session_id=session_id)
    if session is None:
        return None
    if touch and not sessions.touch_active_session(session, timezone.now()):
        return None
    return session_context(session)


_fetch = sync_to_async(_fetch_batch, thread_sensitive=True)
_revalidate = sync_to_async(_revalidate_session, thread_sensitive=True)
_serialize_public = sync_to_async(serialize_event_for_session, thread_sensitive=True)


async def _serialize_frame(event, ctx):
    if ctx.is_public:
        return await _serialize_public(event, ctx)
    return serialize_event_for_session(event, ctx)


async def _wait_for_wakeup(listener, wakeup, poll: float, fallback: float) -> None:
    if wakeup is None:
        await asyncio.sleep(poll)
        return
    try:
        await asyncio.wait_for(wakeup.wait(), timeout=fallback if listener.ready else poll)
    except TimeoutError:
        pass
    wakeup.clear()


async def _produce_live(
    queue: asyncio.Queue, session_id: str, cursor: int, listener, wakeup,
    *, keepalive: float, poll: float, max_cycles: int | None,
) -> None:
    loop = asyncio.get_running_loop()
    last_keepalive = loop.time()
    fallback = min(max(keepalive, 0.05), 5.0)
    cycles = 0
    while max_cycles is None or cycles < max_cycles:
        if cycles:
            await _wait_for_wakeup(listener, wakeup, poll, fallback)
        cycles += 1
        while True:
            ctx = await _revalidate(session_id)
            if ctx is None:
                return
            rows = await _fetch(cursor)
            for row in rows:
                cursor = row.seq
                if not event_matches_session(row, ctx):
                    continue
                try:
                    queue.put_nowait(row)
                except asyncio.QueueFull:
                    dropped = queue.qsize() + 1
                    while not queue.empty():
                        queue.get_nowait()
                        queue.task_done()
                    logger.warning("PUSH_QUEUE_OVERFLOW session=%s dropped=%d", session_id, dropped)
                    queue.put_nowait(_RESYNC)
                    return
            if len(rows) < _BATCH_SIZE:
                break
        if queue.empty() and loop.time() - last_keepalive >= keepalive:
            last_keepalive = loop.time()
            queue.put_nowait(_KEEPALIVE)


async def _next_live_item(queue: asyncio.Queue, producer: asyncio.Task):
    if not queue.empty():
        return queue.get_nowait()
    get_item = asyncio.create_task(queue.get())
    try:
        await asyncio.wait((get_item, producer), return_when=asyncio.FIRST_COMPLETED)
        if get_item.done():
            return get_item.result()
        await producer
        return None if queue.empty() else queue.get_nowait()
    finally:
        if not get_item.done():
            get_item.cancel()
            await asyncio.gather(get_item, return_exceptions=True)


async def sse_stream_generator(
    session: Any,
    last_event_id: int = 0,
    *,
    keepalive_seconds: float | None = None,
    poll_interval: float | None = None,
    max_cycles: int | None = None,
) -> AsyncIterator[str]:
    session_id = session_context(session).session_id
    cursor = last_sent = int(last_event_id or 0)
    keepalive = KEEPALIVE_SECONDS if keepalive_seconds is None else keepalive_seconds
    poll = POLL_INTERVAL_SECONDS if poll_interval is None else poll_interval
    async with notifications.subscribe() as (listener, wakeup):
        ctx = await _revalidate(session_id)
        if ctx is None:
            return
        yield await sync_to_async(format_connected_frame, thread_sensitive=True)(ctx)
        replay_end = await sync_to_async(_latest_seq, thread_sensitive=True)()
        while cursor < replay_end:
            ctx = await _revalidate(session_id)
            if ctx is None:
                return
            rows = await _fetch(cursor, replay_end)
            if not rows:
                break
            for row in rows:
                cursor = row.seq
                if not event_matches_session(row, ctx):
                    continue
                ctx = await _revalidate(session_id)
                if ctx is None:
                    return
                if event_matches_session(row, ctx):
                    payload = await _serialize_frame(row, ctx)
                    if payload is not None:
                        last_sent = row.seq
                        yield format_sse_event(payload)

        queue = asyncio.Queue(maxsize=128)
        producer = asyncio.create_task(_produce_live(
            queue, session_id, cursor, listener, wakeup,
            keepalive=keepalive, poll=poll, max_cycles=max_cycles,
        ))
        try:
            while True:
                item = await _next_live_item(queue, producer)
                if item is None:
                    return
                queue.task_done()
                ctx = await _revalidate(session_id, touch=item is _KEEPALIVE)
                if ctx is None:
                    return
                if item is _RESYNC:
                    yield format_sse_event(
                        {"reason": "QUEUE_GAP", "after_seq": last_sent}, event_name="resync"
                    )
                    return
                if item is _KEEPALIVE:
                    yield ": keepalive\n\n"
                    continue
                if event_matches_session(item, ctx):
                    payload = await _serialize_frame(item, ctx)
                    if payload is not None:
                        last_sent = item.seq
                        yield format_sse_event(payload)
        finally:
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
