"""Outbox 事件投影到 RealtimeEvent / PublicBoardProjection 并事务后 PG NOTIFY。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from django.db import connection, transaction
from django.utils import timezone

from apps.kernel import facade
from apps.realtime.models import PublicBoardProjection, RealtimeEvent
from apps.realtime.sanitizer import (
    PHARMACY_EVENTS,
    PUBLIC_ALLOWED_EVENTS,
    PHARMACY_PUBLIC_FIELDS,
    QUEUE_PUBLIC_FIELDS,
    is_valid_public_display_seq,
    sanitize_public_payload,
)
from apps.realtime.services.notifications import NOTIFY_CHANNEL
from dawn_his.exceptions import DomainError


def _as_uuid(value: Any) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise DomainError("VALIDATION_ERROR", "source_event_id 必须为 UUID", 422) from exc


def _routing_get(routing: Any, key: str, default: Any = None) -> Any:
    if routing is None:
        return default
    if isinstance(routing, dict):
        return routing.get(key, default)
    return getattr(routing, key, default)


def _normalize_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(item).strip() for item in value if str(item or "").strip()]
    text = str(value).strip()
    return [text] if text else []


def _normalize_routing(routing: Any) -> dict[str, Any]:
    terminal_types = _routing_get(routing, "target_terminal_types")
    if terminal_types is None:
        terminal_types = _routing_get(routing, "target_terminals")
    return {
        "target_terminal_types": _normalize_list(terminal_types),
        "target_roles": _normalize_list(_routing_get(routing, "target_roles")),
        "target_staff_ids": _normalize_list(_routing_get(routing, "target_staff_ids")),
        "target_departments": _normalize_list(_routing_get(routing, "target_departments")),
        "department_code": str(_routing_get(routing, "department_code", "") or "")[:64],
        "priority": str(_routing_get(routing, "priority", "ROUTINE") or "ROUTINE").upper(),
    }


def _notify_seq(seq: int) -> None:
    """事务提交后仅发送整数 seq，绝不携带患者隐私。"""

    def _send() -> None:
        if connection.vendor != "postgresql":
            return
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_notify(%s, %s)", [NOTIFY_CHANNEL, str(int(seq))]
                )
        except Exception:
            # NOTIFY 只是唤醒，失败由轮询兜底，不破坏已提交投影。
            return

    transaction.on_commit(_send, using=connection.alias)


def _projection_item_key(
    board_type: str, safe_payload: dict[str, Any], ticket_no: str, entity_key: Any = None,
) -> str:
    if entity_key not in (None, ""):
        try:
            ident = str(uuid.UUID(str(entity_key)))
        except (ValueError, TypeError, AttributeError):
            ident = ""
        if ident:
            return f"{board_type}:{ident}"
    dept = safe_payload.get("department_code") or ""
    room = safe_payload.get("room_or_window") or ""
    return f"{board_type}:{ticket_no}:{dept}:{room}"[:128]


def _project_public_board(
    event: RealtimeEvent, event_type: str, safe_payload: dict[str, Any], display_seq: int,
    entity_key: Any = None,
) -> PublicBoardProjection | None:
    is_pharmacy = event_type in PHARMACY_EVENTS
    board_type = "PHARMACY" if is_pharmacy else "QUEUE"
    ticket_no = str(
        safe_payload.get("pickup_no" if is_pharmacy else "ticket_no") or ""
    ).strip()
    if not ticket_no:
        return None
    called_at = safe_payload.get("called_at")
    occurred_at = datetime.fromisoformat(called_at) if called_at else event.created_at
    business_date = occurred_at.date() if timezone.is_naive(occurred_at) else timezone.localdate(occurred_at)
    defaults = {
        "department_code": safe_payload["department_code"],
        "display_seq": display_seq,
        "masked_name": safe_payload["masked_name"],
        "ticket_no": ticket_no,
        "room_or_window": safe_payload["room_or_window"],
        "status": safe_payload["status"],
        "source_event_id": event.source_event_id,
    }
    projection, _created = PublicBoardProjection.objects.update_or_create(
        board_type=board_type,
        business_date=business_date,
        item_key=_projection_item_key(board_type, safe_payload, ticket_no, entity_key),
        defaults=defaults,
    )
    return projection


def _sanitize_public_event(
    event_type: str, payload: dict[str, Any], routing: Any,
) -> dict[str, Any]:
    payload_code = payload.get("department_code")
    routing_code = _routing_get(routing, "department_code")
    for code in (payload_code, routing_code):
        if code not in (None, "") and not facade.is_valid_department_code(code):
            raise DomainError("PUBLIC_DEPARTMENT_INVALID", "公共事件科室代码无效", 422)
    if "display_seq" in payload and not is_valid_public_display_seq(payload["display_seq"]):
        raise DomainError("PUBLIC_DISPLAY_SEQ_INVALID", "公共事件显示序号必须为 0..99999 的整数", 422)
    sanitized = sanitize_public_payload(event_type, {
        **payload, "department_code": payload_code or routing_code,
    })
    if sanitized is None:
        raise DomainError("PUBLIC_EVENT_TYPE_FORBIDDEN", "公共事件类型非法", 422)
    return sanitized


def project_outbox_event(
    source_event_id: Any,
    event_type: str,
    payload: dict[str, Any] | None = None,
    routing: Any = None,
    *,
    entity_key: Any = None,
) -> RealtimeEvent:
    """按 source_event_id 幂等投影事件；公共事件同步 upsert 脱敏看板快照。"""
    source_uuid = _as_uuid(source_event_id if source_event_id is not None else uuid.uuid4())
    normalized_type = str(event_type or "").strip().upper()
    if not normalized_type:
        raise DomainError("VALIDATION_ERROR", "event_type 不能为空", 422)
    raw = payload if isinstance(payload, dict) else {}
    route = _normalize_routing(routing)
    is_public_safe = normalized_type in PUBLIC_ALLOWED_EVENTS
    safe_payload = _sanitize_public_event(normalized_type, raw, routing) if is_public_safe else dict(raw)
    priority = route["priority"]
    if priority not in {"STAT", "URGENT", "ROUTINE"}:
        priority = "ROUTINE"

    with transaction.atomic():
        if connection.vendor == "postgresql":
            # 序列号分配与提交同序，避免较大的 seq 先可见导致补拉跳过较小的 seq。
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [2, 1])
        event = RealtimeEvent.objects.filter(source_event_id=source_uuid).first()
        if event is not None:
            return event
        event = RealtimeEvent.objects.create(
            event_type=normalized_type,
            source_event_id=source_uuid,
            target_terminal_types=route["target_terminal_types"],
            target_roles=route["target_roles"],
            target_staff_ids=route["target_staff_ids"],
            target_departments=route["target_departments"],
            department_code=route["department_code"],
            is_public_safe=is_public_safe,
            safe_payload=safe_payload,
            priority=priority,
        )
        if is_public_safe:
            fallback_seq = event.seq if is_valid_public_display_seq(event.seq) else 0
            display_seq = raw.get("display_seq", fallback_seq)
            resolved_key = entity_key
            if resolved_key in (None, ""):
                resolved_key = raw.get("ticket_id") or raw.get("registration_id") \
                    if normalized_type not in PHARMACY_EVENTS else raw.get("dispense_id")
            _project_public_board(event, normalized_type, safe_payload, display_seq, resolved_key)
        _notify_seq(int(event.seq))
    return event


# 便于其他消费者检查白名单常量仍为最小化集合
PUBLIC_PROJECTION_FIELDS = frozenset(QUEUE_PUBLIC_FIELDS) | frozenset(
    PHARMACY_PUBLIC_FIELDS
)
