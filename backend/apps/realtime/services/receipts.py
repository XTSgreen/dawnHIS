"""真实送达/已读回执：严格绑定活跃员工会话，杜绝任何代签或 sys_admin 绕过。"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from itertools import islice
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.kernel import facade
from apps.realtime.models import (
    PUBLIC_TERMINAL_TYPES,
    EventDeliveryReceipt,
    RealtimeEvent,
    WorkstationSession,
)
from apps.realtime.services import sessions
from apps.realtime.services.critical import unacked_critical_events
from apps.realtime.services.hub import parse_last_event_id
from apps.realtime.services.routing import event_matches_session
from dawn_his.exceptions import DomainError

RECEIPT_DELIVERED = "DELIVERED"
RECEIPT_ACKED = "ACKED"


@dataclass
class ReceiptDTO:
    id: str
    event_seq: int
    terminal_code: str
    session_id: str
    staff_id: str
    receipt_type: str
    delivered_at: datetime | None
    acked_at: datetime | None
    created: bool

    @property
    def acked(self) -> bool:
        return self.acked_at is not None

    def __getitem__(self, key: str) -> Any:
        if key == "acked":
            return self.acked
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["acked"] = self.acked
        data["delivered_at"] = self.delivered_at.isoformat() if self.delivered_at else None
        data["acked_at"] = self.acked_at.isoformat() if self.acked_at else None
        return data


def _actor_info(actor: Any) -> dict[str, Any] | None:
    if actor is None:
        return None
    if isinstance(actor, dict):
        info = dict(actor)
    else:
        info = {
            "id": getattr(actor, "id", None),
            "username": getattr(actor, "username", ""),
            "display_name": getattr(actor, "display_name", ""),
            "role": getattr(actor, "role", ""),
            "is_active": getattr(actor, "is_active", True),
            "token_version": getattr(actor, "token_version", None),
        }
    if not info.get("id"):
        return None
    return info


def _same_uuid(left: Any, right: Any) -> bool:
    try:
        return uuid.UUID(str(left)) == uuid.UUID(str(right))
    except (ValueError, TypeError, AttributeError):
        return False


def _receipt_dto(
    row: EventDeliveryReceipt, *, created: bool, terminal_code: str
) -> ReceiptDTO:
    return ReceiptDTO(
        id=str(row.id),
        event_seq=int(row.event_id),
        terminal_code=terminal_code,
        session_id=str(row.session_id),
        staff_id=str(row.staff_id),
        receipt_type=row.receipt_type,
        delivered_at=row.delivered_at,
        acked_at=row.acked_at,
        created=created,
    )


def _record_audit(
    *,
    actor_info: dict[str, Any],
    session: WorkstationSession,
    event: RealtimeEvent,
    receipt_type: str,
) -> None:
    action = (
        "CRITICAL_RECEIPT_ACKED"
        if receipt_type == RECEIPT_ACKED and (event.priority in {"STAT", "URGENT"} or "CRITICAL" in event.event_type)
        else f"RECEIPT_{receipt_type}"
    )
    facade.record_audit(
        actor_id=str(actor_info.get("id")),
        actor_name=str(actor_info.get("username") or actor_info.get("display_name") or ""),
        actor_role=str(session.staff_role or actor_info.get("role") or ""),
        action=action,
        resource_type="realtime_event",
        resource_id=str(event.seq),
        detail={
            "receipt_type": receipt_type,
            "terminal_code": session.terminal.terminal_code,
            "session_id": str(session.id),
            "event_type": event.event_type,
        },
    )


def _resolve_receipt_session(
    info: dict[str, Any], session_id: Any, ticket: str | None, now: datetime | None
) -> WorkstationSession:
    if not session_id:
        raise DomainError("RECEIPT_SESSION_REQUIRED", "必须提供真实工作站会话", 403)
    try:
        session = sessions.resolve_active_session(
            session_id=session_id, ticket=ticket, now=now, for_update=True
        )
    except DomainError as exc:
        raise DomainError("RECEIPT_SESSION_REQUIRED", "会话凭据无效或会话已失效", 403) from exc
    if (
        session.terminal.is_public
        or session.terminal.terminal_type in PUBLIC_TERMINAL_TYPES
        or session.staff_id is None
    ):
        raise DomainError(
            "PUBLIC_TERMINAL_RECEIPT_FORBIDDEN", "公共/匿名终端禁止提交回执", 403
        )
    if not _same_uuid(session.staff_id, info["id"]):
        raise DomainError("RECEIPT_SESSION_REQUIRED", "回执会话不属于当前员工", 403)
    if (info.get("token_version") not in (None, session.token_version)
            or info.get("role") not in (None, "", session.staff_role)):
        raise DomainError("TOKEN_REVOKED", "员工令牌已失效", 401)
    return session


def _get_receipt_event(event_seq: Any, event_id: Any) -> RealtimeEvent:
    if event_seq in (None, "") and event_id:
        external_id = str(event_id)
        event_uuid = sessions.as_uuid_or_none(external_id)
        if event_uuid is not None:
            event = RealtimeEvent.objects.filter(source_event_id=event_uuid).first()
            if event is not None:
                return event
        if not (external_id.isascii() and external_id.isdecimal()):
            raise DomainError("EVENT_NOT_FOUND", "事件不存在", 404)
        event_seq = external_id
    if event_seq in (None, ""):
        raise DomainError("EVENT_REQUIRED", "缺少 event_seq", 400)
    seq = parse_last_event_id(str(event_seq))
    event = RealtimeEvent.objects.filter(pk=seq).first()
    if event is None:
        raise DomainError("EVENT_NOT_FOUND", "事件不存在", 404)
    return event


def record_delivery_receipt(
    actor: Any,
    event_seq: Any,
    session_id: Any,
    receipt_type: str = RECEIPT_DELIVERED,
    *,
    now: datetime | None = None,
    ticket: str | None = None,
    event_id: Any = None,
) -> ReceiptDTO:
    """记录 DELIVERED/ACKED 回执；只接受真实、活跃、本人、路由匹配的员工会话。"""
    info = _actor_info(actor)
    if info is None or not info.get("is_active", True):
        raise DomainError("RECEIPT_SESSION_REQUIRED", "缺少有效员工身份", 403)
    with transaction.atomic():
        try:
            session = _resolve_receipt_session(info, session_id, ticket, now)
        except DomainError as exc:
            # 身份检查可能刚吊销会话，先提交吊销再拒绝回执。
            rejection = exc
        else:
            return _write_receipt(info, session, receipt_type, event_seq, event_id, now)
    raise rejection


def _write_receipt(
    info: dict[str, Any], session: WorkstationSession, receipt_type: str,
    event_seq: Any, event_id: Any, now: datetime | None,
) -> ReceiptDTO:
    current = now or timezone.now()
    normalized_type = str(receipt_type or "").strip().upper()
    if normalized_type not in {RECEIPT_DELIVERED, RECEIPT_ACKED}:
        raise DomainError("VALIDATION_ERROR", "receipt_type 非法", 422)
    event = _get_receipt_event(event_seq, event_id)
    if not event_matches_session(event, session):
        raise DomainError("RECEIPT_FORBIDDEN", "事件不在当前会话授权路由内", 403)
    delivered_at = current
    acked_at = None
    if normalized_type == RECEIPT_ACKED:
        delivered = EventDeliveryReceipt.objects.filter(
            event=event,
            session=session,
            receipt_type=RECEIPT_DELIVERED,
        ).first()
        if delivered is None:
            raise DomainError(
                "RECEIPT_NOT_DELIVERED", "ACKED 前必须存在同会话 DELIVERED 记录", 409
            )
        delivered_at = delivered.delivered_at
        acked_at = max(current, delivered_at) if delivered_at else current

    row, created = EventDeliveryReceipt.objects.get_or_create(
        event=event,
        session=session,
        receipt_type=normalized_type,
        defaults={
            "terminal_id": session.terminal_id,
            "staff_id": session.staff_id,
            "delivered_at": delivered_at,
            "acked_at": acked_at,
        },
    )
    if created:
        _record_audit(actor_info=info, session=session, event=event, receipt_type=normalized_type)
    return _receipt_dto(row, created=created, terminal_code=session.terminal.terminal_code)


def list_unacked_critical(
    session: WorkstationSession, *, limit: int = 100
) -> list[dict[str, Any]]:
    """返回当前会话路由可见且尚未 ACK 的危急/STAT 事件最小字段列表。"""
    return [
        {
            "event_seq": event.seq,
            "event_type": event.event_type,
            "priority": event.priority,
            "event_id": str(event.source_event_id) if event.source_event_id else None,
        }
        for event in islice(unacked_critical_events(session), max(0, int(limit)))
    ]
