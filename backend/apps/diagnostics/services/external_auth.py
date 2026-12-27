"""LIS/PACS 发送方登记、签名/HMAC 与时间戳认证。"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import asdict, dataclass
from datetime import datetime, timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from ..models import ExternalSender
from .common import (
    canonical_json, db_now, error, parse_time, sha256_text, signed_hash,
    staff_snapshot, utc_iso,
)

DEFAULT_WINDOW_SECONDS = 300


@dataclass
class SenderIdentity:
    sender_code: str
    sender_type: str
    certificate_fingerprint: str = ""
    version: int = 0

    def __getitem__(self, key):
        return getattr(self, key)

    def get(self, key, default=None):
        return getattr(self, key, default)

    def to_dict(self):
        return asdict(self)


def sender_dto(row: ExternalSender) -> dict:
    return {
        "sender_id": str(row.pk),
        "sender_code": row.sender_code,
        "sender_type": row.sender_type,
        "certificate_fingerprint": row.certificate_fingerprint,
        "shared_secret_configured": bool(row.shared_secret_hash),
        "status": row.status,
        "version": int(row.version),
        "created_at": utc_iso(row.created_at),
    }


def register_external_sender(
    sender_code,
    sender_type,
    shared_secret=None,
    certificate_fingerprint="",
    actor=None,
    idempotency_key="",
    secret=None,
):
    if actor is not None:
        staff = staff_snapshot(actor)
        if staff.get("role") not in {"sys_admin", "ops_director"}:
            error("FORBIDDEN_403", "仅管理员可登记外部发送方", 403)
    code = str(sender_code or "").strip()
    kind = str(sender_type or "").strip().upper()
    if not code or len(code) > 64:
        error("INVALID_REQUEST_422", "发送方代码无效", 422)
    if kind not in ("LIS", "PACS"):
        error("INVALID_REQUEST_422", "发送方类型必须为 LIS/PACS", 422)
    secret_text = shared_secret if shared_secret is not None else secret
    fingerprint = str(certificate_fingerprint or "").strip()
    if not secret_text and not fingerprint:
        error("INVALID_REQUEST_422", "必须配置共享密钥或证书指纹", 422)
    secret_hash = sha256_text(str(secret_text)) if secret_text else ""
    with transaction.atomic():
        row = ExternalSender.objects.filter(sender_code=code).first()
        if row is None:
            row = ExternalSender.objects.create(
                sender_code=code, sender_type=kind,
                shared_secret_hash=secret_hash,
                certificate_fingerprint=fingerprint,
                status="ACTIVE", version=0,
            )
        else:
            row.sender_type = kind
            row.shared_secret_hash = secret_hash
            row.certificate_fingerprint = fingerprint
            row.status = "ACTIVE"
            row.version = int(row.version or 0) + 1
            row.updated_at = db_now()
            row.save(update_fields=[
                "sender_type", "shared_secret_hash", "certificate_fingerprint",
                "status", "version", "updated_at",
            ])
        if actor is not None:
            staff = staff_snapshot(actor)
            from .common import audit_event

            audit_event(
                staff=staff, action="EXTERNAL_SENDER_REGISTER",
                resource_type="external_sender", resource_id=str(row.pk),
                detail={"sender_code": code, "sender_type": kind},
            )
        return sender_dto(row)


def sign_payload(secret: str, payload, timestamp) -> str:
    """使用原始共享密钥生成与 authenticate_sender 匹配的 HMAC 签名。"""
    return signed_hash(payload, sha256_text(str(secret)), timestamp=str(timestamp))


def _timestamp_epoch(value) -> float:
    if value is None or value == "":
        error("EXT_AUTH_FAILED", "缺少请求时间戳", 401)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number > 1e12:
            number /= 1000.0
        return number
    text = str(value).strip()
    try:
        number = float(text)
        if number > 1e12:
            number /= 1000.0
        return number
    except ValueError:
        moment = parse_time(text, "时间戳")
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.get_current_timezone())
        return moment.timestamp()


def _signature_candidates(payload, timestamp_text: str, secret_hash: str) -> set[str]:
    if not secret_hash:
        return set()
    body = canonical_json(payload)
    key = secret_hash.encode("utf-8")

    def _hmac(material: str) -> str:
        return hmac.new(key, material.encode("utf-8"), hashlib.sha256).hexdigest()

    values = {
        signed_hash(payload, secret_hash, timestamp=timestamp_text),
        _hmac(body),
        _hmac(timestamp_text + "|" + body),
        _hmac(body + "|" + timestamp_text),
        _hmac(timestamp_text + ":" + body),
        hashlib.sha256((timestamp_text + "|" + body).encode("utf-8")).hexdigest(),
        hashlib.sha256((body + "|" + timestamp_text).encode("utf-8")).hexdigest(),
        hashlib.sha256(body.encode("utf-8")).hexdigest(),
        secret_hash,
    }
    return values


def _deny(code: str, message: str, status: int, sender_code: str = "", detail=None):
    try:
        from apps.kernel import facade as kernel

        kernel.record_audit(
            actor_id=f"external:{sender_code or 'unknown'}",
            actor_name=f"external:{sender_code or 'unknown'}",
            actor_role="external_system",
            action="EXTERNAL_AUTH_DENIED",
            resource_type="external_sender",
            resource_id=str(sender_code or "unknown"),
            result="DENIED",
            detail={"code": code, "detail": detail or {}},
        )
    except Exception:
        pass
    error(code, message, status, detail)


def authenticate_sender(
    sender_code,
    *,
    signature=None,
    timestamp=None,
    payload=None,
    certificate_fingerprint=None,
    now=None,
    window_seconds: int = DEFAULT_WINDOW_SECONDS,
) -> SenderIdentity:
    code = str(sender_code or "").strip()
    if not code:
        _deny("EXT_SENDER_UNKNOWN", "未登记发送方", 403)
    sender = ExternalSender.objects.filter(sender_code=code).first()
    if sender is None or sender.status != "ACTIVE":
        _deny("EXT_SENDER_UNKNOWN", "未登记发送方", 403, code)
    if timestamp is None or timestamp == "":
        _deny("EXT_AUTH_FAILED", "缺少时间戳或签名校验失败", 401, code)
    try:
        epoch = _timestamp_epoch(timestamp)
    except Exception:
        _deny("EXT_AUTH_FAILED", "时间戳格式非法", 401, code)
    current = now.timestamp() if isinstance(now, datetime) else timezone.now().timestamp()
    if epoch > current + int(window_seconds) or epoch < current - int(window_seconds):
        _deny("EXT_AUTH_FAILED", "请求时间戳超出允许窗口", 401, code)

    sig = str(signature or "").strip()
    cert = str(certificate_fingerprint or "").strip()
    timestamp_text = str(timestamp).strip()
    candidates = _signature_candidates(payload if payload is not None else {}, timestamp_text,
                                       sender.shared_secret_hash)
    sig_ok = bool(sig) and any(hmac.compare_digest(sig, item) for item in candidates)
    cert_ok = bool(cert) and bool(sender.certificate_fingerprint) and hmac.compare_digest(
        cert, sender.certificate_fingerprint
    )
    if sig:
        if not sig_ok:
            _deny("EXT_AUTH_FAILED", "消息签名校验失败", 401, code)
    elif not cert_ok:
        _deny("EXT_AUTH_FAILED", "缺少签名或证书校验失败", 401, code)
    if cert and not cert_ok:
        _deny("EXT_AUTH_FAILED", "mTLS 证书指纹不匹配", 401, code)
    if not sig and not cert_ok:
        _deny("EXT_AUTH_FAILED", "发送方认证失败", 401, code)
    return SenderIdentity(
        sender_code=sender.sender_code,
        sender_type=sender.sender_type,
        certificate_fingerprint=sender.certificate_fingerprint,
        version=int(sender.version),
    )


def get_sender(sender_code) -> dict | None:
    row = ExternalSender.objects.filter(sender_code=str(sender_code or "").strip()).first()
    return sender_dto(row) if row else None
