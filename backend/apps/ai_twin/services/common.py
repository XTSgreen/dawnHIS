"""模块 08 服务公共工具：鉴权、摘要、时间、审计与幂等。"""

from __future__ import annotations

import hashlib
import json
import time
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from django.utils import timezone

from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from ..dto import canonical_json, jsonable, sha256_digest

ADMIN_ROLES = {"sys_admin", "ops_director"}
AUDITOR_ROLES = {"sec_auditor"}
CLINICAL_ROLES = {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}
CLINICAL_CONFIRM_ROLES = {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}


def error(code: str, message: str, status: int = 409, detail=None):
    raise DomainError(code, message, status, detail)


def actor_info(actor: Any) -> dict[str, Any]:
    if actor is None:
        error("AUTH_REQUIRED", "需要有效员工身份", 401)
    if isinstance(actor, dict):
        raw_id = actor.get("id") or actor.get("pk")
        role = str(actor.get("role") or "")
        name = str(actor.get("display_name") or actor.get("username") or "staff")
        username = str(actor.get("username") or name)
        dept = actor.get("department_id")
        active = actor.get("is_active", True)
    else:
        raw_id = getattr(actor, "pk", None) or getattr(actor, "id", None)
        role = str(getattr(actor, "role", "") or "")
        name = str(getattr(actor, "display_name", "") or getattr(actor, "username", "") or "staff")
        username = str(getattr(actor, "username", "") or name)
        dept = getattr(actor, "department_id", None)
        active = getattr(actor, "is_active", True)
    try:
        actor_id = raw_id if isinstance(raw_id, UUID) else UUID(str(raw_id))
    except (TypeError, ValueError, AttributeError) as exc:
        error("AUTH_REQUIRED", "需要有效员工身份", 401)
        raise exc
    if not active:
        error("AUTH_ACCOUNT_DISABLED", "账号已停用", 401)
    return {
        "id": actor_id, "id_str": str(actor_id), "role": role, "name": name,
        "username": username, "department_id": str(dept) if dept else "",
    }


def require_permission(actor: Any, permission: str, scope: dict | None = None) -> dict:
    info = actor_info(actor)
    decision = kernel.authorize(actor, permission, scope or {})
    if not decision.allowed:
        if decision.reason_code == "SCOPE_DENIED":
            error("AI_SCOPE_DENIED", "无权访问该范围", 403)
        if decision.reason_code in {"AUTH_ACCOUNT_DISABLED"}:
            error(decision.reason_code, "账号不可用", 401)
        if decision.reason_code == "PERMISSION_DENIED":
            error("AI_SCOPE_DENIED", f"缺少权限 {permission}", 403)
        error("AUTH_REQUIRED", "鉴权失败", 401)
    return info


def tenant_id_for(actor_info_or_actor: Any) -> UUID:
    if isinstance(actor_info_or_actor, dict) and "id" in actor_info_or_actor and "role" in actor_info_or_actor:
        raw = actor_info_or_actor.get("department_id") or actor_info_or_actor.get("id")
    else:
        info = actor_info(actor_info_or_actor)
        raw = info.get("department_id") or info.get("id")
    try:
        return raw if isinstance(raw, UUID) else UUID(str(raw))
    except (TypeError, ValueError, AttributeError):
        return UUID(int=0)


def request_digest(value: Any, *, purpose: str = "ai_twin") -> str:
    return sha256_digest(value, purpose=purpose)


def now_utc():
    return timezone.now()


def ms_elapsed(start: float) -> int:
    return max(0, int(round((time.perf_counter() - start) * 1000)))


def parse_decimal(value, *, field="数值", code="INVALID_REQUEST_422", status=422,
                  minimum=None, maximum=None) -> Decimal:
    if value is None or isinstance(value, bool):
        error(code, f"{field}无效", status)
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        error(code, f"{field}无效", status)
    if not number.is_finite():
        error(code, f"{field}必须为有限数值", status)
    if minimum is not None and number < Decimal(str(minimum)):
        error(code, f"{field}低于下限", status)
    if maximum is not None and number > Decimal(str(maximum)):
        error(code, f"{field}超过上限", status)
    return number


def parse_int(value, *, field="整数", code="INVALID_REQUEST_422", status=422,
              minimum=None, maximum=None) -> int:
    if isinstance(value, bool) or value is None:
        error(code, f"{field}无效", status)
    try:
        number = int(value)
    except (TypeError, ValueError):
        error(code, f"{field}无效", status)
    if isinstance(value, float) and value != number:
        error(code, f"{field}必须为整数", status)
    if isinstance(value, str) and str(number) != value.strip():
        error(code, f"{field}必须为整数", status)
    if minimum is not None and number < minimum:
        error(code, f"{field}低于下限", status)
    if maximum is not None and number > maximum:
        error(code, f"{field}超过上限", status)
    return number


def text_value(value, *, field="文本", max_length=256, required=True,
               code="INVALID_REQUEST_422", status=422) -> str:
    if value is None:
        text = ""
    elif isinstance(value, str):
        text = value.strip()
    else:
        error(code, f"{field}必须为字符串", status)
        text = ""
    if len(text) > max_length:
        error(code, f"{field}过长", status)
    if required and not text:
        error(code, f"{field}不能为空", status)
    return text


def audit(actor: dict | Any, action: str, *, resource_type: str, resource_id: Any,
          detail: dict | None = None, result: str = "SUCCESS") -> None:
    info = actor if isinstance(actor, dict) and "role" in actor and "id" in actor else actor_info(actor)
    kernel.record_audit(
        actor_id=info["id_str"], actor_name=info["name"], actor_role=info["role"],
        action=action, resource_type=resource_type, resource_id=str(resource_id),
        result=result, detail=jsonable(detail or {}),
    )


def emit_outbox_and_audit(actor: dict | Any, *, stream_type: str, stream_id: Any,
                          event_type: str, payload: dict, action: str,
                          resource_type: str, resource_id: Any,
                          detail: dict | None = None) -> None:
    info = actor if isinstance(actor, dict) and "role" in actor and "id" in actor else actor_info(actor)
    safe_payload = jsonable(payload)
    kernel.commit_domain_events(
        kernel.ActorRef(id=info["id_str"], name=info["name"], role=info["role"]),
        kernel.CommitEventsCmd(
            idempotency_key="", stream_type=stream_type, stream_id=str(stream_id),
            events=[kernel.NewEvent(event_type, safe_payload)],
            outbox=[kernel.OutboxIntent(event_type, safe_payload, aggregate_type=stream_type,
                                        aggregate_id=str(stream_id))],
        ),
    )
    audit(info, action, resource_type=resource_type, resource_id=resource_id,
          detail=detail or safe_payload)


__all__ = [
    "ADMIN_ROLES", "AUDITOR_ROLES", "CLINICAL_CONFIRM_ROLES", "CLINICAL_ROLES",
    "actor_info", "audit", "canonical_json", "emit_outbox_and_audit", "error",
    "jsonable", "ms_elapsed", "now_utc", "parse_decimal", "parse_int",
    "request_digest", "require_permission", "tenant_id_for", "text_value",
]
