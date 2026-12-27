"""模块 02 唯一公开门面（供组合根 / Worker / 后续模块经 DAG 调用）。"""

from __future__ import annotations

from typing import Any

from apps.realtime.models import EventDeliveryReceipt, RealtimeEvent
from apps.realtime.services import hub, publisher, receipts, sessions


def project_event(
    source_event_id: Any = None,
    event_type: str = "",
    payload: dict[str, Any] | None = None,
    routing: Any = None,
    **kwargs: Any,
) -> RealtimeEvent:
    """内核 Outbox/Worker 投影入口：幂等写入 RealtimeEvent 与公共看板快照。"""
    entity_key = kwargs.get("entity_key")
    if isinstance(source_event_id, dict):
        data = dict(source_event_id)
        source_event_id = data.get("source_event_id", source_event_id)
        event_type = event_type or data.get("event_type", "")
        payload = payload if payload is not None else data.get("payload")
        routing = routing if routing is not None else data.get("routing")
        entity_key = data.get("entity_key", entity_key)
    if payload is None:
        payload = kwargs.get("data") or {}
    if routing is None:
        routing = kwargs.get("route")
    return publisher.project_outbox_event(
        source_event_id, event_type, payload, routing, entity_key=entity_key
    )


def publish_event(cmd: Any) -> RealtimeEvent:
    """兼容规格书命名：接受对象或 dict 形式的发布命令。"""
    if isinstance(cmd, dict):
        return project_event(
            cmd.get("source_event_id"),
            cmd.get("event_type", ""),
            cmd.get("payload"),
            cmd.get("routing"),
            entity_key=cmd.get("entity_key"),
        )
    return project_event(
        getattr(cmd, "source_event_id", None),
        getattr(cmd, "event_type", ""),
        getattr(cmd, "payload", None),
        getattr(cmd, "routing", None),
        entity_key=getattr(cmd, "entity_key", None),
    )


def ensure_default_terminals():
    return sessions.ensure_default_terminals()


def create_session(actor: Any, terminal_code: str, **kwargs: Any):
    return sessions.create_workstation_session(actor, terminal_code, **kwargs)


def resolve_session(ticket: str | None = None, session_id: Any = None):
    return sessions.resolve_session(ticket=ticket, session_id=session_id)


def resolve_active_session(ticket: str | None = None, session_id: Any = None):
    return sessions.resolve_active_session(ticket=ticket, session_id=session_id)


def heartbeat(session_id: Any = None, ticket: str | None = None, *, staff_user: Any = None):
    return sessions.heartbeat_session(session_id=session_id, ticket=ticket, staff_user=staff_user)


def revoke_session(actor: Any, session_id: Any, reason: str = ""):
    return sessions.revoke_session(actor, session_id, reason)


def replay_events(session_id: Any, after_seq: int = 0, limit: int = 200) -> dict[str, Any]:
    session = sessions.resolve_active_session(session_id=session_id)
    return hub.recent_events_for_session(session, after_seq, limit=limit)


def record_receipt(
    actor: Any,
    event_seq: Any,
    session_id: Any,
    receipt_type: str = receipts.RECEIPT_DELIVERED,
):
    return receipts.record_delivery_receipt(
        actor, event_seq, session_id, receipt_type
    )


def record_delivery_receipt(
    actor: Any,
    event_seq: Any,
    session_id: Any,
    receipt_type: str = receipts.RECEIPT_DELIVERED,
):
    return receipts.record_delivery_receipt(
        actor, event_seq, session_id, receipt_type
    )


def list_unacked_critical(session_id: Any, *, limit: int = 100) -> list[dict[str, Any]]:
    session = sessions.resolve_active_session(session_id=session_id)
    return receipts.list_unacked_critical(session, limit=limit)


def verify_event_delivered(event_seq: Any, staff_id: Any) -> bool:
    """校验某员工真实送达回执存在（必须引用持久化真实会话）。"""
    try:
        seq = int(event_seq)
    except (ValueError, TypeError):
        return False
    return EventDeliveryReceipt.objects.filter(
        event_id=seq,
        staff_id=staff_id,
        receipt_type=EventDeliveryReceipt.RECEIPT_DELIVERED,
    ).exists()


def verify_event_acked(event_seq: Any, staff_id: Any) -> bool:
    try:
        seq = int(event_seq)
    except (ValueError, TypeError):
        return False
    return EventDeliveryReceipt.objects.filter(
        event_id=seq,
        staff_id=staff_id,
        receipt_type=EventDeliveryReceipt.RECEIPT_ACKED,
    ).exists()


__all__ = [
    "ROLE_ALLOWED_TERMINAL_TYPES",
    "create_session",
    "ensure_default_terminals",
    "heartbeat",
    "list_unacked_critical",
    "project_event",
    "publish_event",
    "record_delivery_receipt",
    "record_receipt",
    "replay_events",
    "resolve_active_session",
    "resolve_session",
    "revoke_session",
    "verify_event_acked",
    "verify_event_delivered",
]

from apps.realtime.services.sessions import ROLE_ALLOWED_TERMINAL_TYPES  # noqa: E402
