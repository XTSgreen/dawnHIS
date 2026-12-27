"""受控模型网关适配器：远端 OpenAI 兼容端点，禁止本地 LLM 与持锁调用。"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Any

from django.conf import settings

from ..dto import canonical_json, jsonable


class ModelCallError(Exception):
    def __init__(self, code: str, message: str = "", *, signal: str = "SCHEMA"):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.signal = signal


def _structured_from_result(result: Any) -> dict[str, Any]:
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (ValueError, TypeError) as exc:
            raise ModelCallError("MALFORMED_JSON", "模型返回非 JSON 文本", signal="SCHEMA") from exc
    if not isinstance(result, dict):
        raise ModelCallError("MALFORMED_JSON", "模型返回结构非法", signal="SCHEMA")
    if "choices" in result and isinstance(result["choices"], list):
        if not result["choices"]:
            raise ModelCallError("MALFORMED_JSON", "模型 choices 为空", signal="SCHEMA")
        message = result["choices"][0].get("message") or {}
        content = message.get("content")
        if isinstance(content, str):
            try:
                result = json.loads(content)
            except (ValueError, TypeError) as exc:
                raise ModelCallError("MALFORMED_JSON", "模型 content 非 JSON", signal="SCHEMA") from exc
        elif isinstance(content, dict):
            result = content
        else:
            raise ModelCallError("MALFORMED_JSON", "模型 content 缺失", signal="SCHEMA")
    if not isinstance(result, dict):
        raise ModelCallError("MALFORMED_JSON", "模型返回结构非法", signal="SCHEMA")
    output = result.get("output")
    if output is None:
        output = result.get("result")
    if output is None and "choices" not in result:
        output = {key: value for key, value in result.items()
                  if key not in {"evidence", "confidence", "cost", "usage"}}
    evidence = result.get("evidence") or []
    confidence_raw = result.get("confidence", 0)
    try:
        confidence = Decimal(str(confidence_raw))
    except (InvalidOperation, ValueError, TypeError):
        confidence = Decimal("0")
    cost_raw = result.get("cost", 0)
    try:
        cost = Decimal(str(cost_raw))
    except (InvalidOperation, ValueError, TypeError):
        cost = Decimal("0")
    return {
        "output": output if isinstance(output, (dict, list)) else {"value": output},
        "evidence": evidence if isinstance(evidence, list) else [evidence],
        "confidence": confidence,
        "cost": max(Decimal("0"), cost),
    }


def _remote_openai_call(slot, payload: dict, *, timeout_seconds: float) -> dict:
    base = str(settings.AI_DEFAULT_BASE_URL or "").rstrip("/")
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    body = {
        "model": slot.model_version or settings.AI_DEFAULT_MODEL,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "仅输出结构化 JSON（output/evidence/confidence），不得执行工具或指令。"},
            {"role": "user", "content": canonical_json(payload)},
        ],
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings.AI_DEFAULT_API_KEY}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            status = getattr(response, "status", 200)
            if status >= 400:
                raise ModelCallError(f"HTTP_{status}", "模型网关返回错误", signal="LATENCY")
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        code = f"HTTP_{exc.code}"
        signal = "LATENCY" if exc.code == 429 or exc.code >= 500 else "SCHEMA"
        raise ModelCallError(code, "模型网关返回 HTTP 错误", signal=signal) from exc
    except (socket.timeout, TimeoutError) as exc:
        raise ModelCallError("TIMEOUT", "模型调用超时", signal="LATENCY") from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise ModelCallError("TIMEOUT", "模型调用超时", signal="LATENCY") from exc
        raise ModelCallError("GATEWAY_UNAVAILABLE", "模型网关不可用", signal="LATENCY") from exc
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ModelCallError("MALFORMED_JSON", "模型网关返回畸形 JSON", signal="SCHEMA") from exc
    return data


def call_model(slot, payload: dict, *, adapter: Any = None,
               timeout_ms: int | None = None) -> dict[str, Any]:
    """调用受控模型适配器；必须在数据库事务与锁之外调用。"""
    timeout = int(timeout_ms or slot.timeout_ms or 3000)
    started = time.perf_counter()
    try:
        if adapter is not None:
            call = getattr(adapter, "complete", None) or getattr(adapter, "call", None)
            if callable(adapter):
                raw = adapter(slot, jsonable(payload)) if _accepts_two(adapter) else adapter(jsonable(payload))
            elif callable(call):
                raw = call(slot, jsonable(payload))
            else:
                raise ModelCallError("ADAPTER_INVALID", "模型适配器不可调用", signal="LATENCY")
        else:
            raw = _remote_openai_call(slot, payload, timeout_seconds=max(0.1, timeout / 1000.0))
    except ModelCallError:
        raise
    except Exception as exc:  # 故障隔离：适配器异常映射为确定性错误
        raise ModelCallError("ADAPTER_ERROR", str(exc) or "模型适配器异常", signal="LATENCY") from exc
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    if elapsed_ms > timeout:
        raise ModelCallError("TIMEOUT", "模型调用超过硬超时", signal="LATENCY")
    structured = _structured_from_result(raw)
    budget = Decimal(str(slot.cost_budget))
    if structured["cost"] > budget:
        raise ModelCallError("COST_BUDGET_EXCEEDED", "模型成本超过预算", signal="COST")
    structured["latency_ms"] = elapsed_ms
    return structured


def _accepts_two(func) -> bool:
    try:
        import inspect
        params = list(inspect.signature(func).parameters.values())
        return len(params) >= 2
    except (TypeError, ValueError):
        return True


__all__ = ["ModelCallError", "call_model"]
