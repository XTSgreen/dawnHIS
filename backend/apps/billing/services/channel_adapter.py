"""受控支付/医保渠道适配器：凭据验签、渠道结果归一化与防重放。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from django.conf import settings
from django.core.cache import cache

from .common import error

SIGNATURE_SKEW_SECONDS = 300
SIGNATURE_FIELDS = ("signature", "channel_signature", "timestamp", "ts")
STATUS_ALIASES = {
    "SUCCESS": "SUCCESS", "SUCCEEDED": "SUCCESS", "OK": "SUCCESS",
    "COMPLETED": "SUCCESS", "DONE": "SUCCESS", "REFUNDED": "SUCCESS",
    "ACCEPTED": "ACCEPTED", "ACCEPT": "ACCEPTED",
    "FAILED": "FAILED", "FAIL": "FAILED", "REJECTED": "FAILED",
    "DECLINED": "FAILED", "ERROR": "FAILED",
    "PENDING": "PENDING", "PROCESSING": "PENDING", "RECONCILING": "PENDING",
    "UNKNOWN": "UNKNOWN", "TIMEOUT": "UNKNOWN", "NOT_FOUND": "UNKNOWN",
    "": "UNKNOWN",
}


@dataclass
class ChannelResult:
    status: str
    channel_ref: str = ""
    amount: Decimal | None = None
    verified: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


class ChannelAdapterBase:
    """渠道适配器基类；只有受信实例（非 HTTP JSON）可被服务层采信。"""

    def verify_insurance_result(self, settlement, payload: dict) -> ChannelResult | None:
        raise NotImplementedError

    def submit_refund(self, refund, payload: dict) -> ChannelResult | None:
        raise NotImplementedError

    def query_refund(self, refund, payload: dict) -> ChannelResult | None:
        raise NotImplementedError


class StaticChannelAdapter(ChannelAdapterBase):
    """测试/受控集成适配器：按固定或回调函数返回渠道结果。"""

    def __init__(self, *, insurance=None, refund_submit=None, refund_query=None):
        self.insurance = insurance
        self.refund_submit = refund_submit
        self.refund_query = refund_query

    @staticmethod
    def _coerce(value, *args) -> ChannelResult | None:
        if callable(value):
            value = value(*args)
        if isinstance(value, ChannelResult):
            return value
        if isinstance(value, dict):
            return result_from_mapping(value, verified=True)
        return None

    def verify_insurance_result(self, settlement, payload: dict) -> ChannelResult | None:
        return self._coerce(self.insurance, settlement, payload)

    def submit_refund(self, refund, payload: dict) -> ChannelResult | None:
        return self._coerce(self.refund_submit, refund, payload)

    def query_refund(self, refund, payload: dict) -> ChannelResult | None:
        return self._coerce(self.refund_query, refund, payload)


def _secret() -> str:
    for value in (
        getattr(settings, "BILLING_CHANNEL_HMAC_SECRET", ""),
        getattr(settings, "DAWN_BILLING_CHANNEL_SECRET", ""),
        os.environ.get("DAWN_BILLING_CHANNEL_SECRET", ""),
        os.environ.get("BILLING_CHANNEL_HMAC_SECRET", ""),
    ):
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _base_url() -> str:
    for value in (
        getattr(settings, "BILLING_CHANNEL_BASE_URL", ""),
        getattr(settings, "DAWN_BILLING_CHANNEL_BASE_URL", ""),
        os.environ.get("DAWN_BILLING_CHANNEL_BASE_URL", ""),
        os.environ.get("BILLING_CHANNEL_BASE_URL", ""),
    ):
        text = str(value or "").strip()
        if text:
            return text.rstrip("/")
    return ""


def _mapping_digest(payload: dict[str, Any]) -> str:
    excluded = set(SIGNATURE_FIELDS) | {"adapter", "actor"}
    body = {k: v for k, v in payload.items() if k not in excluded}
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def sign_channel_payload(secret: str, payload: dict[str, Any], timestamp: int | None = None) -> dict:
    moment = str(int(time.time()) if timestamp is None else int(timestamp))
    message = f"{moment}.{_mapping_digest(payload)}".encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return {"timestamp": moment, "signature": signature}


def verify_channel_signature(
    payload: dict[str, Any], *, purpose: str = "channel", secret: str | None = None,
    consume_nonce: bool = True,
) -> bool:
    key = str(secret or _secret()).strip()
    if not key:
        return False
    signature = str(
        payload.get("signature") or payload.get("channel_signature") or ""
    ).strip().lower()
    timestamp = str(payload.get("timestamp") or payload.get("ts") or "").strip()
    if not signature or not timestamp:
        return False
    try:
        moment = int(float(timestamp))
        if abs(int(time.time()) - moment) > SIGNATURE_SKEW_SECONDS:
            return False
        message = f"{moment}.{_mapping_digest(payload)}".encode("utf-8")
        expected = hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()
    except (TypeError, ValueError):
        return False
    if not hmac.compare_digest(signature, expected):
        return False
    if not consume_nonce:
        return True
    cache_key = f"billing:channel-sig:{purpose}:{signature[:48]}"
    return bool(cache.add(cache_key, "1", timeout=SIGNATURE_SKEW_SECONDS + 5))


_REGISTERED_ADAPTERS: dict[str, ChannelAdapterBase] = {}


def register_channel_adapter(name_or_adapter, adapter: ChannelAdapterBase | None = None):
    """进程内注册受信渠道适配器：支持默认单例或按渠道名注册。"""
    if isinstance(name_or_adapter, ChannelAdapterBase):
        name, target = "default", name_or_adapter
    else:
        name = str(name_or_adapter or "default")
        target = adapter
    if not isinstance(target, ChannelAdapterBase):
        error("INVALID_REQUEST_422", "受信渠道适配器必须继承 ChannelAdapterBase", 422)
    _REGISTERED_ADAPTERS[name] = target
    return target


def unregister_channel_adapter(name: str = "default"):
    return _REGISTERED_ADAPTERS.pop(str(name or "default"), None)


def clear_channel_adapters() -> None:
    _REGISTERED_ADAPTERS.clear()


class HttpChannelAdapter(ChannelAdapterBase):
    """真实外部受信渠道 HTTP 适配器：HMAC-SHA256 签名请求并验签响应。"""

    def __init__(self, base_url: str | None = None, *, secret: str | None = None, timeout: int = 10):
        self.base_url = str(base_url or _base_url()).rstrip("/")
        self.secret = str(secret or "")
        self.timeout = int(timeout)

    def _call(self, path: str, body: dict[str, Any], *, purpose: str) -> ChannelResult | None:
        key = self.secret or _secret()
        if not self.base_url or not key:
            return None
        signed = sign_channel_payload(key, body)
        wire = {**body, **signed}
        request = urllib.request.Request(
            f"{self.base_url}{path}",
            data=json.dumps(wire, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Channel-Signature": signed["signature"],
                "X-Channel-Timestamp": signed["timestamp"],
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw_text = response.read().decode("utf-8")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError):
            return ChannelResult(status="UNKNOWN", raw={"provider_status": "UNKNOWN"})
        try:
            payload = json.loads(raw_text)
        except (TypeError, ValueError):
            error("BILL_CHANNEL_RESPONSE_INVALID", "渠道响应不是合法 JSON", 502)
        if not isinstance(payload, dict):
            error("BILL_CHANNEL_RESPONSE_INVALID", "渠道响应必须为 JSON 对象", 502)
        if not verify_channel_signature(
            payload, purpose=purpose, secret=key, consume_nonce=False,
        ):
            error("BILL_CHANNEL_CREDENTIAL_REQUIRED", "渠道响应缺少有效 HMAC-SHA256 签名", 401)
        return result_from_mapping(payload, verified=True)

    @staticmethod
    def _refund_body(refund, payload: dict, action: str) -> dict[str, Any]:
        return {
            "action": action,
            "refund_id": str(refund.pk),
            "refund_request_no": str(refund.refund_request_no),
            "original_txn_no": str(refund.original_txn_no),
            "original_type": str(refund.original_type),
            "amount": str(refund.amount),
            "channel": str(refund.channel or payload.get("channel") or ""),
        }

    @staticmethod
    def _bind_refund(result: ChannelResult, refund) -> ChannelResult:
        raw = result.raw or {}
        claimed = str(
            raw.get("original_txn_no") or raw.get("refund_request_no")
            or raw.get("refund_id") or ""
        ).strip()
        allowed = {str(refund.pk), str(refund.refund_request_no), str(refund.original_txn_no)}
        if claimed and claimed not in allowed:
            error("BILL_REFUND_ORIGINAL_MISMATCH", "渠道结果未绑定原退款交易", 409)
        return result

    def verify_insurance_result(self, settlement, payload: dict) -> ChannelResult | None:
        body = {
            "action": "insurance_verify",
            "settlement_id": str(settlement.pk),
            "settle_no": str(settlement.settle_no),
            "external_request_no": str(settlement.external_request_no),
            "total_amount": str(settlement.total_amount),
            "channel_trade_no": str(settlement.channel_trade_no or ""),
        }
        result = self._call("/insurance/verify", body, purpose="insurance-verify-http")
        if result is not None and result.raw:
            claimed = str(
                result.raw.get("settle_no") or result.raw.get("external_request_no") or ""
            ).strip()
            if claimed and claimed not in {
                str(settlement.settle_no), str(settlement.external_request_no),
            }:
                error("BILL_SETTLE_NO_MISMATCH", "渠道结果未绑定原结算单", 409)
        return result

    def submit_refund(self, refund, payload: dict) -> ChannelResult | None:
        result = self._call(
            "/refund/submit", self._refund_body(refund, payload, "refund_submit"),
            purpose="refund-submit-http",
        )
        return self._bind_refund(result, refund) if result is not None else None

    def query_refund(self, refund, payload: dict) -> ChannelResult | None:
        result = self._call(
            "/refund/query", self._refund_body(refund, payload, "refund_query"),
            purpose="refund-query-http",
        )
        return self._bind_refund(result, refund) if result is not None else None


def resolve_adapter(data: dict[str, Any]) -> ChannelAdapterBase | None:
    adapter = data.get("adapter")
    if isinstance(adapter, ChannelAdapterBase):
        return adapter
    channel = str(data.get("channel") or "").strip()
    if channel and channel in _REGISTERED_ADAPTERS:
        return _REGISTERED_ADAPTERS[channel]
    if "default" in _REGISTERED_ADAPTERS:
        return _REGISTERED_ADAPTERS["default"]
    if len(_REGISTERED_ADAPTERS) == 1:
        return next(iter(_REGISTERED_ADAPTERS.values()))
    base_url = _base_url()
    if base_url:
        return HttpChannelAdapter(base_url)
    return None


def normalize_status(value: Any) -> str:
    return STATUS_ALIASES.get(str(value or "").strip().upper(), "UNKNOWN")


def parse_amount(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError, TypeError):
        error("BILL_CHANNEL_AMOUNT_INVALID", "渠道返回金额格式非法", 409)


def _pick(mapping: dict, *names):
    for name in names:
        if mapping.get(name) not in (None, ""):
            return mapping[name]
    return None


def result_from_mapping(mapping: dict[str, Any], *, verified: bool = False) -> ChannelResult:
    base = dict(mapping)
    for container in ("channel_result", "channel_response", "provider_result", "result", "callback"):
        nested = mapping.get(container)
        if isinstance(nested, dict):
            base = {**nested, **base}
    raw_status = _pick(
        base, "provider_status", "channel_status", "external_status", "status",
        "result_status", "channel_code", "code",
    )
    channel_ref = str(
        _pick(base, "channel_trade_no", "channel_refund_no", "channel_ref", "external_ref",
              "trade_no", "channel_transaction_no") or ""
    ).strip()
    if channel_ref.upper().startswith("LOCAL-REF"):
        error("BILL_REFUND_LOCAL_VOUCHER_FORBIDDEN", "禁止 LOCAL-REF 伪造成果", 409)
    amount = parse_amount(_pick(base, "channel_amount", "actual_amount", "amount", "provider_amount"))
    return ChannelResult(
        status=normalize_status(raw_status), channel_ref=channel_ref, amount=amount,
        verified=bool(verified), raw=base,
    )


def require_verified_result(
    data: dict[str, Any], adapter: ChannelAdapterBase, method_name: str, target,
    *, purpose: str,
) -> ChannelResult | None:
    """只有受信适配器实例或通过 HMAC-SHA256 验签的结果才可推进状态。"""
    if adapter is not None:
        result = getattr(adapter, method_name)(target, data)
        if result is not None:
            if isinstance(result, dict):
                result = result_from_mapping(result, verified=True)
            if isinstance(result, ChannelResult):
                return ChannelResult(
                    status=normalize_status(result.status), channel_ref=result.channel_ref,
                    amount=result.amount, verified=True, raw=result.raw or {},
                )
    has_payload = any(
        key in data for key in (
            "provider_status", "channel_status", "status", "channel_trade_no",
            "channel_refund_no", "external_ref", "amount", "actual_amount",
            "channel_result", "channel_response", "signature",
        )
    )
    if has_payload:
        if not verify_channel_signature(data, purpose=purpose):
            error(
                "BILL_CHANNEL_CREDENTIAL_REQUIRED",
                "渠道结果缺少有效签名或受信适配器凭据，禁止推进资金状态",
                401,
            )
        return result_from_mapping(data, verified=True)
    return None
