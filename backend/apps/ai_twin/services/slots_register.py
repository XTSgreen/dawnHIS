"""AI 插槽注册、版本不可变发布与启停切换。"""

from __future__ import annotations

from django.db import transaction

from .common import (
    audit, error, parse_decimal, parse_int, require_permission, text_value,
)
from .schema import validate_slot_schema
from .slots_common import slot_dto, validate_auto_tags
from ..models import AIPluginSlot, MODE_ORDINAL, SLOT_MODES


def register_slot(actor=None, command: dict | None = None, **kwargs) -> dict:
    if isinstance(actor, dict) and "slot_key" in actor and "role" not in actor:
        command = dict(actor)
        actor = kwargs.pop("actor", None)
    data = dict(command or {})
    data.update(kwargs)
    info = require_permission(actor, "ai.slot.manage")
    slot_key = text_value(data.get("slot_key"), field="slot_key", max_length=96)
    mode = str(data.get("mode") or "").upper()
    if mode not in SLOT_MODES:
        error("AI_SLOT_SCHEMA_INVALID", "插槽 mode 非法", 422)
    fallback = str(data.get("fallback_mode") or "").upper()
    if not fallback:
        error("AI_SLOT_SCHEMA_INVALID", "缺少降级策略 fallback_mode", 422)
    if fallback not in SLOT_MODES or MODE_ORDINAL[fallback] > MODE_ORDINAL[mode]:
        error("AI_MODE_DENIED", "fallback_mode 自治级别不得高于 mode", 403)
    input_schema = data.get("input_schema")
    output_schema = data.get("output_schema")
    validate_slot_schema(input_schema, root="input_schema")
    validate_slot_schema(output_schema, root="output_schema")
    data_scope = data.get("data_scope")
    if not isinstance(data_scope, dict):
        error("AI_SLOT_SCHEMA_INVALID", "data_scope 必须为 JSON object", 422)
    owner = text_value(data.get("owner"), field="owner", max_length=128)
    model_version = text_value(data.get("model_version"), field="model_version", max_length=128)
    prompt_version = text_value(data.get("prompt_version"), field="prompt_version", max_length=128)
    if data.get("timeout_ms") is None:
        error("AI_SLOT_SCHEMA_INVALID", "缺少 timeout_ms", 422)
    timeout_ms = parse_int(data.get("timeout_ms"), field="timeout_ms", minimum=100, maximum=30000)
    cost_budget = parse_decimal(data.get("cost_budget", 0), field="cost_budget", minimum=0)
    min_conf = parse_decimal(data.get("min_confidence", 0), field="min_confidence", minimum=0, maximum=1)
    tags = data.get("whitelist_tags") or []
    if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
        error("AI_SLOT_SCHEMA_INVALID", "whitelist_tags 必须为字符串数组", 422)
    tags = [t.strip().upper() for t in tags if t.strip()]
    if mode == "AI_AUTO":
        validate_auto_tags(tags, slot_key, str(data.get("purpose") or ""))
    slot_version_raw = data.get("slot_version")
    enabled = bool(data.get("enabled", True))
    with transaction.atomic():
        if slot_version_raw is None:
            last = AIPluginSlot.objects.filter(slot_key=slot_key).order_by("-slot_version").first()
            slot_version = int(last.slot_version) + 1 if last else 1
        else:
            slot_version = parse_int(slot_version_raw, field="slot_version", minimum=1)
            if AIPluginSlot.objects.filter(slot_key=slot_key, slot_version=slot_version).exists():
                error("AI_SLOT_EXISTS_VERSION", "插槽版本已存在且不可变", 409)
        existing = AIPluginSlot.objects.filter(slot_key=slot_key, enabled=True).first()
        if enabled and existing is not None:
            existing.enabled = False
            existing.version = int(existing.version) + 1
            existing.save(update_fields=["enabled", "version"])
        slot = AIPluginSlot.objects.create(
            slot_key=slot_key, slot_version=slot_version, mode=mode,
            input_schema=input_schema, output_schema=output_schema, data_scope=data_scope,
            evidence_required=bool(data.get("evidence_required", True)),
            min_confidence=min_conf, model_version=model_version,
            prompt_version=prompt_version, timeout_ms=timeout_ms,
            cost_budget=cost_budget, owner=owner, fallback_mode=fallback,
            whitelist_tags=tags, enabled=enabled, version=1,
        )
        audit(info, "AIRegisterSlot", resource_type="ai_slot", resource_id=slot.pk,
              detail={"slot_key": slot_key, "slot_version": slot_version,
                      "mode": mode, "enabled": enabled})
    return slot_dto(slot, full=True)


def set_slot_enabled(actor, slot_key: str, enabled: bool, slot_version: int | None = None) -> dict:
    info = require_permission(actor, "ai.slot.manage")
    with transaction.atomic():
        qs = AIPluginSlot.objects.filter(slot_key=slot_key)
        slot = qs.filter(slot_version=int(slot_version)).first() if slot_version is not None else qs.order_by("-slot_version").first()
        if slot is None:
            error("AI_SLOT_NOT_FOUND", "AI 插槽不存在", 404)
        if enabled:
            for other in qs.filter(enabled=True).exclude(pk=slot.pk):
                other.enabled = False
                other.version = int(other.version) + 1
                other.save(update_fields=["enabled", "version"])
        slot.enabled = bool(enabled)
        slot.version = int(slot.version) + 1
        slot.save(update_fields=["enabled", "version"])
        audit(info, "AIToggleSlot", resource_type="ai_slot", resource_id=slot.pk,
              detail={"slot_key": slot_key, "slot_version": int(slot.slot_version),
                      "enabled": bool(enabled)})
    return slot_dto(slot, full=True)


def get_slot(actor, slot_key: str, slot_version: int | None = None) -> dict:
    require_permission(actor, "ai.slot.read")
    qs = AIPluginSlot.objects.filter(slot_key=slot_key)
    if slot_version is not None:
        slot = qs.filter(slot_version=int(slot_version)).first()
    else:
        slot = qs.filter(enabled=True).order_by("-slot_version").first() or qs.order_by("-slot_version").first()
    if slot is None:
        error("AI_SLOT_NOT_FOUND", "AI 插槽不存在", 404)
    return slot_dto(slot, full=True)


def list_slots(actor, slot_key: str | None = None) -> dict:
    require_permission(actor, "ai.slot.read")
    qs = AIPluginSlot.objects.all().order_by("slot_key", "-slot_version")
    if slot_key:
        qs = qs.filter(slot_key=slot_key)
    rows = list(qs[:200])
    return {"count": len(rows), "slots": [slot_dto(item) for item in rows]}


__all__ = ["get_slot", "list_slots", "register_slot", "set_slot_enabled"]
