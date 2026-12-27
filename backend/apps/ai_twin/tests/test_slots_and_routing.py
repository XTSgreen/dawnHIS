"""插槽注册不可变、模式提升阻断、四档路由、幂等与模型故障降级测试。"""

from __future__ import annotations

import pytest

from apps.ai_twin import facade
from apps.ai_twin.models import AIPluginSlot, AIInvocationLog
from .helpers import (
    expect_error, fail_adapter, invoke, ok_adapter, register, setup_ai,
)


@pytest.mark.django_db(transaction=True)
def test_slot_registration_immutability_and_mode_escalation():
    ctx = setup_ai("slot")
    slot = register(ctx, "ORDER_SUGGEST", "AI_SHADOW")
    assert slot["slot_version"] == 1 and slot["enabled"] is True
    assert slot["mode"] == "AI_SHADOW" and slot["version"] == 1

    # 未显式版本号时递增新版本并自动停用旧启用版本
    v2 = register(ctx, "ORDER_SUGGEST", "AI_SHADOW", input_schema={
        "type": "object", "properties": {"task": {"type": "string"}},
    })
    assert v2["slot_version"] == 2 and v2["enabled"] is True
    old = AIPluginSlot.objects.get(slot_key="ORDER_SUGGEST", slot_version=1)
    assert old.enabled is False and old.version == 2

    # 已发布版本不可覆盖
    with expect_error("AI_SLOT_EXISTS_VERSION", 409):
        register(ctx, "ORDER_SUGGEST", "AI_SHADOW", slot_version=1)

    # fallback_mode 自治级别不得高于 mode
    with expect_error("AI_MODE_DENIED", 403):
        register(ctx, "ORDER_FALLBACK", "AI_SHADOW", fallback_mode="AI_HITL")

    # AI_AUTO 禁止临床/资金任务
    with expect_error("AI_MODE_DENIED", 403):
        register(ctx, "DOSE_ADVISOR", "AI_AUTO", whitelist_tags=["FAQ", "NAVIGATION"])
    auto = register(ctx, "FAQ_NAVIGATION", "AI_AUTO",
                    whitelist_tags=["FAQ", "NAVIGATION"])
    assert auto["mode"] == "AI_AUTO"

    # Schema 关键字白名单与禁止关键字
    with expect_error("AI_SLOT_SCHEMA_INVALID", 422):
        register(ctx, "BAD_SCHEMA", "AI_SHADOW", input_schema={
            "type": "object", "properties": {"x": {"$ref": "#/defs/x"}},
        })
    with expect_error("AI_SLOT_SCHEMA_INVALID", 422):
        register(ctx, "BAD_SCHEMA2", "AI_SHADOW", output_schema={"type": "array"})

    # 无管理权限角色被拒绝
    with expect_error("AI_SCOPE_DENIED", 403):
        register(ctx, "ORDER_DENIED", "AI_SHADOW", actor_key="researcher")

    # 请求模式高于插槽批准模式被拒绝
    with expect_error("AI_MODE_DENIED", 403):
        invoke(ctx, "ORDER_SUGGEST", {"task": "check"}, requested_mode="AI_HITL")

    # 启停切换与版本条件更新
    disabled = facade.set_slot_enabled(ctx["admin"], "ORDER_SUGGEST", False)
    assert disabled["enabled"] is False
    enabled = facade.set_slot_enabled(ctx["admin"], "ORDER_SUGGEST", True)
    assert enabled["enabled"] is True
    latest = facade.get_slot(ctx["admin"], "ORDER_SUGGEST")
    assert latest["slot_version"] == 2


@pytest.mark.django_db(transaction=True)
def test_four_mode_routing_idempotency_hitl_and_evaluate():
    ctx = setup_ai("route")

    # 1) RULE_ONLY：不调用模型，走规则降级输出
    register(ctx, "VITAL_GUIDE", "RULE_ONLY")
    rule = invoke(ctx, "VITAL_GUIDE", {"task": "guide"}, idempotency_key="route-rule-1")
    assert rule["status"] == "SUCCEEDED" and rule["mode_used"] == "RULE_ONLY"
    assert rule["decision"] == "RULE_ONLY" and rule["applied"] is False
    assert rule["output"]["fallback"] is True
    replay = invoke(ctx, "VITAL_GUIDE", {"task": "guide"}, idempotency_key="route-rule-1")
    assert replay["replayed"] is True and replay["invocation_id"] == rule["invocation_id"]
    with expect_error("AI_IDEMPOTENCY_CONFLICT", 409):
        invoke(ctx, "VITAL_GUIDE", {"task": "other"}, idempotency_key="route-rule-1")

    # 2) AI_SHADOW：观测不应用
    register(ctx, "ORDER_SHADOW", "AI_SHADOW")
    shadow = invoke(ctx, "ORDER_SHADOW", {"task": "suggest"}, adapter=ok_adapter())
    assert shadow["status"] == "SUCCEEDED" and shadow["mode_used"] == "AI_SHADOW"
    assert shadow["decision"] == "OBSERVATION_ONLY" and shadow["applied"] is False
    assert shadow["output"]["applied"] is False and shadow["replayed"] is False

    # 3) AI_HITL：待人工确认 + 二次复核 + 申请人不得自确认
    register(ctx, "ORDER_HITL", "AI_HITL")
    hitl = invoke(ctx, "ORDER_HITL", {"task": "review"}, actor_key="doc",
                  adapter=ok_adapter())
    assert hitl["status"] == "AWAITING_HUMAN" and hitl["awaiting_confirmation"] is True
    assert hitl["decision"] == "AWAITING_HUMAN" and hitl["applied"] is False
    with expect_error("AI_HITL_UNAUTHORIZED", 403):
        facade.confirm_human(ctx["doc"], hitl["invocation_id"], "ACCEPT", "self")
    confirmed = facade.confirm_human(ctx["nurse"], hitl["invocation_id"], "ACCEPT", "ok")
    assert confirmed["status"] == "SUCCEEDED" and confirmed["decision"] == "ACCEPT"
    log = AIInvocationLog.objects.get(pk=hitl["invocation_id"])
    assert log.status == "SUCCEEDED" and log.finished_at is not None
    evaluated = facade.evaluate(
        ctx["doc"], "ORDER_HITL", hitl["invocation_id"], final_outcome="SUCCEEDED",
    )
    assert evaluated["agreement"] is True and evaluated["quality_score"] == 1.0
    with expect_error("AI_HITL_NOT_AWAITING", 409):
        facade.confirm_human(ctx["nurse"], hitl["invocation_id"], "REJECT", "late")

    # REJECT 路径
    hitl2 = invoke(ctx, "ORDER_HITL", {"task": "review2"}, actor_key="doc",
                   adapter=ok_adapter())
    rejected = facade.confirm_human(ctx["doc2"], hitl2["invocation_id"], "REJECT", "no")
    assert rejected["status"] == "REJECTED"

    # 4) AI_AUTO：非临床任务自动应用并输出命令摘要
    register(ctx, "FAQ_NAVIGATION", "AI_AUTO", whitelist_tags=["FAQ", "NAVIGATION"])
    auto = invoke(
        ctx, "FAQ_NAVIGATION", {"task": "navigate"}, adapter=ok_adapter(
            output={"candidate_command": {"action": "NAVIGATE", "target": "faq"}},
        ),
    )
    assert auto["status"] == "SUCCEEDED" and auto["mode_used"] == "AI_AUTO"
    assert auto["decision"] == "AUTO_ACCEPTED" and auto["applied"] is True
    assert len(auto["command_ref"]) == 64
    with expect_error("AI_MODE_DENIED", 403):
        invoke(ctx, "FAQ_NAVIGATION", {"task": "navigate"}, purpose="DOSE_CHECK",
               adapter=ok_adapter())


@pytest.mark.django_db(transaction=True)
def test_model_failure_degrades_and_circuit_open_blocks_model_call():
    ctx = setup_ai("deg")
    register(ctx, "ORDER_FAIL", "AI_HITL")

    first = invoke(ctx, "ORDER_FAIL", {"task": "a"}, adapter=fail_adapter("boom-1"))
    assert first["status"] == "DEGRADED" and first["mode_used"] == "RULE_ONLY"
    assert first["degraded_from"] == "AI_HITL"
    assert "ADAPTER_ERROR" in first["rule_codes"]
    assert first["output"]["fallback"] is True

    second = invoke(ctx, "ORDER_FAIL", {"task": "b"}, adapter=fail_adapter("boom-2"))
    assert second["status"] == "DEGRADED"
    third = invoke(ctx, "ORDER_FAIL", {"task": "c"}, adapter=fail_adapter("boom-3"))
    assert third["status"] == "DEGRADED"
    state = facade.circuit_get("ORDER_FAIL")
    assert state["state"] == "OPEN" and state["degraded_mode"] == "AI_SHADOW"
    assert state["failure_count"] >= 3

    calls = {"count": 0}

    def counting_adapter(slot, payload):
        calls["count"] += 1
        return {"output": {"ok": True}, "evidence": [{"ref": "e"}], "confidence": "0.9"}

    opened = invoke(ctx, "ORDER_FAIL", {"task": "d"}, adapter=counting_adapter)
    assert opened["status"] == "DEGRADED" and opened["mode_used"] == "RULE_ONLY"
    assert "CIRCUIT_OPEN" in opened["rule_codes"]
    assert calls["count"] == 0

    # 适配器返回非 JSON 文本映射为确定性 MALFORMED_JSON 降级
    register(ctx, "ORDER_MALFORMED", "AI_SHADOW")

    def bad_json(slot, payload):
        return "not-json"

    malformed = invoke(ctx, "ORDER_MALFORMED", {"task": "x"}, adapter=bad_json)
    assert malformed["status"] == "DEGRADED"
    assert "MALFORMED_JSON" in malformed["rule_codes"]

    # 模型成本超过预算同样降级
    register(ctx, "ORDER_BUDGET", "AI_SHADOW", cost_budget="0.0001")
    over = invoke(ctx, "ORDER_BUDGET", {"task": "cost"}, adapter=ok_adapter(cost="1.0000"))
    assert over["status"] == "DEGRADED"
    assert "COST_BUDGET_EXCEEDED" in over["rule_codes"]
