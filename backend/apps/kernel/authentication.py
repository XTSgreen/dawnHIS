"""由 CryptoProvider TokenSigner 签发/校验 HS256 JWT 与 DRF JWTAuthentication。"""

from __future__ import annotations

import os
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any

import jwt
from django.conf import settings
from django.contrib.auth import get_user_model
from rest_framework.authentication import BaseAuthentication, get_authorization_header

def _domain_error(code: str, message: str, status_code: int = 401):
    from dawn_his.exceptions import DomainError

    return DomainError(code, message, status_code)


JWT_ALGORITHM = "HS256"
ACCESS_TTL_MINUTES = 30
REFRESH_TTL_HOURS = 8


@dataclass
class AuthTokenDTO:
    access_token: str
    refresh_token: str
    token_type: str
    expires_in: int
    user_id: str
    username: str
    role: str
    token_version: int
    workstation: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _now_utc() -> datetime:
    return datetime.now(dt_timezone.utc)


def _allow_legacy_no_kid(flag: bool | None) -> bool:
    if flag is not None:
        return bool(flag)
    env = os.environ.get("DAWN_JWT_ALLOW_LEGACY_NO_KID")
    if env is not None:
        return env.strip().lower() in {"1", "true", "yes", "on"}
    return bool(getattr(settings, "JWT_ALLOW_LEGACY_NO_KID", True))


def _crypto_domain_error(exc):
    text = str(exc)
    if "过期" in text or "expired" in text.lower():
        return _domain_error("TOKEN_EXPIRED", "令牌已过期", 401)
    return _domain_error("TOKEN_INVALID", "令牌签名或格式非法", 401)


def _verify_legacy_no_kid(token: str, suite) -> dict[str, Any] | None:
    """过渡窗口兼容：仅接受无 kid 的 HS256 旧令牌并匹配 ACTIVE/VERIFY_ONLY 密钥。"""
    from apps.kernel.crypto import CryptoError

    try:
        header = jwt.get_unverified_header(token)
    except jwt.InvalidTokenError:
        return None
    if header.get("alg") != JWT_ALGORITHM or header.get("kid"):
        return None
    if any(k in header for k in ("jku", "jwk", "x5u")):
        return None
    ring = suite.jwt_key_ring or suite.key_ring
    if ring is None:
        return None
    for kid, state in ring.status().items():
        if state not in {"ACTIVE", "VERIFY_ONLY"}:
            continue
        try:
            key = ring.get(kid)
        except CryptoError:
            continue
        try:
            return jwt.decode(
                token, key, algorithms=[JWT_ALGORITHM],
                options={"require": ["sub", "exp", "iat"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise _domain_error("TOKEN_EXPIRED", "令牌已过期", 401) from exc
        except jwt.InvalidTokenError:
            continue
    return None


def encode_token(
    user,
    *,
    token_type: str = "access",
    ttl_seconds: int | None = None,
) -> tuple[str, int]:
    now = _now_utc()
    if ttl_seconds is None:
        if token_type == "refresh":
            ttl_seconds = REFRESH_TTL_HOURS * 3600
        else:
            configured = int(getattr(settings, "JWT_EXPIRE_MINUTES", 30) or 30)
            ttl_seconds = min(configured, ACCESS_TTL_MINUTES) * 60
    payload = {
        "sub": str(user.id),
        "username": user.username,
        "role": user.role,
        "tv": int(getattr(user, "token_version", 0) or 0),
        "token_type": token_type,
        "jti": uuid.uuid4().hex,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
    }
    from apps.kernel.crypto import get_crypto_suite

    token = get_crypto_suite().token_signer.sign_jwt(payload)
    return token, ttl_seconds


def decode_token(
    token: str,
    *,
    expected_type: str | None = None,
    allow_legacy_no_kid: bool | None = None,
) -> dict[str, Any]:
    if not token:
        raise _domain_error("AUTH_REQUIRED", "缺少访问令牌", 401)
    from apps.kernel.crypto import CryptoError, get_crypto_suite

    suite = get_crypto_suite()
    payload: dict[str, Any] | None = None
    try:
        payload = suite.token_signer.verify_jwt(token)
    except CryptoError as exc:
        if (
            exc.code == "CRYPTO_KEY_NOT_FOUND"
            and "缺少 kid" in str(exc)
            and _allow_legacy_no_kid(allow_legacy_no_kid)
        ):
            payload = _verify_legacy_no_kid(token, suite)
        if payload is None:
            raise _crypto_domain_error(exc) from exc
    if not all(key in payload for key in ("sub", "exp", "iat")):
        raise _domain_error("TOKEN_INVALID", "令牌缺少必需声明", 401)
    if expected_type and payload.get("token_type") != expected_type:
        raise _domain_error("TOKEN_INVALID", "令牌类型不匹配", 401)
    return payload


def issue_tokens(user) -> AuthTokenDTO:
    from apps.kernel.permissions import get_workstation_config

    access, ttl = encode_token(user, token_type="access")
    refresh, _refresh_ttl = encode_token(user, token_type="refresh")
    return AuthTokenDTO(
        access_token=access,
        refresh_token=refresh,
        token_type="Bearer",
        expires_in=ttl,
        user_id=str(user.id),
        username=user.username,
        role=user.role,
        token_version=int(getattr(user, "token_version", 0) or 0),
        workstation=get_workstation_config(user.role),
    )


class JWTAuthentication(BaseAuthentication):
    """DRF 默认认证类：服务端复核 is_active / role / token_version。"""

    keyword = b"bearer"

    def authenticate(self, request):
        header = get_authorization_header(request)
        if not header:
            return None
        parts = header.split()
        if len(parts) != 2 or parts[0].lower() != self.keyword:
            raise _domain_error("TOKEN_INVALID", "Authorization 头格式非法", 401)
        token = parts[1].decode("utf-8", errors="ignore")
        payload = decode_token(token, expected_type="access")
        user_model = get_user_model()
        try:
            user = user_model.objects.get(pk=payload["sub"])
        except (user_model.DoesNotExist, ValueError, Exception) as exc:
            raise _domain_error("TOKEN_INVALID", "令牌对应账号不存在", 401) from exc
        if not user.is_active:
            raise _domain_error("TOKEN_REVOKED", "账号已停用", 401)
        if int(user.token_version or 0) != int(payload.get("tv", -1)):
            raise _domain_error("TOKEN_REVOKED", "令牌版本已失效", 401)
        if str(user.role) != str(payload.get("role")):
            raise _domain_error("TOKEN_REVOKED", "角色已变更，请重新登录", 401)
        request.auth_payload = payload
        return (user, payload)

    def authenticate_header(self, request):
        return "Bearer"
