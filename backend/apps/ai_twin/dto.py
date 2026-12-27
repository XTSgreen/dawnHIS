"""模块 08 纯数据 DTO：护栏上下文快照、调用结果与熔断快照。"""

from __future__ import annotations

import hashlib
import hmac
import json
from decimal import Decimal
from typing import Any
from uuid import UUID


def jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (set, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, list):
        return [jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            return str(value)
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(
        jsonable(value), sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )


def sha256_digest(value: Any, *, purpose: str = "ai_twin") -> str:
    material = canonical_json(value).encode("utf-8")
    return hashlib.sha256(purpose.encode("utf-8") + b"\0" + material).hexdigest()


class GuardrailContextSnapshot:
    """组合根传入的纯数据上下文事实（文书/报告/医保退款等）与摘要。

    构造时仅消费 JSON 可序列化事实；``verify`` 以恒定时间比较 SHA-256 摘要。
    缺失来源版本或摘要不符时调用方必须 fail-closed 阻断。
    """

    def __init__(
        self,
        source_version: str = "",
        digest: str = "",
        facts: dict[str, Any] | None = None,
        captured_at: str = "",
        **extra: Any,
    ) -> None:
        self.source_version = str(source_version or "")
        merged = dict(facts or {})
        for key, value in extra.items():
            if key not in {"source_version", "digest", "facts", "captured_at"}:
                merged[key] = value
        self.facts = jsonable(merged)
        self.digest = str(digest or "")
        self.captured_at = str(captured_at or "")

    @staticmethod
    def compute_digest(source_version: str, facts: dict[str, Any]) -> str:
        payload = {"source_version": str(source_version or ""), "facts": jsonable(facts)}
        return sha256_digest(payload, purpose="guardrail_context")

    @classmethod
    def create(
        cls,
        facts: dict[str, Any] | None = None,
        *,
        source_version: str = "1",
        captured_at: str = "",
        **extra: Any,
    ) -> "GuardrailContextSnapshot":
        merged = dict(facts or {})
        merged.update(extra)
        merged = jsonable(merged)
        version = str(source_version or "1")
        digest = cls.compute_digest(version, merged)
        return cls(version, digest, merged, captured_at)

    @classmethod
    def from_obj(cls, value: Any) -> "GuardrailContextSnapshot | None":
        if value is None or isinstance(value, cls):
            return value
        if isinstance(value, dict):
            if "facts" in value or "source_version" in value or "digest" in value:
                return cls(
                    source_version=value.get("source_version", ""),
                    digest=value.get("digest", ""),
                    facts=value.get("facts"),
                    captured_at=value.get("captured_at", ""),
                )
            return cls(source_version="", digest="", facts=value, captured_at="")
        raise TypeError("GuardrailContextSnapshot 类型无效")

    @property
    def valid(self) -> bool:
        if not self.source_version.strip() or len(self.digest) != 64:
            return False
        expected = self.compute_digest(self.source_version, self.facts)
        return hmac.compare_digest(expected, self.digest.lower())

    def get(self, key: str, default: Any = None) -> Any:
        return self.facts.get(key, default)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_version": self.source_version,
            "digest": self.digest,
            "facts": self.facts,
            "captured_at": self.captured_at,
        }

    def __getattr__(self, name: str) -> Any:
        facts = self.__dict__.get("facts", {})
        if name in facts:
            return facts[name]
        raise AttributeError(name)


__all__ = [
    "GuardrailContextSnapshot", "canonical_json", "jsonable", "sha256_digest",
]
