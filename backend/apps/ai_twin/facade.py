"""模块 08 AI 原生插槽与数字孪生唯一公开门面。"""

from __future__ import annotations

from dawn_his.exceptions import DomainError

from .dto import GuardrailContextSnapshot, canonical_json, jsonable, sha256_digest
from .models import (
    AICircuitState, AIHumanDecision, AIInvocationLog, AIPluginSlot,
    CIRCUIT_STATES, CircuitTransition, EVENT_RESULTS, GuardrailConfig,
    GuardrailEvent, GuardrailRule, HUMAN_DECISIONS, INVOCATION_STATUSES,
    MicroPluginAuditRun, MicroPluginDefinition, MODE_ORDINAL, RULE_CATEGORIES,
    RULE_SEVERITIES, RUN_STATUSES, SCENARIO_TYPES, SIGNAL_TYPES, SLOT_MODES,
    SNAPSHOT_SOURCES, SimulationMetricPoint, SimulationRun, SimulationScenario,
    SimulationSnapshotRef, TERMINAL_RUN_STATUSES, TERMINAL_STATUSES,
)
from .services.circuit import (
    DEFAULT_THRESHOLDS, attempt_probe, circuit_state, complete_probe,
    effective_mode, evaluate_signal, lower_mode, min_mode, recover, record_signal,
    run_probe, snapshot as circuit_snapshot,
)
from .services.guardrails import GUARDRAIL_RULE_VERSION, post_check, pre_check
from .services.guardrails_context import (
    ALLOWED_EXPRESSION_OPS, check_context, check_rules, context_digest, parse_time,
    validate_expression,
)
from .services.human import confirm_human, evaluate, get_invocation, list_invocations
from .services.model_adapter import ModelCallError, call_model
from .services.plugin_dsl import (
    DEMO_CARDIOLOGY_PLUGIN_DSL, SYNTHETIC_PATIENT_SAMPLE, validate_plugin_dsl,
)
from .services.plugin_service import (
    create_or_update_plugin, ensure_demo_cardiology_plugin,
    execute_plugin_in_sandbox, generate_plugin_draft, get_plugin,
    list_visible_plugins, preview_plugin_synthetic, promote_plugin,
    record_plugin_draft_apply_audit, restore_plugin, trip_plugin,
    verify_plugin_for_draft_apply,
)
from .services.slots import (
    get_slot, invoke_slot, list_slots, register_slot, set_slot_enabled,
)
from .services.twin import (
    cancel_simulation, get_simulation, list_simulations, run_simulation,
    snapshot_meta, submit_simulation, validate_sim_params,
)

# 语义化别名（供组合根与测试稳定引用）
guardrail_pre_check = pre_check
guardrail_post_check = post_check
guardrail_context_check = check_context
circuit_evaluate = evaluate_signal
circuit_record_signal = record_signal
circuit_attempt_probe = attempt_probe
circuit_complete_probe = complete_probe
circuit_recover = recover
circuit_run_probe = run_probe
circuit_get = circuit_snapshot
twin_submit = submit_simulation
twin_run = run_simulation
twin_get = get_simulation
twin_list = list_simulations
twin_cancel = cancel_simulation
twin_snapshot = snapshot_meta
slot_register = register_slot
slot_get = get_slot
slot_list = list_slots
slot_set_enabled = set_slot_enabled
slot_invoke = invoke_slot
hitl_confirm = confirm_human
ai_evaluate = evaluate
invocation_get = get_invocation
invocation_list = list_invocations

__all__ = [
    "AICircuitState", "AIHumanDecision", "AIInvocationLog", "AIPluginSlot",
    "ALLOWED_EXPRESSION_OPS", "CIRCUIT_STATES", "CircuitTransition",
    "DEFAULT_THRESHOLDS", "DEMO_CARDIOLOGY_PLUGIN_DSL", "DomainError",
    "EVENT_RESULTS", "GUARDRAIL_RULE_VERSION",
    "GuardrailConfig", "GuardrailContextSnapshot", "GuardrailEvent", "GuardrailRule",
    "HUMAN_DECISIONS", "INVOCATION_STATUSES", "MODE_ORDINAL", "ModelCallError",
    "MicroPluginAuditRun", "MicroPluginDefinition",
    "RULE_CATEGORIES", "RULE_SEVERITIES", "RUN_STATUSES", "SCENARIO_TYPES",
    "SIGNAL_TYPES", "SLOT_MODES", "SNAPSHOT_SOURCES",
    "SYNTHETIC_PATIENT_SAMPLE", "SimulationMetricPoint",
    "SimulationRun", "SimulationScenario", "SimulationSnapshotRef",
    "TERMINAL_RUN_STATUSES", "TERMINAL_STATUSES",
    "ai_evaluate", "attempt_probe", "call_model", "cancel_simulation",
    "canonical_json", "check_context", "check_rules", "circuit_attempt_probe",
    "circuit_complete_probe", "circuit_evaluate", "circuit_get", "circuit_recover",
    "circuit_record_signal", "circuit_run_probe", "circuit_snapshot", "circuit_state", "complete_probe",
    "confirm_human", "context_digest", "create_or_update_plugin", "effective_mode",
    "ensure_demo_cardiology_plugin", "evaluate", "evaluate_signal",
    "execute_plugin_in_sandbox", "generate_plugin_draft", "get_invocation",
    "get_plugin", "get_simulation", "get_slot",
    "guardrail_context_check", "guardrail_post_check", "guardrail_pre_check",
    "hitl_confirm", "invocation_get", "invocation_list", "invoke_slot", "jsonable",
    "list_invocations", "list_simulations", "list_slots", "list_visible_plugins",
    "lower_mode", "min_mode",
    "parse_time", "post_check", "pre_check", "preview_plugin_synthetic",
    "promote_plugin", "record_plugin_draft_apply_audit", "record_signal", "recover",
    "restore_plugin", "run_probe",
    "register_slot", "run_simulation", "set_slot_enabled", "sha256_digest",
    "slot_get", "slot_invoke", "slot_list", "slot_register", "slot_set_enabled",
    "snapshot_meta", "submit_simulation", "trip_plugin", "twin_cancel", "twin_get",
    "twin_list", "twin_run", "twin_snapshot", "twin_submit",
    "validate_expression", "validate_plugin_dsl", "validate_sim_params",
    "verify_plugin_for_draft_apply",
]
