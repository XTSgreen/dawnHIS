"""CryptoProvider 分层契约、国密适配器与安全负例测试。"""

from __future__ import annotations

import base64
import json
import time

import jwt
import pytest
from django.test import override_settings

from apps.kernel import facade
from apps.kernel.authentication import decode_token, encode_token
from apps.kernel.models import StaffUser
from apps.kernel.crypto import (
    CryptoError, KeyRing, SM2Driver, SM2_HSM_PLUGIN, SM2_SOFTWARE_COMPAT,
    SM3DigestProvider, SM4FieldEncryptor, SoftwareCompatSM2Driver,
    StandardDigestProvider, StandardFieldEncryptor, StandardTokenSigner,
    build_gm_suite, generate_ed25519_keypair, get_crypto_suite, sm3_hex,
    sm4_decrypt_block, sm4_encrypt_block,
)
from apps.kernel.crypto.gm_adapter import (
    GMTokenSigner, register_sm2_driver, unregister_sm2_driver,
)
from dawn_his.exceptions import DomainError

_JWT_SECRET = "J" * 64
_SM3_ABC = "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
_SM3_ABCD = "debe9ff92275b8a138604889c18e5a4d6fdb70e5387e5765293dcba39c0c5732"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


class _FakeHSMDriver(SM2Driver):
    provider_mode = SM2_HSM_PLUGIN

    def __init__(self, ring: KeyRing) -> None:
        self.inner = SoftwareCompatSM2Driver(ring)

    def sign_detached(self, data: bytes, kid: str | None = None) -> bytes:
        return self.inner.sign_detached(data, kid)

    def verify_detached(
        self, data: bytes, signature: bytes, public_key_pem: bytes | None = None
    ) -> bool:
        return self.inner.verify_detached(data, signature, public_key_pem)


def test_jwt_hs256_and_algorithm_confusion_rejections() -> None:
    signer = StandardTokenSigner(KeyRing("k1", {"k1": _JWT_SECRET}))
    payload = {
        "sub": "staff-1", "role": "sys_admin",
        "iat": int(time.time()), "exp": int(time.time()) + 300,
    }
    token = signer.sign_jwt(payload)
    assert signer.verify_jwt(token)["sub"] == "staff-1"
    header = jwt.get_unverified_header(token)
    assert header["alg"] == "HS256" and header["kid"] == "k1"
    none_token = (
        _b64(b'{"alg":"none","typ":"JWT","kid":"k1"}') + "."
        + _b64(b'{"sub":"attacker","role":"sys_admin"}') + "."
    )
    with pytest.raises(CryptoError) as exc:
        signer.verify_jwt(none_token)
    assert exc.value.code == "CRYPTO_ALG_FORBIDDEN"
    for alg in ("HS512", "RS256"):
        other = jwt.encode(payload, _JWT_SECRET, algorithm="HS512", headers={"kid": "k1"})
        parts = other.split(".")
        parts[0] = _b64(f'{{"alg":"{alg}","kid":"k1","typ":"JWT"}}'.encode())
        with pytest.raises(CryptoError) as exc:
            signer.verify_jwt(".".join(parts))
        assert exc.value.code == "CRYPTO_ALG_FORBIDDEN"
    ghost = jwt.encode(payload, _JWT_SECRET, algorithm="HS256", headers={"kid": "ghost"})
    with pytest.raises(CryptoError) as exc:
        signer.verify_jwt(ghost)
    assert exc.value.code == "CRYPTO_KEY_NOT_FOUND"
    no_kid = jwt.encode(payload, _JWT_SECRET, algorithm="HS256")
    with pytest.raises(CryptoError) as exc:
        signer.verify_jwt(no_kid)
    assert exc.value.code == "CRYPTO_KEY_NOT_FOUND"
    h, _p, s = token.split(".")
    tampered = f"{h}.{_b64(b'{\"sub\":\"root\",\"role\":\"sys_admin\"}')}.{s}"
    with pytest.raises(CryptoError) as exc:
        signer.verify_jwt(tampered)
    assert exc.value.code == "CRYPTO_INTEGRITY_FAILED"
    with pytest.raises(CryptoError) as exc:
        StandardTokenSigner(KeyRing("k1", {"k1": _JWT_SECRET}), expected_alg="RS256")
    assert exc.value.code == "CRYPTO_ALG_FORBIDDEN"


def test_ed25519_detached_signing_and_tamper_rejection() -> None:
    private_pem, public_pem = generate_ed25519_keypair()
    signer = StandardTokenSigner(KeyRing("ed-k1", {"ed-k1": private_pem}))
    data = b"airgap-manifest-canonical-v1"
    signature = signer.sign_detached(data)
    assert isinstance(signature, bytes) and len(signature) == 64
    assert signer.verify_detached(data, signature, public_pem) is True
    assert signer.verify_detached(data, signature) is True
    tampered = bytearray(signature)
    tampered[0] ^= 0x01
    assert signer.verify_detached(data, bytes(tampered), public_pem) is False
    assert signer.verify_detached(data + b"!", signature, public_pem) is False


def test_aes_gcm_versioned_aad_and_key_rotation() -> None:
    ring = KeyRing("k1", {"k1": b"1" * 32})
    encryptor = StandardFieldEncryptor(ring)
    aad = b"tenant:t1|field:id_card"
    c1 = encryptor.encrypt("110101199001011234", aad)
    c2 = encryptor.encrypt("110101199001011234", aad)
    assert c1.startswith("v1:AES-256-GCM:k1:")
    assert c1 != c2
    assert encryptor.decrypt(c1, aad) == "110101199001011234"
    with pytest.raises(CryptoError) as exc:
        encryptor.decrypt(c1, b"tenant:t2|field:id_card")
    assert exc.value.code == "CRYPTO_INTEGRITY_FAILED"
    forged = c1.replace("v1:AES-256-GCM:", "v1:AES-128-GCM:", 1)
    with pytest.raises(CryptoError) as exc:
        encryptor.decrypt(forged, aad)
    assert exc.value.code == "CRYPTO_ALG_FORBIDDEN"
    old_ct = encryptor.encrypt("old-secret", aad)
    ring.rotate_key("k2", b"2" * 32)
    new_ct = encryptor.encrypt("new-secret", aad)
    assert new_ct.startswith("v1:AES-256-GCM:k2:")
    assert ring.state_of("k1") == "VERIFY_ONLY" and ring.state_of("k2") == "ACTIVE"
    assert encryptor.decrypt(old_ct, aad) == "old-secret"
    assert encryptor.decrypt(new_ct, aad) == "new-secret"
    parts = new_ct.split(":")
    raw = bytearray(base64.b64decode(parts[4]))
    raw[0] ^= 0x01
    parts[4] = base64.b64encode(bytes(raw)).decode("ascii")
    with pytest.raises(CryptoError) as exc:
        encryptor.decrypt(":".join(parts), aad)
    assert exc.value.code == "CRYPTO_INTEGRITY_FAILED"
    parts = new_ct.split(":")
    parts[2] = "ghost"
    with pytest.raises(CryptoError) as exc:
        encryptor.decrypt(":".join(parts), aad)
    assert exc.value.code == "CRYPTO_KEY_NOT_FOUND"


def test_standard_digest_and_blind_index() -> None:
    digest = StandardDigestProvider(KeyRing("k1", {"k1": "blind-secret"}))
    assert digest.digest_hex(b"abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    first = digest.keyed_blind_index("13800138000", "phone")
    assert first == digest.keyed_blind_index("13800138000", "phone")
    assert first != digest.keyed_blind_index("13800138000", "mrn")
    assert len(first) == 64


def test_sm3_standard_vectors() -> None:
    assert sm3_hex(b"abc") == _SM3_ABC
    assert sm3_hex(b"abcd" * 16) == _SM3_ABCD
    provider = SM3DigestProvider(KeyRing("k1", {"k1": "gm-blind"}))
    assert provider.digest_hex(b"abc") == _SM3_ABC
    assert len(provider.keyed_blind_index("张三", "patient_name")) == 64


def test_sm4_block_vector_and_aead_rotation() -> None:
    key = bytes.fromhex("0123456789abcdeffedcba9876543210")
    ciphertext = sm4_encrypt_block(key, key)
    assert ciphertext.hex() == "681edf34d206965e86b3e94f536e4246"
    assert sm4_decrypt_block(key, ciphertext) == key
    ring = KeyRing("k1", {"k1": "gm-root-secret"})
    encryptor = SM4FieldEncryptor(ring)
    aad = b"tenant:t1|field:phone"
    c1 = encryptor.encrypt("13800138000", aad)
    c2 = encryptor.encrypt("13800138000", aad)
    assert c1.startswith("v1:SM4-AEAD:k1:") and c1 != c2
    assert encryptor.decrypt(c1, aad) == "13800138000"
    with pytest.raises(CryptoError) as exc:
        encryptor.decrypt(c1, b"wrong-aad")
    assert exc.value.code == "CRYPTO_INTEGRITY_FAILED"
    parts = c1.split(":")
    raw = bytearray(base64.b64decode(parts[4]))
    raw[-1] ^= 0x01
    parts[4] = base64.b64encode(bytes(raw)).decode("ascii")
    with pytest.raises(CryptoError) as exc:
        encryptor.decrypt(":".join(parts), aad)
    assert exc.value.code == "CRYPTO_INTEGRITY_FAILED"
    with pytest.raises(CryptoError) as exc:
        encryptor.decrypt(c1.replace("SM4-AEAD", "AES-256-GCM", 1), aad)
    assert exc.value.code == "CRYPTO_ALG_FORBIDDEN"
    old_ct = encryptor.encrypt("old-gm", aad)
    ring.rotate_key("k2", "gm-root-secret-2")
    new_ct = encryptor.encrypt("new-gm", aad)
    assert new_ct.startswith("v1:SM4-AEAD:k2:")
    assert encryptor.decrypt(old_ct, aad) == "old-gm"
    assert encryptor.decrypt(new_ct, aad) == "new-gm"


def test_sm2_plugin_registration_and_interop() -> None:
    driver = _FakeHSMDriver(KeyRing("h1", {"h1": "hsm-root-secret"}))
    register_sm2_driver("test_hsm_batch3", driver)
    try:
        suite = build_gm_suite("test_hsm_batch3")
        signer = suite.token_signer
        assert signer.provider_mode == SM2_HSM_PLUGIN
        data = b"referral-assertion-v1"
        signature = signer.sign_detached(data, "h1")
        public_pem = driver.inner.public_key_pem("h1")
        assert signer.verify_detached(data, signature, public_pem) is True
        bad = bytearray(signature)
        bad[-1] ^= 0x01
        assert signer.verify_detached(data, bytes(bad), public_pem) is False
        token = signer.sign_jwt({"sub": "staff-1"})
        assert signer.verify_jwt(token)["sub"] == "staff-1"
    finally:
        unregister_sm2_driver("test_hsm_batch3")
    signer = GMTokenSigner(KeyRing("k1", {"k1": "secret"}), "missing_hsm_driver")
    with pytest.raises(CryptoError) as exc:
        signer.sign_detached(b"no-fallback")
    assert exc.value.code == "CRYPTO_PROVIDER_UNAVAILABLE"


def test_software_compat_blocked_in_production(monkeypatch) -> None:
    suite = build_gm_suite()
    assert suite.token_signer.provider_mode == SM2_SOFTWARE_COMPAT
    monkeypatch.setenv("DAWN_ENV", "production")
    with pytest.raises(CryptoError) as exc:
        suite.token_signer.sign_detached(b"must-not-downgrade")
    assert exc.value.code == "CRYPTO_PROVIDER_UNAVAILABLE"
    assert exc.value.status_code == 503


def test_profiles_and_invalid_profile_never_fallback(monkeypatch) -> None:
    monkeypatch.delenv("DAWN_CRYPTO_PROFILE", raising=False)
    standard = get_crypto_suite()
    assert standard.profile == "standard"
    assert standard.field_encryptor.encrypt("x").startswith("v1:AES-256-GCM:")
    monkeypatch.setenv("DAWN_CRYPTO_PROFILE", "gm_compat")
    gm_suite = get_crypto_suite()
    assert gm_suite.profile == "gm_compat"
    assert gm_suite.field_encryptor.encrypt("x").startswith("v1:SM4-AEAD:")
    assert gm_suite.digest_provider.digest_hex(b"abc") == _SM3_ABC
    for bad in ("unknown", "", "standard_fallback"):
        with pytest.raises(CryptoError) as exc:
            get_crypto_suite(bad)
        assert exc.value.code == "CRYPTO_PROFILE_INVALID"
    monkeypatch.setenv("DAWN_CRYPTO_PROFILE", "bogus")
    with pytest.raises(CryptoError) as exc:
        get_crypto_suite()
    assert exc.value.code == "CRYPTO_PROFILE_INVALID"


def test_facade_exports_crypto_contracts() -> None:
    assert facade.get_crypto_suite is get_crypto_suite
    assert issubclass(facade.CryptoError, facade.DomainError)
    assert callable(facade.generate_ed25519_keypair)


def _clear_key_env(monkeypatch) -> None:
    for name in (
        "DAWN_CRYPTO_JWT_KEYS", "DAWN_CRYPTO_FIELD_KEYS",
        "DAWN_CRYPTO_JWT_ACTIVE_KID", "DAWN_CRYPTO_FIELD_ACTIVE_KID",
        "DAWN_CRYPTO_JWT_RETIRED_KIDS", "DAWN_CRYPTO_FIELD_RETIRED_KIDS",
        "DAWN_CRYPTO_JWT_VERIFY_ONLY_KIDS", "DAWN_CRYPTO_FIELD_VERIFY_ONLY_KIDS",
        "JWT_SECRET_KEY", "DAWN_CRYPTO_FIELD_KEY", "DAWN_CRYPTO_STANDARD_KEY",
        "DAWN_CRYPTO_GM_KEY", "DAWN_CRYPTO_PROFILE",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.django_db
def test_login_jwt_kid_multiversion_rotation_and_legacy_window(monkeypatch) -> None:
    _clear_key_env(monkeypatch)
    jwt_k1, jwt_k2 = "jwt-key-k1-" + "a" * 40, "jwt-key-k2-" + "b" * 40
    field_k1 = "field-key-k1-" + "f" * 40
    monkeypatch.setenv("DAWN_CRYPTO_JWT_KEYS", json.dumps({"k1": jwt_k1}))
    monkeypatch.setenv("DAWN_CRYPTO_JWT_ACTIVE_KID", "k1")
    monkeypatch.setenv("DAWN_CRYPTO_FIELD_KEYS", json.dumps({"f1": field_k1}))
    monkeypatch.setenv("DAWN_CRYPTO_FIELD_ACTIVE_KID", "f1")
    user = StaffUser.objects.create_user(
        username="kid_user", password="Prod#Admin2026x", staff_no="EMP-kid",
        role="sys_admin", display_name="kid",
    )
    dto = facade.authenticate(username=user.username, password="Prod#Admin2026x")
    header = jwt.get_unverified_header(dto.access_token)
    assert header["alg"] == "HS256" and header["kid"] == "k1"
    assert decode_token(dto.access_token, expected_type="access")["sub"] == str(user.id)

    # 实例 B：激活 k2，k1 仅验不签，仍能验证实例 A 签发的旧 token
    monkeypatch.setenv("DAWN_CRYPTO_JWT_KEYS", json.dumps({"k1": jwt_k1, "k2": jwt_k2}))
    monkeypatch.setenv("DAWN_CRYPTO_JWT_ACTIVE_KID", "k2")
    assert decode_token(dto.access_token)["sub"] == str(user.id)
    token_k2, _ = encode_token(user)
    assert jwt.get_unverified_header(token_k2)["kid"] == "k2"
    assert decode_token(token_k2)["sub"] == str(user.id)

    # 过渡窗口：无 kid 旧 HS256 token 默认受控兼容，可显式关闭
    legacy_payload = {
        "sub": str(user.id), "username": user.username, "role": user.role,
        "tv": 0, "token_type": "access", "iat": int(time.time()),
        "exp": int(time.time()) + 300,
    }
    legacy = jwt.encode(legacy_payload, jwt_k1, algorithm="HS256")
    assert decode_token(legacy, allow_legacy_no_kid=True)["sub"] == str(user.id)
    with pytest.raises(DomainError) as exc:
        decode_token(legacy, allow_legacy_no_kid=False)
    assert exc.value.code == "TOKEN_INVALID"

    # k1 标记 retired 后拒绝验签旧 token
    monkeypatch.setenv("DAWN_CRYPTO_JWT_KEYS", json.dumps({
        "k1": {"secret": jwt_k1, "status": "retired"},
        "k2": {"secret": jwt_k2, "status": "active"},
    }))
    monkeypatch.delenv("DAWN_CRYPTO_JWT_ACTIVE_KID", raising=False)
    assert decode_token(token_k2)["sub"] == str(user.id)
    with pytest.raises(DomainError) as exc:
        decode_token(dto.access_token)
    assert exc.value.code == "TOKEN_INVALID"
    with pytest.raises(DomainError):
        decode_token(legacy, allow_legacy_no_kid=True)


def test_jwt_and_field_key_rings_are_isolated(monkeypatch) -> None:
    _clear_key_env(monkeypatch)
    monkeypatch.setenv("DAWN_CRYPTO_JWT_KEYS", json.dumps({"k1": "J" * 48}))
    monkeypatch.setenv("DAWN_CRYPTO_JWT_ACTIVE_KID", "k1")
    monkeypatch.setenv("DAWN_CRYPTO_FIELD_KEYS", json.dumps({"f1": "F" * 48}))
    monkeypatch.setenv("DAWN_CRYPTO_FIELD_ACTIVE_KID", "f1")
    suite = get_crypto_suite("standard")
    assert suite.jwt_key_ring is not None and suite.field_key_ring is not None
    assert suite.jwt_key_ring.keys == {"k1": "J" * 48}
    assert suite.field_key_ring.keys == {"f1": "F" * 48}
    assert set(suite.jwt_key_ring.keys.values()).isdisjoint(
        set(suite.field_key_ring.keys.values())
    )
    ct = suite.field_encryptor.encrypt("secret", b"aad")
    assert ct.startswith("v1:AES-256-GCM:f1:")
    assert suite.field_encryptor.decrypt(ct, b"aad") == "secret"
    token = suite.token_signer.sign_jwt({"sub": "u1"})
    assert jwt.get_unverified_header(token)["kid"] == "k1"

    monkeypatch.setenv("DAWN_CRYPTO_FIELD_KEYS", json.dumps({"f2": "J" * 48}))
    monkeypatch.setenv("DAWN_CRYPTO_FIELD_ACTIVE_KID", "f2")
    with pytest.raises(CryptoError) as exc:
        get_crypto_suite("standard")
    assert exc.value.code == "CRYPTO_KEY_REUSE_FORBIDDEN"


def test_production_missing_or_placeholder_keys_fail_fast(monkeypatch) -> None:
    _clear_key_env(monkeypatch)
    prod = dict(DEBUG=False, DAWN_DEMO_MODE=False, SECRET_KEY="S" * 40)
    with override_settings(JWT_SECRET_KEY="dev-only-insecure-jwt-secret-change-me", **prod):
        for profile in ("standard", "gm_compat"):
            with pytest.raises(CryptoError) as exc:
                get_crypto_suite(profile)
            assert exc.value.code == "CRYPTO_KEY_MISSING"
    with override_settings(JWT_SECRET_KEY="", **prod):
        with pytest.raises(CryptoError) as exc:
            get_crypto_suite("standard")
        assert exc.value.code == "CRYPTO_KEY_MISSING"
    with override_settings(JWT_SECRET_KEY="J" * 40, **prod):
        with pytest.raises(CryptoError) as exc:
            get_crypto_suite("standard")
        assert exc.value.code == "CRYPTO_KEY_MISSING"
    monkeypatch.setenv("DAWN_CRYPTO_JWT_KEYS", json.dumps({"k1": "J" * 48}))
    monkeypatch.setenv("DAWN_CRYPTO_JWT_ACTIVE_KID", "k1")
    monkeypatch.setenv("DAWN_CRYPTO_FIELD_KEYS", json.dumps({"f1": "F" * 48}))
    monkeypatch.setenv("DAWN_CRYPTO_FIELD_ACTIVE_KID", "f1")
    with override_settings(JWT_SECRET_KEY="J" * 40, **prod):
        suite = get_crypto_suite("standard")
        assert suite.jwt_key_ring.active_kid == "k1"
        assert suite.field_key_ring.active_kid == "f1"


def test_production_ignores_debug_and_startup_security_fails_fast(monkeypatch) -> None:
    from apps.kernel import apps as kernel_apps

    _clear_key_env(monkeypatch)
    prod = dict(DEBUG=True, DAWN_DEMO_MODE=False, SECRET_KEY="S" * 40,
                JWT_SECRET_KEY="J" * 40)
    with override_settings(**prod):
        with pytest.raises(CryptoError) as exc:
            get_crypto_suite("standard")
        assert exc.value.code == "CRYPTO_KEY_MISSING"
        with pytest.raises(CryptoError) as start_exc:
            kernel_apps.validate_crypto_startup_security()
        assert start_exc.value.code == "CRYPTO_KEY_MISSING"
    monkeypatch.setenv("DAWN_CRYPTO_JWT_KEYS", json.dumps({"k1": "J" * 48}))
    monkeypatch.setenv("DAWN_CRYPTO_JWT_ACTIVE_KID", "k1")
    monkeypatch.setenv("DAWN_CRYPTO_FIELD_KEYS", json.dumps({"f1": "F" * 48}))
    monkeypatch.setenv("DAWN_CRYPTO_FIELD_ACTIVE_KID", "f1")
    with override_settings(**prod):
        assert kernel_apps.validate_crypto_startup_security() is None
        assert get_crypto_suite("standard").field_key_ring.active_kid == "f1"
    with override_settings(DAWN_DEMO_MODE=True, DEBUG=True):
        assert kernel_apps.validate_crypto_startup_security() is None
