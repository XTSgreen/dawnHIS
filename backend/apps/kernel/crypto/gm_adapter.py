"""国密插件适配器：纯 Python SM3 / SM4-AEAD 与可注册 SM2 插件驱动。"""
from __future__ import annotations
import hashlib
import hmac
import os
from abc import ABC, abstractmethod
from typing import Any
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from .provider import (
    CryptoError, CryptoSuite, DigestProvider, FieldEncryptor, KeyRing, TokenSigner,
    build_field_key_ring, build_jwt_key_ring, is_production_mode,
)
from .standard import (
    StandardTokenSigner, _as_bytes, _b64, _load_ed_private, _load_ed_public, _parse_envelope,
)
# ---------------------------------------------------------------------------
# SM3（GB/T 32905-2016）
# ---------------------------------------------------------------------------
_SM3_IV = (
    0x7380166F, 0x4914B2B9, 0x172442D7, 0xDA8A0600,
    0xA96F30BC, 0x163138AA, 0xE38DEE4D, 0xB0FB0E4E,
)
def _rotl(x: int, n: int) -> int:
    n &= 31
    x &= 0xFFFFFFFF
    return ((x << n) | (x >> (32 - n))) & 0xFFFFFFFF if n else x
def sm3(data: bytes) -> bytes:
    msg = bytes(data)
    bit_len = len(msg) * 8
    msg += b"\x80" + b"\x00" * ((56 - (len(msg) + 1) % 64) % 64) + bit_len.to_bytes(8, "big")
    v = list(_SM3_IV)
    for off in range(0, len(msg), 64):
        w = [int.from_bytes(msg[off + 4 * i: off + 4 * i + 4], "big") for i in range(16)]
        for j in range(16, 68):
            x = w[j - 16] ^ w[j - 9] ^ _rotl(w[j - 3], 15)
            w.append((x ^ _rotl(x, 15) ^ _rotl(x, 23)) ^ _rotl(w[j - 13], 7) ^ w[j - 6])
        w1 = [w[j] ^ w[j + 4] for j in range(64)]
        a, b, c, d, e, f, g, h = v
        for j in range(64):
            tj = 0x79CC4519 if j < 16 else 0x7A879D8A
            ss1 = _rotl((_rotl(a, 12) + e + _rotl(tj, j % 32)) & 0xFFFFFFFF, 7)
            ss2 = ss1 ^ _rotl(a, 12)
            if j < 16:
                ff, gg = a ^ b ^ c, e ^ f ^ g
            else:
                ff = (a & b) | (a & c) | (b & c)
                gg = (e & f) | ((~e & 0xFFFFFFFF) & g)
            tt1 = (ff + d + ss2 + w1[j]) & 0xFFFFFFFF
            tt2 = (gg + h + ss1 + w[j]) & 0xFFFFFFFF
            d, c, b, a = c, _rotl(b, 9), a, tt1
            h, g, f = g, _rotl(f, 19), e
            e = (tt2 ^ _rotl(tt2, 9) ^ _rotl(tt2, 17)) & 0xFFFFFFFF
        v = [x ^ y for x, y in zip(v, (a, b, c, d, e, f, g, h))]
    return b"".join(x.to_bytes(4, "big") for x in v)
def sm3_hex(data: bytes) -> str:
    return sm3(data).hex()
def hmac_sm3(key: bytes, data: bytes) -> bytes:
    k = bytes(key)
    if len(k) > 64:
        k = sm3(k)
    k = k.ljust(64, b"\x00")
    ipad = bytes(b ^ 0x36 for b in k)
    opad = bytes(b ^ 0x5C for b in k)
    return sm3(opad + sm3(ipad + bytes(data)))
# ---------------------------------------------------------------------------
# SM4 分组密码（GB/T 32907-2016）与 SM4-CTR + HMAC-SM3 认证加密
# 规范标识统一为 SM4-AEAD（96-bit 随机 nonce + 32 字节 HMAC-SM3 tag），
# 不等同于 NIST 风格 SM4-GCM；文档与实现必须保持同一标识。
# ---------------------------------------------------------------------------
_SM4_SBOX = bytes.fromhex(
    "d690e9fecce13db716b614c228fb2c05""2b679a762abe04c3aa44132649860699"
    "9c4250f491ef987a33540b43edcfac62""e4b31ca9c908e89580df94fa758f3fa6"
    "4707a7fcf37317ba83593c19e6854fa8""686b81b27164da8bf8eb0f4b70569d35"
    "1e240e5e6358d1a225227c3b01217887""d40046579fd327524c3602e7a0c4c89e"
    "eabf8ad240c738b5a3f7f2cef96115a1""e0ae5da49b341a55ad933230f58cb1e3"
    "1df6e22e8266ca60c02923ab0d534e6f""d5db3745defd8e2f03ff6a726d6c5b51"
    "8d1baf92bbddbc7f11d95c411f105ad8""0ac13188a5cd7bbd2d74d012b8e5b4b0"
    "8969974a0c96777e65b9f109c56ec684""18f07dec3adc4d2079ee5f3ed7cb3948"
)
_SM4_FK = (0xA3B1BAC6, 0x56AA3350, 0x677D9197, 0xB27022DC)
_SM4_CK = (
    0x00070E15, 0x1C232A31, 0x383F464D, 0x545B6269, 0x70777E85, 0x8C939AA1,
    0xA8AFB6BD, 0xC4CBD2D9, 0xE0E7EEF5, 0xFC030A11, 0x181F262D, 0x343B4249,
    0x50575E65, 0x6C737A81, 0x888F969D, 0xA4ABB2B9, 0xC0C7CED5, 0xDCE3EAF1,
    0xF8FF060D, 0x141B2229, 0x30373E45, 0x4C535A61, 0x686F767D, 0x848B9299,
    0xA0A7AEB5, 0xBCC3CAD1, 0xD8DFE6ED, 0xF4FB0209, 0x10171E25, 0x2C333A41,
    0x484F565D, 0x646B7279,
)
def _sm4_tau(x: int) -> int:
    return ((_SM4_SBOX[(x >> 24) & 255] << 24) | (_SM4_SBOX[(x >> 16) & 255] << 16)
            | (_SM4_SBOX[(x >> 8) & 255] << 8) | _SM4_SBOX[x & 255])
def _sm4_l(x: int) -> int:
    return x ^ _rotl(x, 2) ^ _rotl(x, 10) ^ _rotl(x, 18) ^ _rotl(x, 24)
def _sm4_lp(x: int) -> int:
    return x ^ _rotl(x, 13) ^ _rotl(x, 23)
def _sm4_keys(key: bytes) -> list[int]:
    if len(key) != 16:
        raise CryptoError("CRYPTO_ALG_FORBIDDEN", "SM4 密钥必须为 16 字节")
    mk = [int.from_bytes(key[i * 4: i * 4 + 4], "big") for i in range(4)]
    k = [mk[i] ^ _SM4_FK[i] for i in range(4)]
    rk: list[int] = []
    for i in range(32):
        nxt = k[i] ^ _sm4_lp(_sm4_tau(k[i + 1] ^ k[i + 2] ^ k[i + 3] ^ _SM4_CK[i]))
        rk.append(nxt)
        k.append(nxt)
    return rk
def _sm4_crypt(key: bytes, block: bytes, decrypt: bool = False) -> bytes:
    if len(block) != 16:
        raise CryptoError("CRYPTO_ALG_FORBIDDEN", "SM4 分组必须为 16 字节")
    rk = _sm4_keys(key)
    if decrypt:
        rk.reverse()
    x = [int.from_bytes(block[i * 4: i * 4 + 4], "big") for i in range(4)]
    for i in range(32):
        tmp = _sm4_l(_sm4_tau(x[i + 1] ^ x[i + 2] ^ x[i + 3] ^ rk[i]))
        x.append(x[i] ^ tmp)
    return b"".join(x[35 - i].to_bytes(4, "big") for i in range(4))
def sm4_encrypt_block(key: bytes, block: bytes) -> bytes:
    return _sm4_crypt(key, block, False)
def sm4_decrypt_block(key: bytes, block: bytes) -> bytes:
    return _sm4_crypt(key, block, True)
ALG_SM4_AEAD = "SM4-AEAD"
def _derive_sm4_keys(secret: Any) -> tuple[bytes, bytes]:
    raw = _as_bytes(secret)
    return sm3(b"dawn.sm4.enc.v1\0" + raw)[:16], sm3(b"dawn.sm4.mac.v1\0" + raw)
def _ctr_xor(key16: bytes, nonce12: bytes, data: bytes) -> bytes:
    out = bytearray()
    for off in range(0, len(data), 16):
        block = nonce12 + (off // 16).to_bytes(4, "big")
        stream = sm4_encrypt_block(key16, block)
        out.extend(a ^ b for a, b in zip(data[off: off + 16], stream))
    return bytes(out)
def _sm4_mac(mac_key: bytes, kid: str, nonce: bytes, aad: bytes, ct: bytes) -> bytes:
    msg = b"v1\0" + ALG_SM4_AEAD.encode() + b"\0" + kid.encode() + b"\0" + nonce + b"\0" + aad + b"\0" + ct
    return hmac_sm3(mac_key, msg)
class SM4FieldEncryptor(FieldEncryptor):
    """SM4-CTR + HMAC-SM3 组合 AEAD，规范算法标识 SM4-AEAD；
    封装 v1:SM4-AEAD:<kid>:<nonce_b64>:<ct_and_tag_b64>（tag 为末 32 字节）。"""
    algorithm = ALG_SM4_AEAD
    def __init__(self, keyring: KeyRing) -> None:
        self.keyring = keyring
    def encrypt(self, plaintext: str, aad: bytes = b"") -> str:
        if not isinstance(plaintext, str) or not isinstance(aad, (bytes, bytearray)):
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "明文或 AAD 类型非法")
        kid, secret = self.keyring.active_key()
        enc_key, mac_key = _derive_sm4_keys(secret)
        nonce = os.urandom(12)
        ct = _ctr_xor(enc_key, nonce, plaintext.encode("utf-8"))
        tag = _sm4_mac(mac_key, kid, nonce, bytes(aad), ct)
        return f"v1:{self.algorithm}:{kid}:{_b64(nonce)}:{_b64(ct + tag)}"
    def decrypt(self, ciphertext: str, aad: bytes = b"") -> str:
        if not isinstance(aad, (bytes, bytearray)):
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "AAD 必须为字节串")
        kid, nonce, blob = _parse_envelope(ciphertext, self.algorithm)
        if len(blob) < 32:
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "SM4-AEAD 认证标签缺失")
        ct, tag = blob[:-32], blob[-32:]
        enc_key, mac_key = _derive_sm4_keys(self.keyring.get(kid))
        expected = _sm4_mac(mac_key, kid, nonce, bytes(aad), ct)
        if not hmac.compare_digest(expected, tag):
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "SM4-AEAD 认证或 AAD 校验失败")
        try:
            return _ctr_xor(enc_key, nonce, ct).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CryptoError("CRYPTO_INTEGRITY_FAILED", "SM4 明文编码非法") from exc
class SM3DigestProvider(DigestProvider):
    """SM3 摘要与 HMAC-SM3 盲索引。"""
    def __init__(self, keyring: KeyRing, *, domain: str = "dawn.blind.sm3.v1") -> None:
        self.keyring = keyring
        self.domain = domain
    def digest_hex(self, data: bytes) -> str:
        return sm3_hex(data)
    def keyed_blind_index(self, value: str, namespace: str) -> str:
        _kid, secret = self.keyring.active_key()
        msg = f"{self.domain}\0{namespace}\0{value}".encode("utf-8")
        return hmac_sm3(_as_bytes(secret), msg).hex()
# ---------------------------------------------------------------------------
# SM2 签名插件接口：外部 HSM 驱动注册 + 软件兼容测试桩（禁止生产静默降级）
# ---------------------------------------------------------------------------
SM2_SOFTWARE_COMPAT = "software_compat"
SM2_HSM_PLUGIN = "hsm_plugin"
class SM2Driver(ABC):
    provider_mode = ""
    @abstractmethod
    def sign_detached(self, data: bytes, kid: str | None = None) -> bytes: ...
    @abstractmethod
    def verify_detached(
        self, data: bytes, signature: bytes, public_key_pem: bytes | None = None
    ) -> bool: ...
class SoftwareCompatSM2Driver(SM2Driver):
    """软件兼容测试桩：实现插件契约，provider_mode=software_compat，非真机 HSM。"""
    provider_mode = SM2_SOFTWARE_COMPAT
    def __init__(self, keyring: KeyRing) -> None:
        self.keyring = keyring
    def _private(self, kid: str | None = None) -> Any:
        if kid is None:
            _kid, secret = self.keyring.active_key()
        else:
            secret = self.keyring.get(kid)
        raw = _as_bytes(secret)
        if b"BEGIN" in raw:
            return _load_ed_private(secret)
        return Ed25519PrivateKey.from_private_bytes(hashlib.sha256(raw).digest())
    def public_key_pem(self, kid: str | None = None) -> bytes:
        return self._private(kid).public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    def sign_detached(self, data: bytes, kid: str | None = None) -> bytes:
        return self._private(kid).sign(bytes(data))
    def verify_detached(
        self, data: bytes, signature: bytes, public_key_pem: bytes | None = None
    ) -> bool:
        pub = _load_ed_public(public_key_pem) if public_key_pem is not None else self._private().public_key()
        try:
            pub.verify(bytes(signature), bytes(data))
            return True
        except (InvalidSignature, ValueError):
            return False
_SM2_DRIVERS: dict[str, SM2Driver] = {}
def register_sm2_driver(name: str, driver: SM2Driver) -> None:
    if not str(name or "").strip() or not callable(getattr(driver, "sign_detached", None)) or not callable(getattr(driver, "verify_detached", None)):
        raise CryptoError("CRYPTO_ALG_FORBIDDEN", "非法 SM2 插件驱动")
    if not getattr(driver, "provider_mode", ""):
        raise CryptoError("CRYPTO_ALG_FORBIDDEN", "SM2 驱动缺少 provider_mode 标识")
    _SM2_DRIVERS[str(name).strip()] = driver
def unregister_sm2_driver(name: str) -> None:
    _SM2_DRIVERS.pop(str(name or "").strip(), None)
def get_sm2_driver(name: str | None = None) -> SM2Driver:
    key = str(name or os.environ.get("DAWN_CRYPTO_SM2_DRIVER") or SM2_SOFTWARE_COMPAT)
    if key not in _SM2_DRIVERS:
        raise CryptoError("CRYPTO_PROVIDER_UNAVAILABLE", f"SM2 插件驱动未注册: {key}", 503)
    return _SM2_DRIVERS[key]
def _ensure_driver_allowed(driver: SM2Driver) -> None:
    env = (os.environ.get("DAWN_ENV") or os.environ.get("DJANGO_ENV") or "").lower()
    require_hsm = os.environ.get("DAWN_CRYPTO_REQUIRE_HSM", "").lower() in {"1", "true", "yes"}
    if (env in {"prod", "production"} or require_hsm) and driver.provider_mode != SM2_HSM_PLUGIN:
        raise CryptoError(
            "CRYPTO_PROVIDER_UNAVAILABLE", "生产环境禁止软件兼容 SM2 驱动静默降级", 503
        )
class GMTokenSigner(TokenSigner):
    """国密套件 TokenSigner：会话 JWT 维持 HS256，detached 走已注册 SM2 插件。"""
    def __init__(self, keyring: KeyRing, driver_name: str | None = None) -> None:
        self.keyring = keyring
        self.driver_name = str(
            driver_name or os.environ.get("DAWN_CRYPTO_SM2_DRIVER") or SM2_SOFTWARE_COMPAT
        )
        self._jwt = StandardTokenSigner(keyring)
    @property
    def provider_mode(self) -> str:
        return get_sm2_driver(self.driver_name).provider_mode
    def _driver(self) -> SM2Driver:
        driver = get_sm2_driver(self.driver_name)
        _ensure_driver_allowed(driver)
        return driver
    def sign_jwt(self, payload: dict[str, Any], kid: str | None = None) -> str:
        return self._jwt.sign_jwt(payload, kid)
    def verify_jwt(self, token: str) -> dict[str, Any]:
        return self._jwt.verify_jwt(token)
    def sign_detached(self, data: bytes, kid: str | None = None) -> bytes:
        return self._driver().sign_detached(data, kid)
    def verify_detached(
        self, data: bytes, signature: bytes, public_key_pem: bytes | None = None
    ) -> bool:
        return self._driver().verify_detached(data, signature, public_key_pem)
def build_gm_suite(driver_name: str | None = None) -> CryptoSuite:
    production = is_production_mode()
    default_secret = "dawn-gm-dev-secret-change-in-production-32b"
    jwt_ring = build_jwt_key_ring(
        profile="gm_compat", default_secret=default_secret, production=production
    )
    field_ring = build_field_key_ring(
        profile="gm_compat", default_secret=default_secret,
        production=production, jwt_ring=jwt_ring,
    )
    requested = str(driver_name or os.environ.get("DAWN_CRYPTO_SM2_DRIVER") or SM2_SOFTWARE_COMPAT)
    if requested == SM2_SOFTWARE_COMPAT:
        register_sm2_driver(SM2_SOFTWARE_COMPAT, SoftwareCompatSM2Driver(jwt_ring))
    driver = get_sm2_driver(requested)
    _ensure_driver_allowed(driver)
    signer = GMTokenSigner(jwt_ring, requested)
    encryptor = SM4FieldEncryptor(field_ring)
    digest = SM3DigestProvider(field_ring)
    return CryptoSuite(
        "gm_compat", signer, encryptor, digest, field_ring,
        jwt_key_ring=jwt_ring, field_key_ring=field_ring,
    )
