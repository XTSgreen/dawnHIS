"""生产初始化、强口令校验与演示账号清理（根治 F5-T19）。"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import string
import uuid
from typing import Any

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.utils import timezone

from apps.kernel.locking import LockLevel, lock_rows, service_scope
from apps.kernel.models import CommandReceipt, StaffUser
from apps.kernel.services.audit import canonical_json, record_audit, verify_audit_chain
from apps.kernel.services.auth import DEMO_PASSWORD, DEMO_USERNAMES
from dawn_his.exceptions import DomainError

DEMO_USERNAME_SET = frozenset(DEMO_USERNAMES)
DEFAULT_WEAK_PASSWORDS = frozenset({
    DEMO_PASSWORD, "Demo@12345", "Password@123", "Password123!",
    "Admin@123456", "DawnHis#2026", "dawnhis2026", "123456789012", "Aa1!Aa1!Aa1!",
})
MIN_PASSWORD_LENGTH = 12
RESERVED_ADMIN_USERNAMES = frozenset(DEMO_USERNAME_SET - {"sysadmin"})  # sysadmin 为生产管理员约定名
PURGE_CONFIRM_PREFIX = "PURGE-DEMO:"


def build_purge_confirm_token(operator: str, approver: str, reason: str) -> str:
    """生产模式清理演示账号的确定性双人确认令牌。"""
    material = canonical_json({
        "operator": str(getattr(operator, "username", operator) or "").strip(),
        "approver": str(getattr(approver, "username", approver) or "").strip(),
        "reason": str(reason or "").strip(),
    }).encode("utf-8")
    return f"{PURGE_CONFIRM_PREFIX}{hashlib.sha256(material).hexdigest()}"


def validate_strong_password(password: str, *, username: str | None = None) -> str:
    text = str(password or "")
    if len(text) < MIN_PASSWORD_LENGTH:
        raise DomainError("WEAK_PASSWORD", f"口令长度不得少于 {MIN_PASSWORD_LENGTH} 位", 422)
    if text in DEFAULT_WEAK_PASSWORDS or text.lower() in {p.lower() for p in DEFAULT_WEAK_PASSWORDS}:
        raise DomainError("WEAK_PASSWORD", "禁止使用默认口令或常见弱口令", 422)
    if username and text.lower() == str(username).lower():
        raise DomainError("WEAK_PASSWORD", "口令不得与用户名相同", 422)
    if not any(ch.islower() for ch in text):
        raise DomainError("WEAK_PASSWORD", "口令必须包含小写字母", 422)
    if not any(ch.isupper() for ch in text):
        raise DomainError("WEAK_PASSWORD", "口令必须包含大写字母", 422)
    if not any(ch.isdigit() for ch in text):
        raise DomainError("WEAK_PASSWORD", "口令必须包含数字", 422)
    if not any(not ch.isalnum() for ch in text):
        raise DomainError("WEAK_PASSWORD", "口令必须包含特殊字符", 422)
    return text


def _generate_strong_password() -> str:
    alphabet = string.ascii_letters + string.digits
    core = "".join(secrets.choice(alphabet) for _ in range(16))
    return f"Dh!{core}9a"


def _has_default_demo_password(user: StaffUser) -> bool:
    password = str(user.password or "")
    if not password or not password.startswith(("pbkdf2_", "argon2", "scrypt", "bcrypt")):
        return False
    return any(check_password(pwd, password) for pwd in DEFAULT_WEAK_PASSWORDS)


def _is_demo_target(user: StaffUser) -> bool:
    if bool(user.is_demo_account):
        return True
    return user.role != "sys_admin" and _has_default_demo_password(user)


def _find_demo_targets(*, active_only: bool = False) -> list[StaffUser]:
    qs = StaffUser.objects.all().order_by("pk")
    if active_only:
        qs = qs.filter(is_active=True)
    return [user for user in qs if _is_demo_target(user)]


def recheck_demo_cleanup() -> dict[str, Any]:
    """独立复查：0 活动演示账号、0 默认密码残留（只读，不改动任何账号）。"""
    active_demo = len(_find_demo_targets(active_only=True))
    residue = 0
    for user in StaffUser.objects.filter(is_active=True).only("id", "password"):
        if _has_default_demo_password(user):
            residue += 1
    result = {
        "active_demo_accounts": active_demo,
        "default_password_residue": residue,
        "ok": active_demo == 0 and residue == 0,
    }
    return result


def _validate_purge_approval(operator: Any, approver_username: str | None, *, production: bool) -> str:
    operator_name = str(getattr(operator, "username", operator) or "")
    approver_name = str(approver_username or "").strip()
    if not approver_name:
        if production:
            raise DomainError("PURGE_REQUIRES_DUAL_APPROVAL", "生产模式清理演示账号必须提供双人审批管理员", 403)
        return ""
    approver = StaffUser.objects.filter(username=approver_name).first()
    same_operator = approver_name == operator_name or (
        isinstance(operator, StaffUser) and approver is not None and approver.pk == operator.pk
    )
    if approver is None or not approver.is_active or approver.role not in {"sys_admin", "sec_auditor"} or same_operator:
        raise DomainError("PURGE_REQUIRES_DUAL_APPROVAL", "批准人必须为另一名 active 管理员，且不得与申请人相同", 403)
    return approver_name


def _assert_no_legal_hold(users: list[StaffUser]) -> None:
    held = [user.username for user in users if user.legal_hold]
    if held:
        raise DomainError("LEGAL_HOLD_ACTIVE", "存在受法律留置的账号，禁止清理", 409, {"usernames": held})


@service_scope
def purge_demo_accounts(
    operator: str = "system",
    reason: str = "",
    approver_username: str | None = None,
    *,
    confirm_token: str = "",
) -> dict[str, Any]:
    """仅停用并清除演示账号口令，绝不触碰无关独立生产管理员。"""
    reason_text = str(reason or "").strip()
    if not reason_text:
        raise DomainError("PURGE_REASON_REQUIRED", "清理演示账号必须提供非空理由", 422)
    production = not bool(getattr(settings, "DAWN_DEMO_MODE", False))
    approver_name = _validate_purge_approval(operator, approver_username, production=production)
    if production:
        expected = build_purge_confirm_token(operator, approver_name, reason_text)
        token = str(confirm_token or "")
        if not token.strip() or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
            raise DomainError(
                "invalid_confirm_token", "生产模式清理演示账号必须提供有效的双人确认令牌", 400
            )
    operator_name = str(getattr(operator, "username", operator) or "system")
    purged_usernames: list[str] = []
    with transaction.atomic():
        demo_users = _find_demo_targets()
        _assert_no_legal_hold(demo_users)
        if demo_users:
            locked = lock_rows(StaffUser, [user.pk for user in demo_users], level=LockLevel.L0)
            locked_targets = [user for user in locked if _is_demo_target(user)]
            _assert_no_legal_hold(locked_targets)
            for user in locked_targets:
                user.set_unusable_password()
                user.is_active = False
                user.bump_token_version()
                user.save(update_fields=["password", "is_active", "token_version", "version"])
                purged_usernames.append(user.username)
        record_audit(
            actor_id="system", actor_name=operator_name, actor_role="system",
            action="PURGE_DEMO_ACCOUNTS", resource_type="staff_user",
            resource_id="demo_accounts",
            detail={
                "purged_count": len(purged_usernames), "usernames": purged_usernames,
                "reason": reason_text, "approver_username": approver_name or None,
                "legal_hold_checked": True,
            },
        )
    recheck = recheck_demo_cleanup()
    if not recheck["ok"]:
        raise DomainError("DEFAULT_PASSWORD_DETECTED", "演示清理后独立复查未通过", 422, recheck)
    record_audit(
        actor_id="system", actor_name=operator_name, actor_role="system",
        action="PURGE_DEMO_RECHECK", resource_type="staff_user", resource_id="demo_accounts",
        detail={**recheck, "reason": reason_text, "approver_username": approver_name or None},
    )
    return {
        "purged_count": len(purged_usernames), "purged_usernames": purged_usernames,
        "reason": reason_text, "approver_username": approver_name or None,
        "recheck": recheck,
    }


def verify_production_ready() -> dict[str, Any]:
    checks: dict[str, Any] = {}
    checks["debug_disabled"] = not bool(getattr(settings, "DEBUG", False))
    checks["demo_mode_disabled"] = not bool(
        getattr(settings, "DAWN_DEMO_MODE", True)
    )
    recheck = recheck_demo_cleanup()
    checks["demo_accounts_cleared"] = recheck["ok"]
    try:
        chain = verify_audit_chain("DEFAULT")
        checks["audit_chain_valid"] = bool(chain.valid)
    except Exception:
        checks["audit_chain_valid"] = False
    secret = str(getattr(settings, "SECRET_KEY", "") or "")
    checks["secret_key_strong"] = len(secret) >= 32 and "insecure" not in secret
    ready = all(checks.values())
    return {"ready": ready, "checks": checks, "recheck": recheck}


def _secret_is_weak() -> bool:
    secret = str(getattr(settings, "SECRET_KEY", "") or "").strip()
    if len(secret) < 32:
        return True
    lowered = secret.lower()
    return any(
        token in lowered
        for token in ("insecure", "change-me", "changeme", "replace-with")
    )


def _require_idempotent_receipt(key: str, request_hash: str):
    if not key:
        return None
    scoped_key = f"bootstrap:{key}"
    existing = CommandReceipt.objects.filter(idempotency_key=scoped_key).first()
    if existing is None:
        return None
    if existing.request_hash != request_hash:
        raise DomainError("IDEMPOTENCY_CONFLICT", "幂等键请求摘要不一致", 409)
    return existing.response_json


def _save_receipt(key: str, request_hash: str, report: dict[str, Any]) -> None:
    if not key:
        return
    CommandReceipt.objects.create(
        idempotency_key=f"bootstrap:{key}",
        scope="bootstrap",
        request_hash=request_hash,
        resource_type="bootstrap",
        resource_id=report.get("mode", ""),
        response_json=report,
    )


@service_scope
def bootstrap(
    mode: str = "production",
    *,
    operator: str = "system",
    idempotency_key: str = "",
    force: bool = False,
    admin_username: str | None = None,
    admin_password: str | None = None,
    purge_demo: bool = False,
    reason: str = "",
    approver_username: str | None = None,
    confirm_token: str = "",
) -> dict[str, Any]:
    mode_text = str(mode or "").strip().lower()
    if mode_text not in {"demo", "production"}:
        raise DomainError("MODE_INVALID", f"未知初始化模式: {mode}", 422)

    username_text = str(admin_username or "sysadmin").strip()
    if admin_username is not None and username_text.lower() in RESERVED_ADMIN_USERNAMES:
        raise DomainError(
            "RESERVED_DEMO_USERNAME",
            f"管理员用户名不得使用保留演示账号名: {username_text}",
            422,
        )

    if mode_text == "production":
        if bool(getattr(settings, "DAWN_DEMO_MODE", True)):
            raise DomainError(
                "PRODUCTION_MODE_REQUIRES_SKIP_DEMO",
                "生产模式仍开启演示模式，请设置 DAWN_DEMO_MODE=False",
                409,
            )
        if force:
            raise DomainError(
                "BOOTSTRAP_FORCE_FORBIDDEN_IN_PROD",
                "生产环境禁止使用 --force 破坏性重建",
                403,
            )
        if _secret_is_weak():
            raise DomainError("WEAK_SECRET_KEY", "生产环境 SECRET_KEY 强度不足", 422)
        if admin_password is not None:
            validate_strong_password(admin_password, username=username_text)
        elif not StaffUser.objects.filter(username=username_text).exists():
            admin_password = _generate_strong_password()
        if not purge_demo:
            active_demo = len(_find_demo_targets(active_only=True))
            if active_demo > 0:
                raise DomainError(
                    "DEMO_SEED_FORBIDDEN_IN_PROD",
                    "生产模式存在活动演示账号，请先使用 --purge-demo 清理",
                    409,
                )
    else:
        if admin_password is not None:
            validate_strong_password(admin_password, username=username_text)
        elif not StaffUser.objects.filter(username=username_text).exists():
            admin_password = _generate_strong_password()

    request_hash = hashlib.sha256(
        canonical_json(
            {
                "mode": mode_text,
                "operator": operator,
                "admin_username": username_text,
                "purge_demo": bool(purge_demo),
            }
        ).encode("utf-8")
    ).hexdigest()
    cached = _require_idempotent_receipt(str(idempotency_key or ""), request_hash)
    if cached is not None:
        return cached

    stages: list[dict[str, Any]] = []
    purged_count = 0
    if purge_demo:
        purge_report = purge_demo_accounts(
            operator=operator,
            reason=reason,
            approver_username=approver_username,
            confirm_token=confirm_token,
        )
        purged_count = purge_report["purged_count"]
        stages.append(
            {
                "name": "PURGE_DEMO",
                "status": "DONE",
                "message": f"purged={purged_count}",
            }
        )

    admin_created = False
    admin_user = StaffUser.objects.filter(username=username_text).first()
    if admin_user is not None and mode_text == "production":
        # 已存在同名生产管理员时不擅自覆盖其口令与状态（防止误伤独立管理员）。
        pass
    else:
        with transaction.atomic():
            existing = StaffUser.objects.filter(username=username_text).first()
            if existing is not None:
                admin_user = existing
            elif admin_password is None:
                raise DomainError("WEAK_PASSWORD", "缺少管理员强口令", 422)
            else:
                admin_user = StaffUser(
                    username=username_text,
                    staff_no=f"ADM-{uuid.uuid4().hex[:12].upper()}",
                    role="sys_admin",
                    display_name="系统管理员",
                    license_no="",
                    is_active=True,
                    is_staff=True,
                    is_superuser=True,
                    is_demo_account=False,
                    must_change_password=True,
                )
                admin_user.set_password(admin_password)
                admin_user.save()
                admin_created = True
            lock_rows(StaffUser, [admin_user.pk], level=LockLevel.L0)
            record_audit(
                actor_id="system",
                actor_name=operator,
                actor_role="system",
                action="BOOTSTRAP",
                resource_type="staff_user",
                resource_id=str(admin_user.pk),
                detail={
                    "mode": mode_text,
                    "admin_created": admin_created,
                    "admin_username": username_text,
                    "purged_demo": purged_count,
                },
            )
    stages.append(
        {
            "name": "ADMIN",
            "status": "DONE",
            "message": "created" if admin_created else "existing",
        }
    )

    if mode_text == "production" or purge_demo:
        recheck = recheck_demo_cleanup()
        if not recheck["ok"]:
            raise DomainError(
                "DEFAULT_PASSWORD_DETECTED",
                "初始化后演示账号/默认口令复查失败",
                422,
                recheck,
            )
    else:
        recheck = recheck_demo_cleanup()

    readiness = verify_production_ready() if mode_text == "production" else {
        "ready": True,
        "checks": {},
        "recheck": recheck,
    }
    if mode_text == "production" and not readiness["ready"]:
        raise DomainError(
            "PRODUCTION_NOT_READY", "生产就绪检查未通过", 409, readiness
        )

    stages.append(
        {
            "name": "VERIFY",
            "status": "DONE" if readiness["ready"] else "FAILED",
            "message": "ok" if readiness["ready"] else "not_ready",
        }
    )
    stages.append({"name": "DONE", "status": "DONE", "message": "completed"})
    report: dict[str, Any] = {
        "run_id": str(uuid.uuid4()),
        "mode": mode_text,
        "operator": operator,
        "stages": stages,
        "admin_created": admin_created,
        "admin_username": username_text,
        "purged_demo_count": purged_count,
        "recheck": recheck,
        "production_ready": bool(readiness["ready"]),
        "report_hash": "",
        "created_at": timezone.now().isoformat(),
    }
    report["report_hash"] = hashlib.sha256(
        canonical_json(
            {k: v for k, v in report.items() if k != "report_hash"}
        ).encode("utf-8")
    ).hexdigest()
    with transaction.atomic():
        _save_receipt(str(idempotency_key or ""), request_hash, report)
        record_audit(
            actor_id="system",
            actor_name=operator,
            actor_role="system",
            action="BOOTSTRAP_REPORT",
            resource_type="bootstrap_run",
            resource_id=report["run_id"],
            detail={
                "mode": mode_text,
                "report_hash": report["report_hash"],
                "admin_created": admin_created,
                "purged_demo_count": purged_count,
            },
        )
    return report


purge_demo = purge_demo_accounts
