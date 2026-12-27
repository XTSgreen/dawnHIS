"""标准国际密码套件：HS256 JWT / Ed25519 detached / AES-256-GCM / SHA-256。"""
from __future__ import annotations
import base64
import hashlib
import hmac
import os
from typing import Any
import jwt
from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from .provider import (
    CryptoError, CryptoSuite, DigestProvider, FieldEncryptor, KeyRing, TokenSigner,
    build_field_key_ring, build_jwt_key_ring, is_production_mode,
)
ALG_AES_GCM = "AES-256-GCM"
ALG_HS256 = "HS256"
_PEM, _PRIV_FMT = serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8
_PUB_FMT = serialization.PublicFormat.SubjectPublicKeyInfo
def _as_bytes(secret: Any) -> bytes:
    if isinstance(secret, bytes):
        return secret
    if isinstance(secret, bytearray):
        return bytes(secret)
    if isinstance(secret, str):
        return secret.encode("utf-8")
    return str(secret).encode("utf-8")
def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")
def _parse_envelope(text: str, expected_alg: str) -> tuple[str, bytes, bytes]:
    if not isinstance(text, str):
        raise CryptoError("CRYPTO_INTEGRITY_FAILED", "密文必须为字符串")
    parts = text.split(":")
    if len(parts) != 5:
        raise CryptoError("CRYPTO_INTEGRITY_FAILED", "密文封装格式非法")
    version, alg, kid, nonce_b64, ct_b64 = parts
    if version != "v1":
        raise CryptoError("CRYPTO_ALG_FORBIDDEN", f"不支持的密文版本: {version}")
    if alg != expected_alg:
        raise CryptoError("CRYPTO_ALG_FORBIDDEN", f"禁止的密文算法: {alg}")
    if not kid:
        raise CryptoError("CRYPTO_KEY_NOT_FOUND", "密文缺少 kid")
    try:
        nonce = base64.b64decode(nonce_b64, validate=True)
        ct = base64.b64decode(ct_b64, validate=True)
    except Exception as exc:
        raise CryptoError("CRYPTO_INTEGRITY_FAILED", "密文编码非法") from exc
    if len(nonce) != 12 or len(ct) < 16:
        raise CryptoError("CRYPTO_INTEGRITY_FAILED", "密文 nonce 或认证标签长度非法")
    return kid, nonce, ct
def generate_ed25519_keypair() -> tuple[bytes, bytes]:
    """生成 Ed25519 密钥对，返回 (private_pem, public_pem)，供离线包签名复用。"""
    private = Ed25519PrivateKey.generate()
    priv = private.private_bytes(_PEM, _PRIV_FMT, serialization.NoEncryption())
    pub = private.public_key().public_bytes(_PEM, _PUB_FMT)
    return priv, pub
def _load_ed_private(value: Any) -> Ed25519PrivateKey:
    if isinstance(value, Ed25519PrivateKey):
        return value
    try:
        key = serialization.load_pem_private_key(_as_bytes(value), password=None)
    except Exception as exc:
        raise CryptoError("CRYPTO_ALG_FORBIDDEN", "非法的 Ed25519 私钥") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise CryptoError("CRYPTO_ALG_FORBIDDEN", "私钥类型非 Ed25519")
    return key
def _load_ed_public(value: Any) -> Ed25519PublicKey:
    if isinstance(value, Ed25519PublicKey):
        return value
    try:
        key = serialization.load_pem_public_key(_as_bytes(value))
    except Exception as exc:
        raise CryptoError("CRYPTO_ALG_FORBIDDEN", "非法的 Ed25519 公钥") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise CryptoError("CRYPTO_ALG_FORBIDDEN", "公钥类型非 Ed25519")
    return key
def _aes_key(secret: Any) -> bytes:
    raw = _as_bytes(secret)
    return raw if len(raw) == 32 else hashlib.sha256(raw).digest()
def _jwt_secret() -> str:
    env = os.environ.get("JWT_SECRET_KEY")
    if env:
        return env
    try:
        from django.conf import settings
        return str(
            getattr(settings, "JWT_SECRET_KEY", "")
            or getattr(settings, "SECRET_KEY", "") or "dawn-standard-dev-secret"
        )
    except Exception:
        return "dawn-standard-dev-secret"
class StandardTokenSigner(TokenSigner):
    """JWT 严格锁定 HS256；detached 非对称签名使用 Ed25519。"""
    expected_alg = ALG_HS256
    def __init__(self, keyring: KeyRing, expected_alg: str = ALG_HS256, *,
                 detached_keyring: KeyRing | None = None) -> None:
        if expected_alg != ALG_HS256:
            raise CryptoError("CRYPTO_ALG_FORBIDDEN", f"禁止的 JWT 算法: {expected_alg}")
        self.keyring = keyring
        self.detached_keyring = detached_keyring or keyring
    def _signing_key(self, ring: KeyRing, kid: str | None) -> tuple[str, Any]:
        if kid is None:
            return ring.active_key()
        key_id = str(kid)
        if key_id != ring.active_kid:
            ring.get(key_id)
            raise CryptoError("CRYPTO_ALG_FORBIDDEN", "仅允许使用 ACTIVE 密钥签发")
        return key_id, ring.get(key_id)
    def sign_jwt(self, payload: dict[str, Any], kid: str | None = None) -> str:
        key_id, key = self._signing_key(self.keyring, kid)
        try:
            return jwt.encode(dict(payload), key, algorithm=ALG_HS256, headers={"kid": key_id})
        except Exception as exc:
            raise CryptoError("CRYPTO_ALG_FORBIDDEN", "JWT 签发失败") from exc
    def verify_jwt(self, token: str) -> dict[str, Any]:
        if not isinstance(token, str) or not token:
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "令牌为空")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.InvalidTokenError as exc:
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "令牌格式非法") from exc
        alg = header.get("alg")
        if not alg or alg == "none" or alg != self.expected_alg:
            raise CryptoError("CRYPTO_ALG_FORBIDDEN", f"非法或降级的 JWT 算法: {alg}")
        if any(k in header for k in ("jku", "jwk", "x5u")):
            raise CryptoError("CRYPTO_ALG_FORBIDDEN", "禁止外部密钥头注入")
        kid = header.get("kid")
        if not kid:
            raise CryptoError("CRYPTO_KEY_NOT_FOUND", "JWT 缺少 kid 头")
        key = self.keyring.get(str(kid))
        try:
            return jwt.decode(token, key, algorithms=[self.expected_alg])
        except jwt.ExpiredSignatureError as exc:
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "令牌已过期") from exc
        except jwt.InvalidTokenError as exc:
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "JWT 验签失败") from exc
    def sign_detached(self, data: bytes, kid: str | None = None) -> bytes:
        _key_id, raw = self._signing_key(self.detached_keyring, kid)
        return _load_ed_private(raw).sign(bytes(data))
    def verify_detached(self, data: bytes, signature: bytes,
                        public_key_pem: bytes | None = None) -> bool:
        if public_key_pem is not None:
            public_key = _load_ed_public(public_key_pem)
        else:
            _key_id, raw = self.detached_keyring.active_key()
            public_key = _load_ed_private(raw).public_key()
        try:
            public_key.verify(bytes(signature), bytes(data))
            return True
        except (InvalidSignature, ValueError):
            return False
class StandardFieldEncryptor(FieldEncryptor):
    """AES-256-GCM 认证加密，密文封装 v1:AES-256-GCM:<kid>:<nonce>:<ct>。"""
    algorithm = ALG_AES_GCM
    def __init__(self, keyring: KeyRing) -> None:
        self.keyring = keyring
    def encrypt(self, plaintext: str, aad: bytes = b"") -> str:
        if not isinstance(plaintext, str) or not isinstance(aad, (bytes, bytearray)):
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "明文或 AAD 类型非法")
        kid, secret = self.keyring.active_key()
        nonce = os.urandom(12)
        ct = AESGCM(_aes_key(secret)).encrypt(nonce, plaintext.encode("utf-8"), bytes(aad))
        return f"v1:{self.algorithm}:{kid}:{_b64(nonce)}:{_b64(ct)}"
    def decrypt(self, ciphertext: str, aad: bytes = b"") -> str:
        if not isinstance(aad, (bytes, bytearray)):
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "AAD 必须为字节串")
        kid, nonce, ct = _parse_envelope(ciphertext, self.algorithm)
        secret = self.keyring.get(kid)
        try:
            raw = AESGCM(_aes_key(secret)).decrypt(nonce, ct, bytes(aad))
            return raw.decode("utf-8")
        except (InvalidTag, UnicodeDecodeError, ValueError) as exc:
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "密文认证或 AAD 校验失败") from exc
class StandardDigestProvider(DigestProvider):
    """SHA-256 摘要与 HMAC-SHA256 盲索引。"""
    def __init__(self, keyring: KeyRing, *, domain: str = "dawn.blind.v1") -> None:
        self.keyring = keyring
        self.domain = domain
    def digest_hex(self, data: bytes) -> str:
        return hashlib.sha256(bytes(data)).hexdigest()
    def keyed_blind_index(self, value: str, namespace: str) -> str:
        _kid, secret = self.keyring.active_key()
        msg = f"{self.domain}\0{namespace}\0{value}".encode("utf-8")
        return hmac.new(_as_bytes(secret), msg, hashlib.sha256).hexdigest()
def build_standard_suite() -> CryptoSuite:
    production = is_production_mode()
    default_secret = "dawn-standard-dev-secret"
    jwt_ring = build_jwt_key_ring(
        profile="standard", default_secret=default_secret, production=production
    )
    field_ring = build_field_key_ring(
        profile="standard", default_secret=default_secret,
        production=production, jwt_ring=jwt_ring,
    )
    detached_ring = None
    ed_private = os.environ.get("DAWN_ED25519_PRIVATE_KEY")
    if ed_private:
        detached_ring = KeyRing("ed-k1", {"ed-k1": ed_private})
    signer = StandardTokenSigner(jwt_ring, detached_keyring=detached_ring)
    encryptor = StandardFieldEncryptor(field_ring)
    digest = StandardDigestProvider(field_ring)
    return CryptoSuite(
        "standard", signer, encryptor, digest, field_ring,
        jwt_key_ring=jwt_ring, field_key_ring=field_ring,
    )
