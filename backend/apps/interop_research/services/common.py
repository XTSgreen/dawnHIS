"""模块 09 公共工具：身份解析、审计、摘要、策略快照与存储。"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone as dt_timezone
from typing import Any
from uuid import UUID

from django.conf import settings
from django.utils import timezone

from apps.diagnostics import facade as diagnostics
from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def digest_text(text: Any) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def digest_json(value: Any) -> str:
    return digest_text(canonical_json(value))


def utc_iso(value):
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return value.isoformat()


def now_utc():
    return timezone.now()


def parse_dt(value):
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = timezone.make_aware(parsed, dt_timezone.utc)
    return parsed


def uuid_value(value, *, code="INVALID_REQUEST_422", status=422):
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise DomainError(code, "标识格式无效", status) from exc


def uuid_or_none(value):
    if value in (None, ""):
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def actor_id(actor) -> str:
    if actor is None:
        return "system"
    if isinstance(actor, dict):
        value = actor.get("id") or actor.get("pk") or actor.get("user_id") or actor.get("staff_id")
    else:
        value = getattr(actor, "pk", None) or getattr(actor, "id", None)
    return str(value or "system")


def actor_name(actor) -> str:
    if actor is None:
        return "system"
    if isinstance(actor, dict):
        return str(actor.get("username") or actor.get("display_name") or actor.get("name") or actor_id(actor))
    return str(getattr(actor, "username", "") or getattr(actor, "display_name", "") or actor_id(actor))


def actor_role(actor) -> str:
    if actor is None:
        return "sys_admin"
    if isinstance(actor, dict):
        return str(actor.get("role") or "")
    return str(getattr(actor, "role", "") or "")


def authenticated_role(actor) -> str:
    if actor is None:
        return "system"
    raw = actor.get("id") if isinstance(actor, dict) else (
        getattr(actor, "pk", None) or getattr(actor, "id", None)
    )
    key = uuid_or_none(raw)
    if key is not None:
        try:
            snapshot = kernel.get_staff_identity_snapshot(key, include_department_code=True)
        except Exception:
            snapshot = None
        if snapshot and snapshot.get("is_active"):
            return str(snapshot.get("role") or "")
    return actor_role(actor)


def require_purge_admin(actor):
    if actor is None:
        return None
    role = authenticated_role(actor)
    if role not in {"sys_admin", "sec_auditor"}:
        raise DomainError("RES_PURGE_FORBIDDEN", "仅系统管理员或安全审计员可清理科研导出", 403)
    real_actor = {
        "id": actor_id(actor), "role": role, "username": actor_name(actor), "is_active": True,
    }
    try:
        kernel.require_permission(real_actor, "research.export.approve")
    except DomainError as exc:
        raise DomainError("RES_PURGE_FORBIDDEN", "缺少科研导出清理授权", 403) from exc
    return actor


def actor_dict(actor):
    if actor is None:
        return None
    if isinstance(actor, dict):
        return actor
    return {
        "id": actor_id(actor), "username": actor_name(actor), "role": actor_role(actor),
        "is_active": bool(getattr(actor, "is_active", True)),
        "license_no": getattr(actor, "license_no", "") or "",
        "department_id": getattr(actor, "department_id", None),
    }


def actor_from_request(request, *, required=True):
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return actor_dict(user)
    header = ""
    try:
        header = request.META.get("HTTP_AUTHORIZATION", "") or request.headers.get("Authorization", "")
    except Exception:
        header = ""
    if header:
        parts = header.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            try:
                dto = kernel.authenticate(token=parts[1])
                return {
                    "id": dto.user_id, "username": dto.username, "role": dto.role,
                    "is_active": True, "license_no": getattr(dto, "license_no", "") or "",
                }
            except Exception:
                if required:
                    raise DomainError("AUTH_REQUIRED", "需要有效访问令牌", 401)
                return None
    if required:
        raise DomainError("AUTH_REQUIRED", "需要有效访问令牌", 401)
    return None


def require_permission(actor, permission: str):
    if actor is None:
        return None
    role = actor_role(actor)
    if not role:
        raise DomainError("RES_SCOPE_DENIED", "缺少有效角色", 403)
    try:
        kernel.require_permission(actor, permission)
    except DomainError as exc:
        if exc.code == "PERMISSION_DENIED":
            raise DomainError("RES_SCOPE_DENIED", exc.message, 403, exc.detail) from exc
        raise
    return actor


GLOBAL_RESEARCH_ROLES = {"sys_admin", "sec_auditor"}


def research_actor_role(actor) -> str:
    return authenticated_role(actor) or actor_role(actor)


def can_access_export(actor, export) -> bool:
    if actor is None:
        return True
    if research_actor_role(actor) in GLOBAL_RESEARCH_ROLES:
        return True
    uid = actor_id(actor)
    return str(export.applicant_id) == uid or str(export.cohort.owner_id) == uid


def require_export_read(actor):
    if actor is None:
        return None
    try:
        return require_permission(actor, "research.export.request")
    except DomainError:
        return require_permission(actor, "research.export.approve")


def audit(actor, action: str, resource_type: str, resource_id: Any, *,
          result="SUCCESS", detail=None, purpose="CLINICAL", break_glass=False, reason=""):
    try:
        kernel.record_audit(
            actor_id=actor_id(actor), actor_name=actor_name(actor),
            actor_role=actor_role(actor) or "system", action=action,
            resource_type=resource_type, resource_id=str(resource_id or resource_type),
            result=result, purpose_of_use=purpose, break_glass=bool(break_glass),
            break_glass_reason=str(reason or "")[:200],
            detail=detail if isinstance(detail, dict) else {},
        )
    except Exception:
        # 审计通道失败不应泄露业务细节；由调用方事务决定是否回滚。
        pass


def policy_snapshot(tenant_id="default", policy_version=None):
    try:
        snap = diagnostics.policy_snapshot(str(tenant_id or "default"), policy_version)
    except Exception as exc:
        raise DomainError("RES_DEPENDENCY_UNAVAILABLE", "统一策略服务暂不可用", 503) from exc
    return snap if isinstance(snap, dict) else {"policy_version": str(snap)}


def export_storage_dir() -> str:
    configured = getattr(settings, "RESEARCH_EXPORT_DIR", "") or os.path.join(
        tempfile.gettempdir(), "dawn_research_exports",
    )
    os.makedirs(configured, exist_ok=True)
    return configured


def pseudo_salt() -> str:
    return str(getattr(settings, "RESEARCH_PSEUDO_SALT", "") or "change-me-research-salt")
