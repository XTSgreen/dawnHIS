from dataclasses import dataclass
from uuid import UUID

import jwt
from django.conf import settings

from apps.kernel import facade as kernel

from .common import digest, error, text_value, token_hash

ISSUER = "dawn-his.identity-verifier"
AUDIENCE = "dawn-his.patient-resource"


@dataclass(frozen=True)
class VerifiedIdentity:
    subject: str
    device_hash: str
    identifier_hashes: frozenset
    profile_hash: str
    patient_id: UUID | None

    @property
    def audit_id(self):
        return f"self-service:{digest(self.subject, purpose='verified-subject')[:51]}"


def verify_identity_token(token, device_fingerprint):
    key = settings.PATIENT_IDENTITY_PUBLIC_KEY
    if not key and bool(getattr(settings, "DAWN_DEMO_MODE", False)):
        from .demo_card import DEMO_PUBLIC_KEY
        key = DEMO_PUBLIC_KEY
    if not key or not isinstance(token, str) or not token or len(token) > 8192:
        error("EMPI_IDENTITY_UNVERIFIED_403", "需要已验证身份凭证")
    try:
        claims = jwt.decode(token, key, algorithms=["RS256"], issuer=ISSUER, audience=AUDIENCE,
                            options={"require": ["iss", "aud", "sub", "iat", "exp", "device_hash"]})
        if claims["exp"] - claims["iat"] > 900:
            raise ValueError
        hashes = claims.get("identifier_hashes", [])
        if not isinstance(hashes, list) or len(hashes) > 10 or any(
            not isinstance(item, str) or len(item) != 64 for item in hashes
        ):
            raise ValueError
        for item in hashes:
            bytes.fromhex(item)
        patient_id = UUID(claims["patient_id"]) if "patient_id" in claims else None
        device_hash = token_hash(text_value(device_fingerprint, max_length=256, required=True))
        if claims["device_hash"] != device_hash or not (hashes or patient_id):
            raise ValueError
    except jwt.ExpiredSignatureError:
        error("IDENTITY_TOKEN_EXPIRED_401", "身份凭证已过期")
    except (jwt.PyJWTError, ValueError, TypeError, kernel.DomainError):
        error("EMPI_IDENTITY_UNVERIFIED_403", "身份凭证无效")
    return VerifiedIdentity(claims["sub"], device_hash, frozenset(hashes), claims.get("profile_hash", ""), patient_id)

