"""会话服务公共常量、DTO 与序列化辅助（由 sessions.py 复用）。"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.db import IntegrityError, transaction

from apps.kernel import facade
from apps.realtime.models import PUBLIC_TERMINAL_TYPES, WorkstationSession, WorkstationTerminal
from dawn_his.exceptions import DomainError

DYNAMIC_TERMINAL_PATTERN = re.compile(r"^(?P<base>.+)-WS-(?P<fp>[0-9a-f]{8,32})$", re.I)

# 单一真相源来自 kernel.registry.terminals，经 kernel.facade 受控导出。
_TERMINALS = facade.registry.terminals
ROLE_ALLOWED_TERMINAL_TYPES: dict[str, tuple[str, ...]] = (
    _TERMINALS.ROLE_ALLOWED_TERMINAL_TYPES
)
DEFAULT_TERMINALS: tuple[tuple[str, str, str, str], ...] = (
    _TERMINALS.DEFAULT_TERMINALS
)


def actor_fields(actor: Any) -> dict[str, Any] | None:
    if actor is None:
        return None
    if isinstance(actor, dict):
        data = dict(actor)
    else:
        data = {
            "id": getattr(actor, "id", None),
            "username": getattr(actor, "username", ""),
            "role": getattr(actor, "role", ""),
            "display_name": getattr(actor, "display_name", ""),
            "is_active": getattr(actor, "is_active", True),
            "license_no": getattr(actor, "license_no", "") or "",
            "token_version": getattr(actor, "token_version", 0),
        }
    if not data.get("id") and not data.get("username"):
        return None
    return data


def audit_action(
    actor: Any,
    action: str,
    resource_type: str,
    resource_id: str,
    detail: dict[str, Any] | None = None,
) -> None:
    info = actor_fields(actor)
    if info is None:
        return
    facade.record_audit(
        actor_id=str(info.get("id") or ""),
        actor_name=str(info.get("username") or info.get("display_name") or ""),
        actor_role=str(info.get("role") or ""),
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        detail=detail or {},
    )


def hash_ticket(raw_ticket: str) -> str:
    return hashlib.sha256(raw_ticket.encode("utf-8")).hexdigest()


def require_valid_public_department_code(code: str | None) -> None:
    if code not in (None, "") and not facade.is_valid_department_code(code):
        raise DomainError("PUBLIC_DEPARTMENT_INVALID", "公共终端科室代码未登记或已停用", 422)


def sanitize_public_department_code(code: str) -> str:
    return code if facade.is_valid_department_code(code) else ""


def terminal_to_dict(terminal: WorkstationTerminal) -> dict[str, Any]:
    return {
        "id": str(terminal.id),
        "terminal_code": terminal.terminal_code,
        "name": terminal.name,
        "terminal_type": terminal.terminal_type,
        "department_code": terminal.department_code,
        "is_public": bool(terminal.is_public),
        "is_active": bool(terminal.is_active),
        "last_seen_at": (
            terminal.last_seen_at.isoformat() if terminal.last_seen_at else None
        ),
    }


def session_to_dict(session: WorkstationSession) -> dict[str, Any]:
    department_code = session.department_code
    if is_public_terminal(session.terminal):
        department_code = sanitize_public_department_code(department_code)
    return {
        "session_id": str(session.id),
        "terminal_id": str(session.terminal_id),
        "terminal_code": session.terminal.terminal_code,
        "terminal_type": session.terminal.terminal_type,
        "staff_id": str(session.staff_id) if session.staff_id else None,
        "staff_role": session.staff_role,
        "department_code": department_code,
        "expires_at": session.expires_at.isoformat(),
        "last_heartbeat_at": session.last_heartbeat_at.isoformat(),
        "revoked_at": session.revoked_at.isoformat() if session.revoked_at else None,
    }


@dataclass
class SessionTicketDTO:
    session_id: str
    sse_ticket: str
    terminal: WorkstationTerminal
    active_role: str
    staff_id: str | None
    department_code: str
    ttl_seconds: int
    expires_at: datetime
    stream_url: str = "/api/v3/realtime/stream"
    ticket_alias: str = field(default="", repr=False)

    def __getitem__(self, key: str) -> Any:
        if key == "ticket":
            return self.sse_ticket
        if key == "terminal_code":
            return self.terminal.terminal_code
        if key == "terminal_type":
            return self.terminal.terminal_type
        if key == "staff_role":
            return self.active_role
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except AttributeError:
            return default

    def to_dict(self) -> dict[str, Any]:
        terminal = terminal_to_dict(self.terminal)
        department_code = self.department_code
        if is_public_terminal(self.terminal):
            department_code = sanitize_public_department_code(department_code)
            terminal["department_code"] = sanitize_public_department_code(self.terminal.department_code)
        return {
            "session_id": self.session_id,
            "sse_ticket": self.sse_ticket,
            "ticket": self.sse_ticket,
            "terminal": terminal,
            "terminal_id": str(self.terminal.id),
            "terminal_code": self.terminal.terminal_code,
            "terminal_type": self.terminal.terminal_type,
            "active_role": self.active_role,
            "staff_id": self.staff_id,
            "department_code": department_code,
            "ttl_seconds": self.ttl_seconds,
            "expires_at": self.expires_at.isoformat(),
            "stream_url": self.stream_url,
        }


@dataclass
class HeartbeatDTO:
    ok: bool
    session_id: str
    terminal_code: str
    online_count: int
    total_terminals: int
    unacked_critical_count: int
    server_time: str

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "session_id": self.session_id,
            "terminal_code": self.terminal_code,
            "online_count": self.online_count,
            "total_terminals": self.total_terminals,
            "unacked_critical_count": self.unacked_critical_count,
            "server_time": self.server_time,
        }


def is_public_terminal(terminal: WorkstationTerminal) -> bool:
    return bool(terminal.is_public) or terminal.terminal_type in PUBLIC_TERMINAL_TYPES


def as_uuid_or_none(value: Any) -> uuid.UUID | None:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, TypeError):
        return None


def provision_dynamic_terminal(terminal_code: Any) -> WorkstationTerminal | None:
    """为同岗位多独立工作站自动登记派生终端（仅临床员工会话，公共终端不派生）。"""
    text = str(terminal_code or "").strip()
    if not text or len(text) > 64:
        return None
    match = DYNAMIC_TERMINAL_PATTERN.match(text)
    if match is None:
        return None
    base = WorkstationTerminal.objects.filter(
        terminal_code__iexact=match.group("base").strip()
    ).first()
    if base is None or is_public_terminal(base):
        return None
    existing = WorkstationTerminal.objects.filter(terminal_code__iexact=text).first()
    if existing is not None:
        return existing
    try:
        with transaction.atomic():
            return WorkstationTerminal.objects.create(
                terminal_code=text,
                name=f"{base.name}-{match.group('fp')[:8]}"[:128],
                terminal_type=base.terminal_type,
                department_code=base.department_code,
                is_public=False,
                is_active=True,
            )
    except IntegrityError:
        return WorkstationTerminal.objects.filter(terminal_code__iexact=text).first()
