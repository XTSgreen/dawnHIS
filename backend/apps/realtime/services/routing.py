"""实时事件可见范围与会话路由上下文。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from apps.realtime.models import PUBLIC_TERMINAL_TYPES
from apps.realtime.sanitizer import PHARMACY_EVENTS, PUBLIC_ALLOWED_EVENTS

_SYSTEM_EVENT_PREFIXES = ("SYSTEM_", "TERMINAL_", "SECURITY_")
COLLAB_ROLES = frozenset({"front_desk", "pharmacist", "technician"})
COLLAB_TERMINAL_TYPES = frozenset({
    "CASHIER", "PHARMACY", "PHARMACY_SCREEN", "LIS_TECH", "PACS_TECH",
})
COLLAB_EVENT_TYPES = frozenset({
    "ORDER_ACTIVATED", "ORDER_STOPPED", "ORDER_DISCONTINUED", "ORDER_CANCELLED",
    "ORDER_REVIEWED", "MEDICATION_DISPENSED", "PHARMACY_CALLED",
})
COLLAB_EVENT_PREFIXES = ("CHARGE_", "REFUND_", "SETTLEMENT_", "SPECIMEN_")
TECH_ROLES = frozenset({"technician"})
TECH_TERMINAL_TYPES = frozenset({"LIS_TECH", "PACS_TECH"})


def _is_collab_event(event_type: str) -> bool:
    return event_type in COLLAB_EVENT_TYPES or event_type.startswith(COLLAB_EVENT_PREFIXES)


def _is_collab_session(ctx: Any) -> bool:
    return (
        ctx.staff_role in COLLAB_ROLES
        or ctx.terminal_type in COLLAB_TERMINAL_TYPES
    )


def _is_tech_report_collab(ctx: Any, event_type: str, target_roles: list[str], target_tt: list[str]) -> bool:
    """仅医技岗位/终端允许跨科接收 REPORT_RELEASED 刷新。"""
    if event_type != "REPORT_RELEASED":
        return False
    session_tech = ctx.staff_role in TECH_ROLES or ctx.terminal_type in TECH_TERMINAL_TYPES
    target_tech = any(role in TECH_ROLES for role in target_roles) or any(
        tt in TECH_TERMINAL_TYPES for tt in target_tt
    )
    return session_tech and target_tech


def _collab_target_hit(ctx: Any, target_roles: list[str], target_tt: list[str]) -> bool:
    return bool(
        (ctx.staff_role and ctx.staff_role in target_roles)
        or (ctx.terminal_type and ctx.terminal_type in target_tt)
    )


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def session_context(session: Any) -> SimpleNamespace:
    """把模型/DTO/dict 统一成路由与脱敏所需的会话上下文。"""
    terminal = _get(session, "terminal", None)
    terminal_code = _get(session, "terminal_code", None) or _get(terminal, "terminal_code", "")
    terminal_type = _get(session, "terminal_type", None) or _get(terminal, "terminal_type", "")
    if not terminal_type:
        terminal_type = getattr(terminal, "terminal_type", "") or ""
    is_public = _get(session, "is_public", None)
    if is_public is None and terminal is not None:
        is_public = getattr(terminal, "is_public", None)
    if is_public is None:
        is_public = terminal_type in PUBLIC_TERMINAL_TYPES
    session_pk = _get(session, "id", None) or _get(session, "session_id", None)
    staff_id = _get(session, "staff_id", None)
    staff_role = _get(session, "staff_role", None) or _get(session, "active_role", "") or ""
    return SimpleNamespace(
        id=str(session_pk) if session_pk else None,
        session_id=str(session_pk) if session_pk else None,
        terminal_code=str(terminal_code or ""),
        terminal_type=str(terminal_type or ""),
        is_public=bool(is_public) or str(terminal_type or "") in PUBLIC_TERMINAL_TYPES,
        staff_id=str(staff_id) if staff_id else None,
        staff_role=str(staff_role or ""),
        department_code=str(_get(session, "department_code", "") or ""),
    )


def event_matches_session(event: Any, session: Any) -> bool:
    """fail-closed 路由授权：每会话仅接收授权路由内事件，公共屏仅白名单。"""
    ctx = session_context(session)
    event_type = str(_get(event, "event_type", "") or "").strip().upper()
    is_public_safe = bool(_get(event, "is_public_safe", False))
    target_tt = [str(x) for x in (_get(event, "target_terminal_types", []) or [])]
    target_roles = [str(x) for x in (_get(event, "target_roles", []) or [])]
    target_staffs = [
        str(x).lower() for x in (_get(event, "target_staff_ids", []) or [])
    ]
    event_dept = str(_get(event, "department_code", "") or "")
    target_depts = _get(event, "target_departments", [])

    if ctx.is_public:
        if (
            ctx.terminal_type == "PHARMACY_SCREEN" and _is_collab_event(event_type)
            and target_tt and ctx.terminal_type in target_tt
        ):
            return True
        if not is_public_safe or event_type not in PUBLIC_ALLOWED_EVENTS:
            return False
        if event_type in PHARMACY_EVENTS:
            if ctx.terminal_type not in {"PHARMACY_SCREEN", "KIOSK"}:
                return False
        elif ctx.terminal_type not in {"QUEUE_SCREEN", "KIOSK"}:
            return False
        if target_tt and ctx.terminal_type not in target_tt:
            return False
        return True

    # 公共屏事件仅投递公共终端与明确协同的药学工作站，临床终端不接收。
    if is_public_safe or event_type in PUBLIC_ALLOWED_EVENTS:
        if not (
            event_type in {"PHARMACY_CALLED", "MEDICATION_DISPENSED"}
            and ctx.staff_role == "pharmacist"
            and _collab_target_hit(ctx, target_roles, target_tt)
        ):
            return False
    if not ctx.staff_id:
        return False
    system_event = event_type.startswith(_SYSTEM_EVENT_PREFIXES)
    if ctx.staff_role == "sys_admin" and (
        not system_event or "CRITICAL_VALUE" in event_type or "PATIENT" in event_type
    ):
        return False
    if target_depts is None and not event_dept and not system_event:
        return False
    if target_depts is not None and not isinstance(target_depts, (list, tuple, set, frozenset)):
        return False
    collab_event = _is_collab_event(event_type) and _is_collab_session(ctx)
    tech_report = _is_tech_report_collab(ctx, event_type, target_roles, target_tt)
    collab_exempt = (
        (collab_event or tech_report)
        and _collab_target_hit(ctx, target_roles, target_tt)
    )
    if event_dept and event_dept != ctx.department_code and not collab_exempt:
        return False
    if target_depts and ctx.department_code not in target_depts:
        return False
    if target_tt and ctx.terminal_type not in target_tt:
        if not (collab_exempt and ctx.staff_role and ctx.staff_role in target_roles):
            return False
    if target_staffs and ctx.staff_id.lower() in target_staffs:
        return True
    if target_roles and ctx.staff_role in target_roles:
        return True
    if target_tt and ctx.terminal_type in target_tt:
        return True
    if (target_tt or target_depts or event_dept) and not target_roles and not target_staffs:
        return True
    return False
