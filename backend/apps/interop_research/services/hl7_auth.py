"""HL7 入站受信身份解析：可信代理 mTLS 头或 HMAC-SHA256 签名防重放。"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import time

from django.conf import settings
from django.core.cache import cache

from ..models import HL7Sender
from .common import uuid_or_none
from .hl7_parser import HL7MessageError

DEFAULT_TRUSTED_PROXY_CIDRS = (
    "127.0.0.1/32", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
)


def _header(request, name: str) -> str:
    meta = getattr(request, "META", {}) or {}
    value = meta.get("HTTP_" + name.upper().replace("-", "_"))
    if value:
        return str(value).strip()
    try:
        return str(request.headers.get(name) or "").strip()
    except Exception:
        return ""


def trusted_proxy_cidrs() -> tuple[str, ...]:
    configured = getattr(settings, "HL7_TRUSTED_PROXY_CIDRS", None)
    if configured:
        return tuple(str(item) for item in configured)
    env = os.environ.get("HL7_TRUSTED_PROXY_CIDRS", "").strip()
    if env:
        return tuple(part.strip() for part in env.split(",") if part.strip())
    return DEFAULT_TRUSTED_PROXY_CIDRS


def is_trusted_proxy(remote_addr: str | None) -> bool:
    text = str(remote_addr or "").strip()
    if not text:
        return False
    if text.startswith("::ffff:"):
        text = text[7:]
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    for cidr in trusted_proxy_cidrs():
        try:
            if address in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def sign_hl7_payload(secret: str, timestamp: int | str, raw_bytes: bytes) -> str:
    message = f"{int(timestamp)}.".encode("utf-8") + bytes(raw_bytes)
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_hl7_hmac(secret: str, signature: str, timestamp, raw_bytes: bytes,
                    *, sender_key: str = "") -> bool:
    if not secret or not signature or timestamp in (None, ""):
        return False
    try:
        moment = int(str(timestamp).strip())
    except (TypeError, ValueError):
        return False
    max_skew = int(getattr(settings, "HL7_HMAC_MAX_SKEW_SECONDS", 300) or 300)
    if abs(int(time.time()) - moment) > max_skew:
        return False
    expected = sign_hl7_payload(secret, moment, raw_bytes)
    if not hmac.compare_digest(str(signature).strip().lower(), expected):
        return False
    cache_key = f"hl7:hmac:{sender_key}:{str(signature).strip().lower()[:48]}"
    return bool(cache.add(cache_key, "1", timeout=max_skew + 5))


def extract_request_identity(request, raw_bytes: bytes) -> dict:
    """仅采信可信代理注入的已验签客户端证书身份，或请求携带的 HMAC 签名。"""
    remote = str((getattr(request, "META", {}) or {}).get("REMOTE_ADDR") or "")
    if is_trusted_proxy(remote):
        verified = _header(request, "X-Client-Cert-Verified").upper()
        if verified == "SUCCESS":
            fingerprint = (
                _header(request, "X-Client-Cert-Fingerprint")
                or _header(request, "X-SSL-Client-Fingerprint")
                or _header(request, "X-Client-Cert-DN")
            )
            if fingerprint:
                return {
                    "cert_fingerprint": fingerprint,
                    "identity_source": "MTLS_PROXY",
                    "verified": True,
                    "remote_addr": remote,
                }
        elif verified and verified not in {"NONE", "NO", "OFF", "NONE_SSL"}:
            return {"auth_error": "HL7_SENDER_UNTRUSTED", "remote_addr": remote}
        # Nginx optional 校验无证书时透传 NONE/空，继续回落到 HMAC-SHA256 鉴权。
    signature = (
        _header(request, "X-HL7-Signature")
        or _header(request, "X-Channel-Signature")
    )
    if signature:
        return {
            "hmac_signature": signature,
            "hmac_timestamp": _header(request, "X-HL7-Timestamp"),
            "hmac_sender_code": (
                _header(request, "X-HL7-Sender-Code") or _header(request, "X-HL7-Key-Id")
            ),
            "hmac_raw": bytes(raw_bytes),
            "identity_source": "HMAC",
            "verified": True,
            "remote_addr": remote,
        }
    return {"auth_error": "HL7_AUTH_REQUIRED", "remote_addr": remote}


def require_auth_error(context: dict) -> str:
    if context.get("auth_error") == "HL7_SENDER_UNTRUSTED":
        raise HL7MessageError(
            "HL7_SENDER_UNTRUSTED", "受信代理客户端证书校验失败",
            ack_code="AR", status_hint="REJECTED",
        )
    raise HL7MessageError(
        "HL7_AUTH_REQUIRED", "缺少受信客户端证书身份或有效 HMAC 签名凭据",
        ack_code="AR", status_hint="REJECTED",
    )


def _norm_cert(value):
    return str(value or "").strip().lower().replace(":", "")


def authenticate_sender(cert_fingerprint=None, *, sender_id=None, sender_code=None,
                        tenant_id=None, remote_addr=None, sender_cert=None, **kwargs):
    cert = cert_fingerprint or sender_cert or kwargs.get("fingerprint") or kwargs.get("certificate")
    hmac_signature = kwargs.get("hmac_signature") or kwargs.get("signature")
    row = None
    if hmac_signature:
        raw_bytes = kwargs.get("hmac_raw") or kwargs.get("raw_bytes") or b""
        claimed = str(kwargs.get("hmac_sender_code") or sender_code or "").strip()
        key_id = str(kwargs.get("hmac_key_id") or "").strip()
        qs = HL7Sender.objects.all()
        if claimed:
            qs = qs.filter(sender_code=claimed)
        elif key_id:
            qs = qs.filter(signing_key_id=key_id)
        else:
            qs = qs.none()
        if tenant_id:
            qs = qs.filter(tenant_id=str(tenant_id))
        for candidate in qs[:20]:
            if candidate.shared_secret and verify_hl7_hmac(
                candidate.shared_secret, hmac_signature, kwargs.get("hmac_timestamp"),
                raw_bytes, sender_key=str(candidate.pk),
            ):
                row = candidate
                break
        if row is None:
            raise HL7MessageError("HL7_SENDER_UNTRUSTED", "HMAC 签名无效、重放或发送方未配置密钥",
                                  ack_code="AR", status_hint="REJECTED")
    else:
        if not cert:
            raise HL7MessageError("HL7_AUTH_REQUIRED", "缺少受信客户端证书身份或签名凭据",
                                  ack_code="AR", status_hint="REJECTED")
        row = HL7Sender.objects.filter(cert_fingerprint=str(cert)).first()
        if row is None:
            wanted = _norm_cert(cert)
            if wanted:
                for candidate in HL7Sender.objects.all()[:500]:
                    if _norm_cert(candidate.cert_fingerprint) == wanted:
                        row = candidate
                        break
        if row is None:
            raise HL7MessageError("HL7_SENDER_UNTRUSTED", "发送方未注册或证书无效",
                                  ack_code="AR", status_hint="REJECTED")
        if sender_id and str(row.pk) != str(uuid_or_none(sender_id) or sender_id):
            raise HL7MessageError("HL7_SENDER_UNTRUSTED", "发送方标识与证书绑定不符",
                                  ack_code="AR", status_hint="REJECTED")
        if sender_code and str(row.sender_code) != str(sender_code):
            raise HL7MessageError("HL7_SENDER_UNTRUSTED", "发送方编码与证书绑定不符",
                                  ack_code="AR", status_hint="REJECTED")
    if not row.enabled:
        raise HL7MessageError("HL7_SENDER_UNTRUSTED", "发送方已禁用",
                              ack_code="AR", status_hint="REJECTED")
    if tenant_id and str(tenant_id) != str(row.tenant_id):
        raise HL7MessageError("HL7_SENDER_UNTRUSTED", "发送方租户不符",
                              ack_code="AR", status_hint="REJECTED")
    if row.allowed_ip_cidr:
        if not remote_addr:
            raise HL7MessageError("HL7_SENDER_UNTRUSTED", "缺少来源地址",
                                  ack_code="AR", status_hint="REJECTED")
        text = str(remote_addr).split(",")[0].strip()
        if text.startswith("::ffff:"):
            text = text[7:]
        try:
            address = ipaddress.ip_address(text.split(":", 1)[0] if text.count(":") == 1 else text)
            network = ipaddress.ip_network(str(row.allowed_ip_cidr), strict=False)
            allowed = address in network
        except ValueError:
            allowed = False
        if not allowed:
            raise HL7MessageError("HL7_SENDER_UNTRUSTED", "来源地址不在白名单",
                                  ack_code="AR", status_hint="REJECTED")
    return row
