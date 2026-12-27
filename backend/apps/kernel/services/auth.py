"""认证服务：登录、令牌刷新/登出、/auth/me 与演示账号列表。"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F

from apps.kernel.authentication import (
    AuthTokenDTO,
    decode_token,
    issue_tokens,
)
from apps.kernel.models import Department, ROLE_CODES, StaffUser
from apps.kernel.permissions import get_workstation_config
from apps.kernel.services.audit import record_audit
from dawn_his.exceptions import DomainError

_DUMMY_HASH = make_password("DawnHis-Dummy-Password-Not-Real")
DEMO_PASSWORD = "DawnHis@2026"
DEMO_USERNAMES = (
    "sysadmin",
    "secauditor",
    "frontdesk",
    "outpatientdoc",
    "inpatientdoc",
    "nurse",
    "pharmacist",
    "technician",
    "opsdirector",
    "researcher",
)
_RESERVED_DEMO_USERNAMES = frozenset(DEMO_USERNAMES)


def get_staff_identity_snapshot(
    staff_id: Any, *, include_department_code: bool = False,
) -> dict[str, Any] | None:
    """从同一条查询读取会话授权所需的当前员工身份。"""
    fields = ("id", "is_active", "role", "department_id", "token_version")
    extra = {"department_code": F("department__code")} if include_department_code else {}
    try:
        return StaffUser.objects.filter(pk=staff_id).values(*fields, **extra).first()
    except ValidationError:
        return None


def is_valid_department_code(code: Any) -> bool:
    return isinstance(code, str) and bool(code) and Department.objects.filter(
        code=code, is_active=True,
    ).exists()


def list_active_department_codes() -> frozenset[str]:
    return frozenset(Department.objects.filter(is_active=True).values_list("code", flat=True))


def is_demo_mode() -> bool:
    return bool(getattr(settings, "DAWN_DEMO_MODE", False))


def _audit_login(
    user: StaffUser | None,
    *,
    username: str,
    success: bool,
    ip_address: str | None = None,
    reason: str = "",
) -> None:
    try:
        record_audit(
            actor_id=str(user.id) if user else username,
            actor_name=(user.display_name or user.username) if user else username,
            actor_role=user.role if user else "",
            action="AUTH_LOGIN",
            resource_type="staff_user",
            resource_id=str(user.id) if user else username,
            result="SUCCESS" if success else "FAILURE",
            ip_address=ip_address,
            detail={"username": username, "success": success, "reason": reason},
        )
    except Exception:
        if success:
            raise


def login(
    username: str,
    password: str,
    *,
    ip_address: str | None = None,
    client_code: str | None = None,
) -> AuthTokenDTO:
    username_text = str(username or "").strip()
    user = StaffUser.objects.filter(username=username_text).first()
    if user is None:
        check_password(str(password or ""), _DUMMY_HASH)
        _audit_login(None, username=username_text, success=False, ip_address=ip_address,
                     reason="invalid_credentials")
        raise DomainError("AUTH_INVALID_CREDENTIALS", "用户名或密码错误", 401)
    if not check_password(str(password or ""), user.password):
        _audit_login(user, username=username_text, success=False, ip_address=ip_address,
                     reason="invalid_credentials")
        raise DomainError("AUTH_INVALID_CREDENTIALS", "用户名或密码错误", 401)
    if not user.is_active:
        _audit_login(user, username=username_text, success=False, ip_address=ip_address,
                     reason="account_disabled")
        raise DomainError("AUTH_ACCOUNT_DISABLED", "账号已停用", 401)
    if user.role not in ROLE_CODES:
        raise DomainError("ROLE_UNKNOWN", f"未登记角色: {user.role}", 422)
    dto = issue_tokens(user)
    _audit_login(user, username=username_text, success=True, ip_address=ip_address,
                 reason="ok")
    if client_code:
        # 终端绑定由模块 02 会话层校验；此处仅保留调用上下文。
        dto.workstation["client_code"] = client_code
    return dto


def me(user: Any) -> dict[str, Any]:
    if not isinstance(user, StaffUser):
        raise DomainError("AUTH_REQUIRED", "未认证", 401)
    return {
        "id": str(user.id),
        "username": user.username,
        "staff_no": user.staff_no,
        "display_name": user.display_name,
        "role": user.role,
        "role_display": dict(
            (
                ("sys_admin", "系统管理员"),
                ("sec_auditor", "安全审计员"),
                ("front_desk", "前台收费"),
                ("outpatient_doc", "门诊医生"),
                ("inpatient_doc", "住院医生"),
                ("nurse", "护士"),
                ("pharmacist", "药师"),
                ("technician", "医技"),
                ("ops_director", "运营总监"),
                ("researcher", "科研人员"),
            )
        ).get(user.role, user.role),
        "department_id": str(user.department_id) if user.department_id else None,
        "license_no": user.license_no,
        "assigned_store_codes": user.assigned_store_codes or [],
        "is_active": user.is_active,
        "is_demo_account": user.is_demo_account,
        "token_version": int(user.token_version or 0),
        "must_change_password": bool(user.must_change_password),
        "workstation": get_workstation_config(user.role),
    }


def refresh_token(refresh_token: str) -> AuthTokenDTO:
    payload = decode_token(refresh_token, expected_type="refresh")
    try:
        user = StaffUser.objects.get(pk=payload["sub"])
    except StaffUser.DoesNotExist as exc:
        raise DomainError("TOKEN_INVALID", "令牌对应账号不存在", 401) from exc
    if not user.is_active:
        raise DomainError("AUTH_ACCOUNT_DISABLED", "账号已停用", 401)
    if int(user.token_version or 0) != int(payload.get("tv", -1)):
        raise DomainError("TOKEN_REVOKED", "令牌版本已失效", 401)
    if str(user.role) != str(payload.get("role")):
        raise DomainError("TOKEN_REVOKED", "角色已变更，请重新登录", 401)
    return issue_tokens(user)


def logout(user: StaffUser, *, all_devices: bool = True) -> None:
    with transaction.atomic():
        updated = StaffUser.objects.filter(pk=user.pk).update(
            token_version=F("token_version") + 1, version=F("version") + 1,
        )
        if not updated:
            raise DomainError("AUTH_REQUIRED", "账号不存在", 401)
        user.refresh_from_db(fields=["token_version", "version"])
        record_audit(
            actor_id=str(user.id),
            actor_name=user.display_name or user.username,
            actor_role=user.role,
            action="AUTH_LOGOUT",
            resource_type="staff_user",
            resource_id=str(user.id),
            detail={"all_devices": bool(all_devices)},
        )


def list_demo_accounts() -> list[dict[str, Any]]:
    if not is_demo_mode():
        raise DomainError(
            "DEMO_SEED_FORBIDDEN_IN_PROD",
            "生产模式禁止查询演示账号列表",
            409,
        )
    accounts = []
    users = StaffUser.objects.filter(
        username__in=DEMO_USERNAMES
    ) | StaffUser.objects.filter(is_demo_account=True)
    for user in users.distinct().order_by("username"):
        accounts.append(
            {
                "username": user.username,
                "role": user.role,
                "display_name": user.display_name or user.role,
                "is_active": user.is_active,
                "is_demo_account": True,
                "demo_password": DEMO_PASSWORD,
            }
        )
    return accounts


def verify_staff_password(staff_id: Any, password: str) -> bool:
    """Verify the current password without issuing tokens or changing the account."""
    try:
        row = StaffUser.objects.filter(pk=staff_id, is_active=True).values_list("password", flat=True).first()
    except ValidationError:
        row = None
    return check_password(password, row or _DUMMY_HASH) and row is not None
