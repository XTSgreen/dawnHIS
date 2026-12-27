"""终端注册、默认终端补种、工作站会话票据与心跳/吊销。"""

from __future__ import annotations

import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta
from time import sleep
from typing import Any

from django.conf import settings
from django.db import IntegrityError, OperationalError, connection, transaction
from django.utils import timezone

from apps.kernel import facade
from apps.realtime.models import (
    PUBLIC_TERMINAL_TYPES,
    TERMINAL_TYPES,
    WorkstationSession,
    WorkstationTerminal,
)
from apps.realtime.services.critical import unacked_critical_events
from apps.realtime.services.routing import session_context
from apps.realtime.services.session_identity import assert_session_identity_fresh, staff_department_code
from apps.realtime.services.session_support import (
    DEFAULT_TERMINALS,
    ROLE_ALLOWED_TERMINAL_TYPES,
    HeartbeatDTO,
    SessionTicketDTO,
    actor_fields,
    as_uuid_or_none,
    audit_action,
    hash_ticket,
    is_public_terminal,
    provision_dynamic_terminal,
    require_valid_public_department_code,
    sanitize_public_department_code,
    session_to_dict,
    terminal_to_dict,
)
from dawn_his.exceptions import DomainError


def ensure_default_terminals() -> list[WorkstationTerminal]:
    """幂等补齐 12 台标准终端，返回全部 12 台默认终端。"""
    result: list[WorkstationTerminal] = []
    with transaction.atomic():
        for code, name, terminal_type, dept in DEFAULT_TERMINALS:
            terminal, _ = WorkstationTerminal.objects.get_or_create(
                terminal_code__iexact=code,
                defaults={
                    "terminal_code": code, "name": name, "terminal_type": terminal_type,
                    "department_code": dept, "is_public": terminal_type in PUBLIC_TERMINAL_TYPES,
                },
            )
            result.append(terminal)
    return result


def enroll_terminal(
    actor: Any = None,
    terminal_code: Any = None,
    *,
    name: str | None = None,
    terminal_name: str | None = None,
    terminal_type: str | None = None,
    department_code: str = "",
    is_public: bool | None = None,
    is_active: bool = True,
    payload: dict[str, Any] | None = None,
    **kwargs: Any,
) -> WorkstationTerminal:
    """管理员注册/登记终端；terminal_code 忽略大小写唯一。"""
    if isinstance(terminal_code, dict):
        payload = terminal_code
        terminal_code = None
    if isinstance(actor, (str, uuid.UUID)):
        if terminal_code is None:
            terminal_code = str(actor)
            actor = None
    if isinstance(payload, dict):
        terminal_code = terminal_code or payload.get("terminal_code")
        name = name or payload.get("name") or payload.get("terminal_name")
        terminal_type = terminal_type or payload.get("terminal_type")
        department_code = department_code or payload.get("department_code", "")
        if is_public is None and "is_public" in payload:
            is_public = bool(payload.get("is_public"))
        if "is_active" in payload:
            is_active = bool(payload.get("is_active"))
    name = name or terminal_name or kwargs.get("terminal_name")
    terminal_type = str(terminal_type or kwargs.get("terminal_type") or "").strip().upper()
    terminal_code = str(terminal_code or "").strip()
    if not terminal_code:
        raise DomainError("TERMINAL_CODE_REQUIRED", "缺少终端编码", 400)
    if len(terminal_code) > 64:
        raise DomainError("VALIDATION_ERROR", "终端编码过长", 422)
    if terminal_type not in TERMINAL_TYPES:
        raise DomainError("INVALID_TERMINAL_TYPE", f"未知终端类型: {terminal_type}", 422)
    if actor is not None:
        facade.require_permission(actor, "terminal.manage")
    public_by_type = terminal_type in PUBLIC_TERMINAL_TYPES
    if public_by_type:
        require_valid_public_department_code(department_code)
    if WorkstationTerminal.objects.filter(terminal_code__iexact=terminal_code).exists():
        raise DomainError("TERMINAL_EXISTS", "终端编码已存在", 409)
    if is_public is None:
        is_public = public_by_type
    elif bool(is_public) != public_by_type:
        raise DomainError("INVALID_TERMINAL_TYPE", "终端类型与公共标识不一致", 422)
    terminal = WorkstationTerminal.objects.create(
        terminal_code=terminal_code,
        name=str(name or terminal_code)[:128],
        terminal_type=terminal_type,
        department_code=str(department_code or "")[:64],
        is_public=bool(is_public),
        is_active=bool(is_active),
    )
    audit_action(
        actor,
        "TERMINAL_ENROLLED",
        "realtime_terminal",
        str(terminal.id),
        {"terminal_code": terminal.terminal_code, "terminal_type": terminal_type},
    )
    return terminal


def create_workstation_session(
    actor: Any = None,
    terminal_code: str | None = None,
    *,
    terminal_id: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
    department_code: str | None = None,
    ttl_seconds: int | None = None,
    now: datetime | None = None,
    device_fingerprint: str | None = None,
) -> SessionTicketDTO:
    """签发短期高熵 SSE 票据；公共屏仅匿名，员工严格角色-终端绑定。"""
    del device_fingerprint  # 终端实例区分由专属 terminal_code 承载
    for attempt in range(4):
        try:
            return _issue_workstation_session(
                actor, terminal_code, terminal_id, department_code, ttl_seconds, now,
            )
        except OperationalError as exc:
            code = getattr(exc.__cause__, "sqlite_errorcode", 0)
            if connection.vendor != "sqlite" or (code & 0xFF) not in {
                sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
            }:
                raise
            if attempt == 3 or connection.in_atomic_block:
                raise DomainError("SESSION_CONFLICT", "终端会话并发冲突", 409) from exc
            # SQLite 共享内存的表锁会立即报错。事务退出后从终端查找开始重试。
            sleep(0.01 * (2 ** attempt))


def _issue_workstation_session(
    actor: Any, terminal_code: str | None, terminal_id: str | None,
    department_code: str | None, ttl_seconds: int | None, now: datetime | None,
) -> SessionTicketDTO:
    ensure_default_terminals()
    if terminal_code:
        terminal = WorkstationTerminal.objects.filter(
            terminal_code__iexact=str(terminal_code).strip()
        ).first()
        if terminal is None and actor_fields(actor) is not None:
            terminal = provision_dynamic_terminal(str(terminal_code).strip())
    elif terminal_id:
        terminal = WorkstationTerminal.objects.filter(pk=terminal_id).first()
    else:
        raise DomainError("TERMINAL_CODE_REQUIRED", "缺少终端编码", 400)
    if terminal is None:
        raise DomainError("TERMINAL_NOT_FOUND", "终端不存在", 404)
    if not terminal.is_active:
        raise DomainError("TERMINAL_DISABLED", "终端已停用", 403)

    info = actor_fields(actor)
    public_terminal = is_public_terminal(terminal)
    if info is None:
        if not public_terminal:
            raise DomainError("TERMINAL_FORBIDDEN", "匿名会话只能绑定公共终端", 403)
        require_valid_public_department_code(department_code)
        staff_id = None
        staff_role = ""
        department_id = None
        token_version = 0
        dept = sanitize_public_department_code(terminal.department_code)
    else:
        identity = facade.get_staff_identity_snapshot(info.get("id"), include_department_code=True)
        if identity is None:
            raise DomainError("TERMINAL_AUTH_REQUIRED", "缺少员工身份", 401)
        if not identity["is_active"]:
            raise DomainError("AUTH_ACCOUNT_DISABLED", "账号已停用", 401)
        if info.get("token_version", 0) != identity["token_version"] or info.get("role") != identity["role"]:
            raise DomainError("TOKEN_REVOKED", "员工令牌已失效", 401)
        if public_terminal:
            raise DomainError(
                "WORKSTATION_ISOLATION_VIOLATION", "员工会话不得绑定公共终端", 403
            )
        role = identity["role"]
        allowed = ROLE_ALLOWED_TERMINAL_TYPES.get(role, ())
        if terminal.terminal_type not in allowed:
            raise DomainError(
                "TERMINAL_FORBIDDEN",
                f"角色 {role} 无权绑定终端类型 {terminal.terminal_type}",
                403,
            )
        if role in {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}:
            if not str(info.get("license_no") or "").strip():
                raise DomainError("LICENSE_REQUIRED", "缺少执业资格证号", 403)
        staff_id = identity["id"]
        staff_role = role
        department_id = identity["department_id"]
        token_version = identity["token_version"]
        dept = staff_department_code(identity, terminal)

    configured_ttl = int(
        ttl_seconds
        if ttl_seconds is not None
        else getattr(settings, "REALTIME_SESSION_TTL_SECONDS", 28800)
    )
    ttl = max(300, min(configured_ttl, 28800))
    current = now or timezone.now()
    expires_at = current + timedelta(seconds=ttl)
    raw_ticket = secrets.token_urlsafe(32)
    token_hash = hash_ticket(raw_ticket)
    try:
        with transaction.atomic():
            # 更新终端行后再替换会话，使同终端签发在 PG 上串行，SQLite 写入无需从读锁升级。
            if not WorkstationTerminal.objects.filter(pk=terminal.pk, is_active=True).update(last_seen_at=current):
                raise DomainError("TERMINAL_DISABLED", "终端已停用", 403)
            WorkstationSession.objects.filter(
                terminal=terminal, revoked_at__isnull=True
            ).update(revoked_at=current, revoked_reason="REPLACED")
            session = WorkstationSession.objects.create(
                session_token=token_hash,
                terminal=terminal,
                staff_id=staff_id,
                staff_role=staff_role,
                department_id=department_id,
                department_code=dept,
                token_version=token_version,
                expires_at=expires_at,
                last_heartbeat_at=current,
            )
    except IntegrityError as exc:
        raise DomainError("SESSION_CONFLICT", "终端会话并发冲突", 409) from exc
    terminal.last_seen_at = current
    return SessionTicketDTO(
        session_id=str(session.id),
        sse_ticket=raw_ticket,
        terminal=terminal,
        active_role=staff_role,
        staff_id=str(staff_id) if staff_id else None,
        department_code=dept,
        ttl_seconds=ttl,
        expires_at=expires_at,
    )


def resolve_active_session(
    ticket: str | None = None,
    session_id: Any = None,
    *,
    now: datetime | None = None,
    for_update: bool = False,
) -> WorkstationSession:
    """按票据哈希或会话 ID 解析活跃会话，任何失效态均拒绝。"""
    candidates = WorkstationSession.objects.select_related("terminal")
    if session_id is not None:
        parsed = as_uuid_or_none(session_id)
        if parsed is None:
            raise DomainError("SESSION_INVALID", "会话标识非法", 401)
        candidates = candidates.filter(pk=parsed)
    if ticket is not None:
        candidates = candidates.filter(session_token=hash_ticket(str(ticket)))
    if session_id is None and ticket is None:
        raise DomainError("SESSION_INVALID", "缺少会话凭据", 401)
    if for_update:
        candidates = candidates.select_for_update(of=("self",))
    session = candidates.first()
    if session is None:
        raise DomainError("SESSION_INVALID", "会话凭据无效", 401)
    if session.revoked_at is not None:
        raise DomainError("SESSION_REVOKED", "会话已吊销", 401)
    if session.expires_at <= (now or timezone.now()):
        raise DomainError("SESSION_EXPIRED", "会话已过期", 401)
    if not session.terminal.is_active:
        raise DomainError("SESSION_TERMINAL_DISABLED", "终端已停用", 403)
    assert_session_identity_fresh(session)
    return session


def resolve_session(
    ticket: str | None = None,
    session_id: Any = None,
    *,
    now: datetime | None = None,
) -> WorkstationSession | None:
    try:
        return resolve_active_session(ticket=ticket, session_id=session_id, now=now)
    except DomainError:
        return None


def resolve_client_session(
    session_id: Any = None,
    ticket: str | None = None,
    *,
    staff_user: Any = None,
    now: datetime | None = None,
) -> WorkstationSession:
    authenticated = bool(getattr(staff_user, "is_authenticated", False))
    if not authenticated and not ticket:
        raise DomainError("AUTH_REQUIRED", "需要员工 JWT 或公共会话票据", 401)
    session = resolve_active_session(ticket=ticket, session_id=session_id, now=now)
    if session_context(session).is_public:
        if not ticket:
            raise DomainError("SESSION_INVALID", "公共会话需要有效票据", 401)
    else:
        if not authenticated:
            raise DomainError("AUTH_REQUIRED", "员工会话需要 JWT 认证", 401)
        if session.staff_id != staff_user.id:
            raise DomainError("SESSION_FORBIDDEN", "会话不属于当前员工", 403)
        if session.token_version != staff_user.token_version or session.staff_role != staff_user.role:
            raise DomainError("TOKEN_REVOKED", "员工令牌已失效", 401)
    return session


def touch_active_session(session: WorkstationSession, current: datetime) -> bool:
    updated = WorkstationSession.objects.filter(
        pk=session.pk, revoked_at__isnull=True, expires_at__gt=current,
        terminal__is_active=True,
    ).update(last_heartbeat_at=current)
    if updated:
        WorkstationTerminal.objects.filter(pk=session.terminal_id).update(last_seen_at=current)
    return bool(updated)


def heartbeat_session(
    session_id: Any = None,
    ticket: str | None = None,
    *,
    staff_user: Any = None,
    now: datetime | None = None,
) -> HeartbeatDTO:
    current = now or timezone.now()
    session = resolve_client_session(session_id, ticket, staff_user=staff_user, now=current)
    if not touch_active_session(session, current):
        raise DomainError("SESSION_INVALID", "会话已失效", 401)
    threshold = int(getattr(settings, "REALTIME_ONLINE_THRESHOLD_SECONDS", 90))
    cutoff = current - timedelta(seconds=threshold)
    online_count = WorkstationTerminal.objects.filter(
        is_active=True, last_seen_at__gte=cutoff
    ).count()
    total = WorkstationTerminal.objects.filter(is_active=True).count()
    unacked = sum(1 for _ in unacked_critical_events(session))
    resolve_active_session(session_id=session.pk, now=now)
    return HeartbeatDTO(
        ok=True,
        session_id=str(session.id),
        terminal_code=session.terminal.terminal_code,
        online_count=online_count,
        total_terminals=total,
        unacked_critical_count=unacked,
        server_time=current.isoformat(),
    )


def revoke_session(
    actor: Any = None,
    session_id: Any = None,
    reason: str = "",
    *,
    now: datetime | None = None,
) -> WorkstationSession | None:
    """吊销会话（管理员或会话本人）；幂等且审计。"""
    if session_id is None and actor is not None:
        if isinstance(actor, WorkstationSession):
            session_id = actor.pk
            actor = None
        elif isinstance(actor, (str, uuid.UUID)):
            session_id = actor
            actor = None
    parsed = as_uuid_or_none(session_id)
    if parsed is None:
        raise DomainError("SESSION_INVALID", "会话标识非法", 401)
    session = (
        WorkstationSession.objects.select_related("terminal").filter(pk=parsed).first()
    )
    if session is None:
        raise DomainError("SESSION_INVALID", "会话不存在", 401)
    if actor is not None:
        info = actor_fields(actor)
        if info is None:
            raise DomainError("AUTH_REQUIRED", "缺少操作者", 401)
        own = session.staff_id and str(session.staff_id) == str(info.get("id"))
        if info.get("role") != "sys_admin" and not own:
            raise DomainError("PERMISSION_DENIED", "无权吊销该会话", 403)
    current = now or timezone.now()
    if session.revoked_at is None:
        session.revoked_at = current
        session.revoked_reason = str(reason or "REVOKED")[:64]
        session.save(update_fields=["revoked_at", "revoked_reason"])
        audit_action(
            actor,
            "SESSION_REVOKED",
            "realtime_session",
            str(session.id),
            {
                "reason": session.revoked_reason,
                "terminal_code": session.terminal.terminal_code,
            },
        )
    return session
