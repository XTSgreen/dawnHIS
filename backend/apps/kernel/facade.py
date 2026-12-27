"""模块 01 唯一公开门面（供模块 02~10 依赖）。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable, Sequence, TypeVar
from django.db import connection, transaction
from django.db.models import Model
from django.utils import timezone
from apps.kernel import registry as registry
from apps.kernel.authentication import AuthTokenDTO, decode_token, issue_tokens
from apps.kernel.crypto import CryptoError, generate_ed25519_keypair, get_crypto_suite
from apps.kernel.locking import (
    LOCK_TABLE_ORDER,
    LockLevel,
    LockOrderViolationError,
    lock_one,
    lock_rows as _lock_rows,
    reset_guard_for_tests,
    service_scope,
)
from apps.kernel.models import StaffUser
from apps.kernel.permissions import (
    LICENSE_ROLES,
    ROLE_CODES,
    ROLE_WORKSTATION_CONFIG,
    assert_role_terminal_binding,
    get_workstation_config as _get_workstation_config,
    normalize_actor,
    require_license,
    require_permission,
    require_roles,
)
from apps.kernel.services.audit import (
    AuditReceiptDTO,
    AuditVerifyDTO,
    audit_chain_head,
    canonical_json,
    export_audit_slice,
    record_audit as _record_audit,
    verify_audit_chain,
)
from apps.kernel.services.auth import (
    DEMO_PASSWORD,
    DEMO_USERNAMES,
    get_staff_identity_snapshot,
    verify_staff_password,
    is_valid_department_code,
    list_active_department_codes,
    login,
    logout,
    me,
    refresh_token,
    list_demo_accounts,
)
from apps.kernel.services.break_glass import (
    BREAK_GLASS_ROLES,
    BreakGlassGrantDTO,
    assert_break_glass_read,
    create_break_glass,
    expire_break_glass,
    grant_to_dto,
    has_active_break_glass,
    list_active_break_glass_patient_refs,
    revoke_break_glass,
)
from apps.kernel.services.bootstrap import (
    bootstrap,
    build_purge_confirm_token,
    purge_demo_accounts,
    recheck_demo_cleanup,
    validate_strong_password,
    verify_production_ready,
)
from apps.kernel.services.events import (
    ActorRef,
    CommitEventsCmd,
    CommitResult,
    NewEvent,
    OutboxIntent,
    StateUpdate,
    append_event_batch,
    commit_domain_events,
    enqueue_outbox,
    load_stream,
    next_atomic_seq,
    normalize_actor_ref,
    query_state_at,
    resolve_stream_version,
)
from dawn_his.exceptions import DomainError

T = TypeVar("T")


@dataclass
class ScopeDTO:
    department_id: str | None = None
    patient_id: str | None = None
    encounter_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class ResourceRef:
    resource_type: str
    resource_id: str
    action: str = "READ"
    patient_id: str | None = None


@dataclass
class AuthorizationDecision:
    allowed: bool
    reason_code: str
    scope_digest: str


@dataclass
class StateSliceDTO:
    entity_type: str
    entity_id: str
    valid_from: str
    valid_to: str | None
    tx_from: str
    tx_to: str | None
    state_json: dict[str, Any]

    @property
    def state(self) -> dict[str, Any]:
        return self.state_json

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BreakGlassOpenCmd:
    actor: Any
    patient_ref: str
    reason: str
    ttl_minutes: int = 30
    ip_address: str | None = None
    idempotency_key: str = ""


@dataclass
class WorkstationConfigDTO:
    role: str
    display_name: str
    config_version: int
    home_route: str
    workstation_type: str
    menus: list[str]
    routes: list[str]
    permissions: list[str]
    allowed_terminal_types: list[str]
    default_terminal_code: str
    license_required: bool
    dashboard: str

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_workstation_config(role: str) -> WorkstationConfigDTO:
    config = _get_workstation_config(role)
    return WorkstationConfigDTO(**config)


def authenticate(
    token: str | None = None,
    *,
    username: str | None = None,
    password: str | None = None,
    ip_address: str | None = None,
) -> AuthTokenDTO:
    if username is not None or password is not None:
        return login(str(username or ""), str(password or ""), ip_address=ip_address)
    if token:
        payload = decode_token(token, expected_type="access")
        try:
            user = StaffUser.objects.get(pk=payload["sub"])
        except (StaffUser.DoesNotExist, ValueError) as exc:
            raise DomainError("TOKEN_INVALID", "令牌对应账号不存在", 401) from exc
        if not user.is_active:
            raise DomainError("AUTH_ACCOUNT_DISABLED", "令牌对应账号已停用", 401)
        if str(user.role) != str(payload.get("role")):
            raise DomainError("TOKEN_REVOKED", "角色已变更，请重新登录", 401)
        expected_tv = payload.get("tv", payload.get("token_version"))
        try:
            version_ok = expected_tv is not None and int(user.token_version or 0) == int(expected_tv)
        except (TypeError, ValueError):
            version_ok = False
        if not version_ok:
            raise DomainError("TOKEN_REVOKED", "令牌版本已失效", 401)
        return issue_tokens(user)
    raise DomainError("AUTH_REQUIRED", "缺少认证参数", 401)


def authorize(
    actor: Any,
    permission: str,
    scope: ScopeDTO | dict[str, Any] | None = None,
    *,
    resource: ResourceRef | None = None,
) -> AuthorizationDecision:
    digest_source = {
        "permission": permission,
        "scope": asdict(scope) if isinstance(scope, ScopeDTO) else (scope or {}),
        "resource": asdict(resource) if resource else None,
    }
    digest = hashlib.sha256(canonical_json(digest_source).encode()).hexdigest()
    try:
        normalized = normalize_actor(actor)
        require_permission(actor, permission)
        if not normalized.is_active:
            return AuthorizationDecision(False, "AUTH_ACCOUNT_DISABLED", digest)
        if scope is not None:
            scope_dept = (
                scope.department_id
                if isinstance(scope, ScopeDTO)
                else scope.get("department_id")
            )
            if (
                scope_dept
                and normalized.role != "sys_admin"
                and str(scope_dept) != str(normalized.department_id)
            ):
                return AuthorizationDecision(False, "SCOPE_DENIED", digest)
        return AuthorizationDecision(True, "OK", digest)
    except DomainError as exc:
        return AuthorizationDecision(False, exc.code, digest)


def assert_scope(actor: Any, resource: Any, action: str = "READ") -> None:
    normalized = normalize_actor(actor)
    if not normalized.is_active:
        raise DomainError("AUTH_ACCOUNT_DISABLED", "账号已停用", 401)
    if resource is None:
        raise DomainError("SCOPE_DENIED", "缺少资源范围", 403)
    res_dept = (
        resource.get("department_id")
        if isinstance(resource, dict)
        else getattr(resource, "department_id", None)
    )
    if (
        res_dept
        and normalized.role not in {"sys_admin", "sec_auditor", "ops_director"}
        and str(res_dept) != str(normalized.department_id)
    ):
        raise DomainError("SCOPE_DENIED", "跨科室访问被拒绝", 403)


def lock_rows(
    model: type[Model],
    pks: Sequence[Any],
    *,
    level: LockLevel | None = None,
    require_all: bool = True,
    nowait: bool = False,
) -> list[Model]:
    return _lock_rows(
        model,
        pks,
        level=level,
        require_all=require_all,
        nowait=nowait,
    )


def lock_staff_identity(staff_id: Any) -> None:
    lock_one(StaffUser, staff_id)


def state_as_of(
    entity_type: str,
    entity_id: str,
    valid_at: datetime,
    known_at: datetime | None = None,
) -> StateSliceDTO | None:
    row = query_state_at(entity_type, entity_id, valid_at, known_at)
    if row is None:
        return None
    return StateSliceDTO(
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        valid_from=row.valid_from.isoformat(),
        valid_to=row.valid_to.isoformat() if row.valid_to else None,
        tx_from=row.tx_from.isoformat(),
        tx_to=row.tx_to.isoformat() if row.tx_to else None,
        state_json=row.state_json,
    )


def record_audit(cmd: Any = None, **kwargs: Any) -> AuditReceiptDTO:
    return _record_audit(cmd, **kwargs)


def open_break_glass(
    cmd: BreakGlassOpenCmd | dict[str, Any] | None = None, **kwargs: Any
) -> BreakGlassGrantDTO:
    if isinstance(cmd, dict):
        data = {**cmd, **kwargs}
    elif cmd is not None:
        data = {**asdict(cmd), **kwargs}
    else:
        data = kwargs
    grant = create_break_glass(
        data.get("actor"),
        data.get("patient_ref") or data.get("patient_id"),
        data.get("reason", ""),
        ttl_minutes=int(data.get("ttl_minutes", data.get("expires_minutes", 30))),
        ip_address=data.get("ip_address"),
        idempotency_key=str(data.get("idempotency_key") or ""),
    )
    return grant_to_dto(grant)


def active_staff_actor(roles=None):
    qs = StaffUser.objects.filter(is_active=True)
    u = (qs.filter(role__in=list(roles)) if roles else qs).order_by("id").first()
    return {"id": str(u.pk), "username": u.username, "role": u.role, "is_active": True} if u else None


def check_constraints_deferred() -> None:
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


@service_scope
def run_idempotent(
    key: str, request_hash: str, fn: Callable[[], T]
) -> T:
    from apps.kernel.models import CommandReceipt

    idem = str(key or "").strip()
    if not idem:
        return fn()
    with transaction.atomic():
        existing = CommandReceipt.objects.filter(idempotency_key=idem).first()
        if existing is not None:
            if existing.request_hash != request_hash:
                raise DomainError("IDEMPOTENCY_CONFLICT", "幂等键请求摘要冲突", 409)
            payload = existing.response_json or {}
            if isinstance(payload, dict) and "result" in payload:
                return payload["result"]
            return payload
        result = fn()
        try:
            serializable = json.loads(canonical_json({"result": result}))["result"]
        except Exception:
            serializable = str(result)
        CommandReceipt.objects.create(
            idempotency_key=idem,
            scope="idempotent",
            request_hash=request_hash,
            resource_type="command",
            resource_id=idem,
            response_json={"result": serializable},
        )
        return result


__all__ = [
    "active_staff_actor", "ActorRef", "AuditReceiptDTO", "AuditVerifyDTO",
    "AuthTokenDTO", "AuthorizationDecision", "BREAK_GLASS_ROLES", "BreakGlassGrantDTO",
    "BreakGlassOpenCmd", "CommitEventsCmd", "CommitResult", "CryptoError",
    "DEMO_PASSWORD", "DEMO_USERNAMES", "DomainError", "LICENSE_ROLES",
    "LOCK_TABLE_ORDER", "LockLevel", "LockOrderViolationError", "NewEvent",
    "OutboxIntent", "ROLE_CODES", "ROLE_WORKSTATION_CONFIG", "ResourceRef",
    "ScopeDTO", "StateSliceDTO", "StateUpdate", "WorkstationConfigDTO",
    "append_event_batch", "assert_break_glass_read", "assert_role_terminal_binding", "assert_scope",
    "audit_chain_head", "authenticate", "authorize", "bootstrap",
    "build_purge_confirm_token", "check_constraints_deferred", "commit_domain_events", "create_break_glass",
    "enqueue_outbox", "expire_break_glass", "export_audit_slice", "generate_ed25519_keypair",
    "get_crypto_suite", "get_staff_identity_snapshot", "get_workstation_config", "grant_to_dto",
    "has_active_break_glass", "is_valid_department_code", "list_active_break_glass_patient_refs", "list_active_department_codes",
    "load_stream", "lock_one", "lock_rows", "lock_staff_identity",
    "logout", "list_demo_accounts", "me", "next_atomic_seq",
    "normalize_actor_ref", "open_break_glass", "purge_demo_accounts", "recheck_demo_cleanup",
    "record_audit", "refresh_token", "require_license", "require_permission",
    "require_roles", "registry", "reset_guard_for_tests", "resolve_stream_version",
    "revoke_break_glass", "state_as_of", "validate_strong_password", "verify_audit_chain",
    "verify_staff_password", "verify_production_ready",
]
