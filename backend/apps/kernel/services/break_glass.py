"""破窗应急调阅：强制理由、限时授权、只读边界与全链路审计。"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone

from apps.kernel.locking import LockLevel, lock_rows, service_scope
from apps.kernel.models import BreakGlassGrant, OutboxEvent, StaffUser
from apps.kernel.permissions import require_license
from apps.kernel.services.audit import record_audit
from dawn_his.exceptions import DomainError

BREAK_GLASS_ROLES = {
    "outpatient_doc",
    "inpatient_doc",
    "nurse",
    "pharmacist",
    "technician",
}
PLACEHOLDER_REASONS = {"紧急", "查看", "应急", "紧急查看", "抢救", "需要", "急"}
MIN_TTL_MINUTES = 5
MAX_TTL_MINUTES = 60
MIN_REASON_LENGTH = 8


@dataclass
class BreakGlassGrantDTO:
    session_id: str
    grant_no: str
    actor_id: str
    patient_ref: str
    reason: str
    scope: str
    status: str
    expires_at: str
    revoked_at: str | None
    audit_seq: int | None
    created_at: str
    patient_id: str = ""

    def __post_init__(self) -> None:
        if not self.patient_id:
            self.patient_id = self.patient_ref

    @property
    def id(self) -> str:
        return self.session_id

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def grant_to_dto(grant: BreakGlassGrant) -> BreakGlassGrantDTO:
    return BreakGlassGrantDTO(
        session_id=str(grant.id),
        grant_no=grant.grant_no,
        actor_id=str(grant.actor_id),
        patient_ref=grant.patient_ref,
        reason=grant.reason,
        scope=grant.scope,
        status=grant.status,
        expires_at=grant.expires_at.isoformat(),
        revoked_at=grant.revoked_at.isoformat() if grant.revoked_at else None,
        audit_seq=grant.audit_seq,
        created_at=grant.created_at.isoformat(),
    )


def _resolve_actor(actor: Any) -> StaffUser:
    if isinstance(actor, StaffUser):
        return actor
    actor_id = getattr(actor, "id", None) or (
        actor.get("id") if isinstance(actor, dict) else actor
    )
    try:
        return StaffUser.objects.get(pk=actor_id)
    except Exception as exc:
        raise DomainError("AUTH_REQUIRED", "破窗操作者不存在", 401) from exc


def validate_break_glass_reason(reason: str) -> str:
    text = str(reason or "").strip()
    if not text:
        raise DomainError("BREAK_GLASS_REASON_REQUIRED", "破窗调阅必须填写具体理由", 422)
    if text in PLACEHOLDER_REASONS:
        raise DomainError(
            "BREAK_GLASS_REASON_TOO_SHORT", "破窗理由不得使用占位词", 422
        )
    if len(text) < MIN_REASON_LENGTH:
        raise DomainError(
            "BREAK_GLASS_REASON_TOO_SHORT",
            f"破窗理由去空白后不得少于 {MIN_REASON_LENGTH} 个字符",
            422,
        )
    if len(text) > 500:
        raise DomainError("BREAK_GLASS_REASON_TOO_LONG", "破窗理由不得超过 500 字符", 422)
    return text


def validate_ttl_minutes(ttl_minutes: int) -> int:
    try:
        ttl = int(ttl_minutes)
    except (TypeError, ValueError) as exc:
        raise DomainError("BREAK_GLASS_TTL_INVALID", "TTL 必须为整数分钟", 422) from exc
    if ttl < MIN_TTL_MINUTES or ttl > MAX_TTL_MINUTES:
        raise DomainError(
            "BREAK_GLASS_TTL_INVALID",
            f"破窗授权时长必须在 {MIN_TTL_MINUTES}~{MAX_TTL_MINUTES} 分钟",
            422,
        )
    return ttl


@service_scope
def create_break_glass(
    actor: Any,
    patient_ref: Any,
    reason: str,
    *,
    ttl_minutes: int = 30,
    ttl: int | None = None,
    ip_address: str | None = None,
    idempotency_key: str = "",
    now: datetime | None = None,
) -> BreakGlassGrant:
    text_reason = validate_break_glass_reason(reason)
    ttl_value = validate_ttl_minutes(ttl if ttl is not None else ttl_minutes)
    patient_text = str(patient_ref or "").strip()
    if not patient_text:
        raise DomainError("BREAK_GLASS_PATIENT_NOT_FOUND", "缺少患者标识", 404)
    user = _resolve_actor(actor)
    if not user.is_active or user.role not in BREAK_GLASS_ROLES:
        raise DomainError("BREAK_GLASS_FORBIDDEN_ROLE", "角色或账号状态禁止开立破窗", 403)
    require_license(user)
    now_dt = now or timezone.now()
    if timezone.is_naive(now_dt):
        now_dt = timezone.make_aware(now_dt, timezone.get_current_timezone())
    key = str(idempotency_key or "")

    with transaction.atomic():
        lock_rows(StaffUser, [user.pk], level=LockLevel.L0)
        user.refresh_from_db()
        if not user.is_active or user.role not in BREAK_GLASS_ROLES:
            raise DomainError("BREAK_GLASS_FORBIDDEN_ROLE", "账号状态或角色已变更", 403)
        require_license(user)
        if key:
            existing = BreakGlassGrant.objects.filter(
                actor=user, idempotency_key=key
            ).first()
            if existing is not None:
                return existing
        active = (
            BreakGlassGrant.objects.filter(
                actor=user,
                status=BreakGlassGrant.STATUS_ACTIVE,
                expires_at__gt=now_dt,
                revoked_at__isnull=True,
            )
            .order_by("-created_at")
            .first()
        )
        if active is not None:
            raise DomainError(
                "BREAK_GLASS_ACTIVE_EXISTS", "同一员工已存在生效中的破窗授权", 409
            )
        expires_at = now_dt + timedelta(minutes=ttl_value)
        grant_no = (
            f"BG-{now_dt.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8].upper()}"
        )
        grant = BreakGlassGrant.objects.create(
            grant_no=grant_no,
            actor=user,
            patient_ref=patient_text,
            reason=text_reason,
            scope="READ_ONLY",
            status=BreakGlassGrant.STATUS_ACTIVE,
            expires_at=expires_at,
            idempotency_key=key,
            created_at=now_dt,
            version=0,
        )
        receipt = record_audit(
            actor_id=str(user.id),
            actor_name=user.display_name or user.username,
            actor_role=user.role,
            action="BREAK_GLASS_OPEN",
            resource_type="patient",
            resource_id=patient_text,
            purpose_of_use="emergency_access",
            break_glass=True,
            break_glass_reason=text_reason,
            ip_address=ip_address,
            detail={
                "grant_no": grant_no,
                "ttl_minutes": ttl_value,
                "scope": "READ_ONLY",
            },
        )
        grant.audit_seq = receipt.seq
        grant.save(update_fields=["audit_seq"])
        OutboxEvent.objects.create(
            topic="security.break_glass.opened",
            aggregate_type="break_glass",
            aggregate_id=str(grant.id),
            payload_json={
                "grant_no": grant_no,
                "actor_id": str(user.id),
                "expires_at": expires_at.isoformat(),
            },
            status=OutboxEvent.STATUS_PENDING,
            retry_count=0,
            available_at=now_dt,
            created_at=now_dt,
        )
        return grant


def has_active_break_glass(
    actor: Any, patient_ref: Any, *, now: datetime | None = None
) -> bool:
    if isinstance(actor, StaffUser):
        actor_id = actor.pk
    elif isinstance(actor, dict):
        actor_id = actor.get("id") or actor.get("actor_id")
    else:
        actor_id = getattr(actor, "id", None) or actor
    if not actor_id:
        return False
    now_dt = now or timezone.now()
    if timezone.is_naive(now_dt):
        now_dt = timezone.make_aware(now_dt, timezone.get_current_timezone())
    return BreakGlassGrant.objects.filter(
        actor_id=actor_id,
        patient_ref=str(patient_ref),
        status=BreakGlassGrant.STATUS_ACTIVE,
        expires_at__gt=now_dt,
        revoked_at__isnull=True,
    ).exists()


def list_active_break_glass_patient_refs(
    actor: Any, *, now: datetime | None = None
) -> list[str]:
    if isinstance(actor, StaffUser):
        actor_id = actor.pk
    elif isinstance(actor, dict):
        actor_id = actor.get("id") or actor.get("actor_id")
    else:
        actor_id = getattr(actor, "id", None) or actor
    if not actor_id:
        return []
    now_dt = now or timezone.now()
    if timezone.is_naive(now_dt):
        now_dt = timezone.make_aware(now_dt, timezone.get_current_timezone())
    return list(
        BreakGlassGrant.objects.filter(
            actor_id=actor_id,
            status=BreakGlassGrant.STATUS_ACTIVE,
            expires_at__gt=now_dt,
            revoked_at__isnull=True,
        ).values_list("patient_ref", flat=True).distinct()
    )


def get_active_break_glass(
    actor: Any, patient_ref: Any, *, now: datetime | None = None
) -> BreakGlassGrant | None:
    if isinstance(actor, StaffUser):
        actor_id = actor.pk
    else:
        actor_id = getattr(actor, "id", None) or (
            actor.get("id") if isinstance(actor, dict) else actor
        )
    now_dt = now or timezone.now()
    return (
        BreakGlassGrant.objects.filter(
            actor_id=actor_id,
            patient_ref=str(patient_ref),
            status=BreakGlassGrant.STATUS_ACTIVE,
            expires_at__gt=now_dt,
            revoked_at__isnull=True,
        )
        .order_by("-created_at")
        .first()
    )


@service_scope
def assert_break_glass_read(
    actor: Any,
    patient_ref: Any,
    *,
    action: str = "READ",
    resource_type: str = "patient",
    resource_id: str = "",
    ip_address: str | None = None,
) -> BreakGlassGrant:
    if str(action or "").upper() != "READ":
        raise DomainError(
            "BREAK_GLASS_WRITE_DENIED", "破窗授权仅允许只读访问", 403
        )
    user = _resolve_actor(actor)
    now_dt = timezone.now()
    grant = (
        BreakGlassGrant.objects.filter(
            actor=user,
            patient_ref=str(patient_ref),
        )
        .order_by("-created_at")
        .first()
    )
    if grant is None:
        raise DomainError("BREAK_GLASS_NOT_FOUND", "无破窗授权", 404)
    if grant.revoked_at is not None or grant.status == BreakGlassGrant.STATUS_REVOKED:
        raise DomainError("BREAK_GLASS_REVOKED", "破窗授权已吊销", 403)
    if grant.status == BreakGlassGrant.STATUS_EXPIRED or grant.expires_at <= now_dt:
        if grant.status == BreakGlassGrant.STATUS_ACTIVE:
            grant.status = BreakGlassGrant.STATUS_EXPIRED
            grant.version = int(grant.version or 0) + 1
            grant.save(update_fields=["status", "version"])
        raise DomainError("BREAK_GLASS_EXPIRED", "破窗授权已过期", 403)
    if grant.patient_ref != str(patient_ref):
        raise DomainError("BREAK_GLASS_SCOPE_VIOLATION", "破窗授权患者范围不匹配", 403)
    record_audit(
        actor_id=str(user.id),
        actor_name=user.display_name or user.username,
        actor_role=user.role,
        action="BREAK_GLASS_READ",
        resource_type=resource_type,
        resource_id=str(resource_id or patient_ref),
        purpose_of_use="emergency_access",
        break_glass=True,
        break_glass_reason=grant.reason,
        ip_address=ip_address,
        detail={"grant_no": grant.grant_no, "patient_ref": grant.patient_ref},
    )
    return grant


@service_scope
def revoke_break_glass(
    actor: Any, session_id: Any, *, reason: str = ""
) -> BreakGlassGrant:
    user = _resolve_actor(actor)
    if user.role not in {"sec_auditor", "sys_admin"} and str(user.pk) != str(
        getattr(actor, "id", "")
    ):
        pass
    grant = BreakGlassGrant.objects.filter(pk=session_id).first()
    if grant is None:
        raise DomainError("BREAK_GLASS_NOT_FOUND", "破窗授权不存在", 404)
    if user.role not in {"sec_auditor", "sys_admin"} and grant.actor_id != user.pk:
        raise DomainError("BREAK_GLASS_FORBIDDEN_ROLE", "无权吊销该破窗授权", 403)
    if grant.status != BreakGlassGrant.STATUS_ACTIVE:
        raise DomainError("BREAK_GLASS_NOT_FOUND", "破窗授权已处于终态", 409)
    now_dt = timezone.now()
    with transaction.atomic():
        lock_rows(StaffUser, [user.pk], level=LockLevel.L0)
        grant.status = BreakGlassGrant.STATUS_REVOKED
        grant.revoked_at = now_dt
        grant.revoke_reason = str(reason or "")
        grant.version = int(grant.version or 0) + 1
        grant.save(
            update_fields=["status", "revoked_at", "revoke_reason", "version"]
        )
        record_audit(
            actor_id=str(user.id),
            actor_name=user.display_name or user.username,
            actor_role=user.role,
            action="BREAK_GLASS_REVOKE",
            resource_type="patient",
            resource_id=grant.patient_ref,
            purpose_of_use="emergency_access_revoke",
            break_glass=True,
            break_glass_reason=grant.reason,
            detail={"grant_no": grant.grant_no, "revoke_reason": str(reason or "")},
        )
        return grant


@service_scope
def expire_break_glass(
    now: datetime | None = None, limit: int = 200
) -> dict[str, Any]:
    now_dt = now or timezone.now()
    expired_ids: list[str] = []
    with transaction.atomic():
        qs = (
            BreakGlassGrant.objects.filter(
                status=BreakGlassGrant.STATUS_ACTIVE, expires_at__lte=now_dt
            )
            .order_by("pk")[: max(1, int(limit))]
        )
        for grant in qs:
            grant.status = BreakGlassGrant.STATUS_EXPIRED
            grant.version = int(grant.version or 0) + 1
            grant.save(update_fields=["status", "version"])
            record_audit(
                actor_id="system",
                actor_name="system",
                actor_role="system",
                action="BREAK_GLASS_EXPIRE",
                resource_type="patient",
                resource_id=grant.patient_ref,
                purpose_of_use="emergency_access_expire",
                break_glass=True,
                break_glass_reason=grant.reason,
                detail={"grant_no": grant.grant_no},
            )
            expired_ids.append(str(grant.id))
    return {"expired_count": len(expired_ids), "expired_ids": expired_ids}
