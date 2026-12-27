"""密码能力分层契约：按用途拆分 TokenSigner/FieldEncryptor/DigestProvider/KeyRing。"""

from __future__ import annotations

import hashlib
import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from dawn_his.exceptions import DomainError

DEV_JWT_SECRET_PLACEHOLDER = "dev-only-insecure-jwt-secret-change-me"
INSECURE_KEY_VALUES = frozenset({
    "",
    DEV_JWT_SECRET_PLACEHOLDER,
    "dev-only-insecure-secret-key-change-me",
    "dawn-standard-dev-secret",
    "dawn-gm-dev-secret-change-in-production-32b",
    "replace-with-production-jwt-secret-key",
    "replace-with-production-secret-key",
    "change-me",
    "changeme",
})


class CryptoError(DomainError):
    """密码层统一异常（稳定错误码 + DomainError 信封）。"""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(code, message, status_code)


class TokenSigner(ABC):
    """令牌/离线包签名能力：会话 JWT 与 detached 非对称签名严格分离。"""

    @abstractmethod
    def sign_jwt(self, payload: dict[str, Any], kid: str | None = None) -> str: ...

    @abstractmethod
    def verify_jwt(self, token: str) -> dict[str, Any]: ...

    @abstractmethod
    def sign_detached(self, data: bytes, kid: str | None = None) -> bytes: ...

    @abstractmethod
    def verify_detached(
        self, data: bytes, signature: bytes, public_key_pem: bytes | None = None
    ) -> bool: ...


class FieldEncryptor(ABC):
    """字段加密能力：版本化密文封装，AAD 绑定，按 kid 轮换解密。"""

    @abstractmethod
    def encrypt(self, plaintext: str, aad: bytes = b"") -> str: ...

    @abstractmethod
    def decrypt(self, ciphertext: str, aad: bytes = b"") -> str: ...


class DigestProvider(ABC):
    """摘要与盲索引能力：审计哈希链、幂等摘要与 HMAC 盲索引。"""

    @abstractmethod
    def digest_hex(self, data: bytes) -> str: ...

    @abstractmethod
    def keyed_blind_index(self, value: str, namespace: str) -> str: ...


class KeyRing:
    """密钥环：活跃密钥 + 历史密钥；轮换后旧 kid 仅用于验签/解密，绝不回退明文。"""

    def __init__(
        self,
        active_kid: str,
        keys: dict[str, Any] | None = None,
        *,
        verify_only: set[str] | frozenset[str] = frozenset(),
        retired: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        self.keys: dict[str, Any] = dict(keys or {})
        self.verify_only: set[str] = set(verify_only)
        active = str(active_kid or "").strip()
        if not active or active not in self.keys:
            raise CryptoError("CRYPTO_KEY_NOT_FOUND", f"缺少活跃密钥: {active or '<empty>'}")
        if active in retired or active in self.verify_only:
            raise CryptoError("CRYPTO_KEY_NOT_FOUND", "活跃密钥状态非法或已停用")
        self.active_kid = active
        self._states: dict[str, str] = {}
        for kid in self.keys:
            if kid in retired:
                self._states[kid] = "RETIRED"
            elif kid == active:
                self._states[kid] = "ACTIVE"
            else:
                self._states[kid] = "VERIFY_ONLY"

    def active_key(self) -> tuple[str, Any]:
        if self._states.get(self.active_kid) != "ACTIVE":
            raise CryptoError("CRYPTO_KEY_NOT_FOUND", "当前无可用活跃密钥", 503)
        return self.active_kid, self.keys[self.active_kid]

    def get(self, kid: str) -> Any:
        key_id = str(kid or "")
        if self._states.get(key_id) == "RETIRED":
            raise CryptoError("CRYPTO_KEY_NOT_FOUND", f"密钥已停用: {key_id}")
        if key_id not in self.keys:
            raise CryptoError("CRYPTO_KEY_NOT_FOUND", f"未知密钥标识: {key_id}")
        return self.keys[key_id]

    def state_of(self, kid: str) -> str:
        return self._states.get(str(kid or ""), "UNKNOWN")

    def rotate_key(self, new_kid: str, secret: Any) -> None:
        kid = str(new_kid or "").strip()
        if not kid or kid in self.keys:
            raise CryptoError("CRYPTO_ALG_FORBIDDEN", f"非法或重复密钥标识: {kid}")
        self._states[self.active_kid] = "VERIFY_ONLY"
        self.keys[kid] = secret
        self.active_kid = kid
        self._states[kid] = "ACTIVE"

    def retire_key(self, kid: str) -> None:
        key_id = str(kid or "")
        if key_id not in self.keys:
            raise CryptoError("CRYPTO_KEY_NOT_FOUND", f"未知密钥标识: {key_id}")
        if key_id == self.active_kid:
            raise CryptoError("CRYPTO_ALG_FORBIDDEN", "禁止停用当前活跃密钥")
        self._states[key_id] = "RETIRED"

    def status(self) -> dict[str, str]:
        return dict(self._states)


@dataclass(frozen=True)
class CryptoSuite:
    profile: str
    token_signer: TokenSigner
    field_encryptor: FieldEncryptor
    digest_provider: DigestProvider
    key_ring: KeyRing
    jwt_key_ring: KeyRing | None = None
    field_key_ring: KeyRing | None = None


SUPPORTED_PROFILES = ("standard", "gm_compat")


def _setting(name: str, default: Any = "") -> Any:
    try:
        from django.conf import settings
        return getattr(settings, name, default)
    except Exception:
        return default


def is_production_mode() -> bool:
    """与 settings 保持一致：仅以 DAWN_DEMO_MODE 判定，DEBUG 不影响生产密钥校验。"""
    return not bool(_setting("DAWN_DEMO_MODE", False))


def _secret_text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="ignore")
    return str(value)


def _parse_kid_list(raw: str | None) -> set[str]:
    return {item.strip() for item in str(raw or "").split(",") if item.strip()}


def _parse_key_map(raw: str, env_name: str) -> tuple[dict[str, str], dict[str, str]]:
    try:
        data = json.loads(raw)
    except Exception as exc:
        raise CryptoError(
            "CRYPTO_KEY_MISSING", f"{env_name} 必须为合法 JSON 映射", 500
        ) from exc
    if not isinstance(data, dict) or not data:
        raise CryptoError("CRYPTO_KEY_MISSING", f"{env_name} 必须为非空 JSON 对象", 500)
    keys: dict[str, str] = {}
    statuses: dict[str, str] = {}
    for raw_kid, entry in data.items():
        kid = str(raw_kid or "").strip()
        if not kid:
            raise CryptoError("CRYPTO_KEY_MISSING", f"{env_name} 含空 kid", 500)
        status: Any = None
        if isinstance(entry, dict):
            secret = entry.get("secret", entry.get("key", entry.get("value")))
            status = entry.get("status", entry.get("state", entry.get("mode")))
        else:
            secret = entry
        secret_text = _secret_text(secret).strip() if secret is not None else ""
        if not secret_text:
            raise CryptoError(
                "CRYPTO_KEY_MISSING", f"{env_name} 密钥 {kid} 缺少有效密钥值", 500
            )
        keys[kid] = secret_text
        if status is not None:
            state = str(status).strip().lower()
            if state not in {"active", "verify_only", "retired"}:
                raise CryptoError(
                    "CRYPTO_ALG_FORBIDDEN", f"{env_name} 密钥 {kid} 状态非法: {state}"
                )
            statuses[kid] = state
    return keys, statuses


def _assert_strong_keys(keys: dict[str, str], env_name: str) -> None:
    for kid, secret in keys.items():
        if secret.strip() in INSECURE_KEY_VALUES:
            raise CryptoError(
                "CRYPTO_KEY_MISSING",
                f"生产环境 {env_name} 密钥 {kid} 命中开发默认占位值，拒绝启动",
                500,
            )


def _ring_from_config(
    keys: dict[str, str],
    statuses: dict[str, str],
    active_env: str,
    env_name: str,
) -> KeyRing:
    active = str(os.environ.get(active_env, "") or "").strip()
    marked_active = [kid for kid, state in statuses.items() if state == "active"
                     and kid in keys]
    if len(marked_active) > 1:
        raise CryptoError("CRYPTO_KEY_NOT_FOUND", f"{env_name} 存在多个 active 密钥")
    if marked_active:
        if active and active != marked_active[0]:
            raise CryptoError(
                "CRYPTO_KEY_NOT_FOUND",
                f"{active_env} 与 {env_name} active 状态标记不一致",
            )
        active = marked_active[0]
    if not active:
        if len(keys) == 1:
            active = next(iter(keys))
        else:
            raise CryptoError(
                "CRYPTO_KEY_NOT_FOUND", f"缺少活跃密钥配置 {active_env}"
            )
    if active not in keys:
        raise CryptoError("CRYPTO_KEY_NOT_FOUND", f"活跃密钥 {active} 不在 {env_name}")
    retired = {kid for kid, state in statuses.items() if state == "retired" and kid in keys}
    verify_only = {kid for kid, state in statuses.items()
                   if state == "verify_only" and kid in keys}
    prefix = env_name[:-5] if env_name.endswith("_KEYS") else env_name
    retired |= _parse_kid_list(os.environ.get(f"{prefix}_RETIRED_KIDS", "")) & set(keys)
    verify_only |= _parse_kid_list(
        os.environ.get(f"{prefix}_VERIFY_ONLY_KIDS", "")
    ) & set(keys)
    return KeyRing(active, keys, verify_only=verify_only, retired=retired)


def resolve_legacy_secret(profile_default: str) -> str:
    env = os.environ.get("JWT_SECRET_KEY")
    if env is not None and env.strip():
        return env.strip()
    value = str(_setting("JWT_SECRET_KEY", "") or "").strip()
    if value:
        return value
    secret_key = str(_setting("SECRET_KEY", "") or "").strip()
    return secret_key or profile_default


def build_jwt_key_ring(*, profile: str, default_secret: str, production: bool) -> KeyRing:
    """按用途构造 JWT 密钥环：优先多版本 JSON 配置，生产禁止占位/缺钥。"""
    raw = os.environ.get("DAWN_CRYPTO_JWT_KEYS", "").strip()
    if raw:
        keys, statuses = _parse_key_map(raw, "DAWN_CRYPTO_JWT_KEYS")
        if production:
            _assert_strong_keys(keys, "DAWN_CRYPTO_JWT_KEYS")
        return _ring_from_config(
            keys, statuses, "DAWN_CRYPTO_JWT_ACTIVE_KID", "DAWN_CRYPTO_JWT_KEYS"
        )
    env_secret = os.environ.get("JWT_SECRET_KEY")
    if env_secret is not None and env_secret.strip():
        secret = env_secret.strip()
    else:
        secret = str(_setting("JWT_SECRET_KEY", "") or "").strip()
    if production:
        if not secret or secret in INSECURE_KEY_VALUES:
            raise CryptoError(
                "CRYPTO_KEY_MISSING",
                "生产环境缺少独立 JWT 密钥配置（DAWN_CRYPTO_JWT_KEYS 或非默认 JWT_SECRET_KEY）",
                500,
            )
    if not secret:
        secret = resolve_legacy_secret(default_secret)
    return KeyRing("k1", {"k1": secret})


def build_field_key_ring(
    *,
    profile: str,
    default_secret: str,
    production: bool,
    jwt_ring: KeyRing,
) -> KeyRing:
    """按用途构造字段加密密钥环，强制与 JWT 密钥字符串完全隔离。"""
    raw = os.environ.get("DAWN_CRYPTO_FIELD_KEYS", "").strip()
    if raw:
        keys, statuses = _parse_key_map(raw, "DAWN_CRYPTO_FIELD_KEYS")
        if production:
            _assert_strong_keys(keys, "DAWN_CRYPTO_FIELD_KEYS")
        ring = _ring_from_config(
            keys, statuses, "DAWN_CRYPTO_FIELD_ACTIVE_KID", "DAWN_CRYPTO_FIELD_KEYS"
        )
    else:
        field_legacy = (
            os.environ.get("DAWN_CRYPTO_FIELD_KEY", "").strip()
            or os.environ.get(
                "DAWN_CRYPTO_STANDARD_KEY" if profile == "standard" else "DAWN_CRYPTO_GM_KEY",
                "",
            ).strip()
        )
        if field_legacy:
            if production and field_legacy in INSECURE_KEY_VALUES:
                raise CryptoError(
                    "CRYPTO_KEY_MISSING",
                    "生产环境字段加密密钥命中开发默认占位值，拒绝启动",
                    500,
                )
            ring = KeyRing("k1", {"k1": field_legacy})
        elif production:
            raise CryptoError(
                "CRYPTO_KEY_MISSING",
                "生产环境缺少独立字段加密密钥配置 DAWN_CRYPTO_FIELD_KEYS",
                500,
            )
        else:
            base = resolve_legacy_secret(default_secret)
            digest = hashlib.sha256(
                f"dawn.field-key.v1\0{profile}\0{base}".encode("utf-8")
            ).hexdigest()
            ring = KeyRing("k1", {"k1": digest})
    jwt_secrets = {_secret_text(value) for value in jwt_ring.keys.values()}
    field_secrets = {_secret_text(value) for value in ring.keys.values()}
    if jwt_secrets & field_secrets:
        raise CryptoError(
            "CRYPTO_KEY_REUSE_FORBIDDEN",
            "JWT 密钥与字段加密密钥禁止共用同一密钥字符串",
            500,
        )
    return ring


def get_crypto_suite(profile: str | None = None) -> CryptoSuite:
    """按显式 profile 或 DAWN_CRYPTO_PROFILE 构建套件；非法值直接拒绝，绝不降级。"""
    raw = profile if profile is not None else os.environ.get("DAWN_CRYPTO_PROFILE", "standard")
    name = str(raw or "").strip().lower()
    if name == "standard":
        from .standard import build_standard_suite

        return build_standard_suite()
    if name == "gm_compat":
        from .gm_adapter import build_gm_suite

        return build_gm_suite()
    raise CryptoError(
        "CRYPTO_PROFILE_INVALID", f"不支持的密码套件 profile: {name or '<empty>'}", 500
    )
