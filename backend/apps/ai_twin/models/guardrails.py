"""硬安全护栏规则、事件与故障熔断模型。"""

from __future__ import annotations

from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from .base import Entity, Versioned, nonneg, states
from .slots import SLOT_MODES

RULE_CATEGORIES = (
    "IDENTITY", "STATE", "DOSE", "ALLERGY_SKIN", "DUAL_SIGN", "REPORT",
    "FINANCE", "PRIVACY", "OUTPUT",
)
RULE_SEVERITIES = ("BLOCK", "REQUIRE_HUMAN", "REDACT", "WARN")
EVENT_RESULTS = ("PASS", "BLOCK", "REQUIRE_HUMAN", "REDACT", "ERROR")
CIRCUIT_STATES = ("CLOSED", "OPEN", "HALF_OPEN")
SIGNAL_TYPES = (
    "SCHEMA", "NO_EVIDENCE", "RULE_CONFLICT", "LATENCY", "COST",
    "PRIVACY", "QUALITY_DRIFT",
)


class GuardrailRule(Versioned):
    rule_key = models.CharField(max_length=96)
    rule_version = models.PositiveIntegerField(default=1)
    scope = models.CharField(max_length=64, default="default")
    category = models.CharField(max_length=24)
    expression = models.JSONField(default=dict)
    severity = models.CharField(max_length=16, default="BLOCK")
    enabled = models.BooleanField(default=True)
    effective_from = models.DateTimeField(default=timezone.now)
    created_by = models.UUIDField(null=True, blank=True)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_guardrail_rule"
        constraints = [
            states("category", RULE_CATEGORIES, "ai_rule_category_valid"),
            states("severity", RULE_SEVERITIES, "ai_rule_severity_valid"),
            models.CheckConstraint(condition=Q(rule_version__gt=0), name="ai_rule_version_gt0"),
            models.CheckConstraint(condition=Q(version__gte=0), name="ai_rule_version_gte0"),
            models.UniqueConstraint(
                fields=["rule_key", "rule_version"], name="ai_rule_key_version_uniq"
            ),
            models.UniqueConstraint(
                fields=["rule_key"], condition=Q(enabled=True), name="ai_rule_one_enabled"
            ),
        ]


class GuardrailEvent(Entity):
    invocation_id = models.UUIDField(null=True, blank=True, db_index=True)
    slot_key = models.CharField(max_length=96, blank=True, null=True)
    rule_key = models.CharField(max_length=96)
    rule_version = models.PositiveIntegerField(default=1)
    result = models.CharField(max_length=16)
    rule_codes = models.JSONField(default=list)
    context_digest = models.CharField(max_length=64)
    latency_us = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "ai_guardrail_event"
        constraints = [
            states("result", EVENT_RESULTS, "ai_gr_event_result_valid"),
            models.CheckConstraint(condition=Q(latency_us__gte=0), name="ai_gr_event_latency_gte0"),
            models.UniqueConstraint(
                fields=["invocation_id", "rule_key", "rule_version"],
                name="ai_gr_event_dedupe",
            ),
        ]
        indexes = [models.Index(fields=["invocation_id", "created_at"], name="ai_gr_event_inv_idx")]


class GuardrailConfig(models.Model):
    scope = models.CharField(max_length=64, primary_key=True)
    thresholds = models.JSONField(default=dict)
    whitelist = models.JSONField(default=dict)
    config_version = models.PositiveIntegerField(default=1)
    version = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_guardrail_config"
        constraints = [
            models.CheckConstraint(condition=Q(config_version__gt=0), name="ai_gr_cfg_version_gt0"),
            models.CheckConstraint(condition=Q(version__gte=0), name="ai_gr_cfg_version_gte0"),
        ]


class AICircuitState(models.Model):
    slot_key = models.CharField(max_length=96, primary_key=True)
    state = models.CharField(max_length=12, default="CLOSED")
    degraded_mode = models.CharField(max_length=16, default="RULE_ONLY")
    failure_count = models.PositiveIntegerField(default=0)
    success_count = models.PositiveIntegerField(default=0)
    window_started_at = models.DateTimeField(null=True, blank=True)
    opened_at = models.DateTimeField(null=True, blank=True)
    next_probe_at = models.DateTimeField(null=True, blank=True)
    half_open_probe_at = models.DateTimeField(null=True, blank=True)
    probe_inflight = models.BooleanField(default=False)
    version = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_circuit_state"
        constraints = [
            states("state", CIRCUIT_STATES, "ai_circuit_state_valid"),
            states("degraded_mode", SLOT_MODES, "ai_circuit_mode_valid"),
            nonneg("failure_count", "ai_circuit_failure_gte0"),
            nonneg("success_count", "ai_circuit_success_gte0"),
            models.CheckConstraint(condition=Q(version__gte=0), name="ai_circuit_version_gte0"),
            models.CheckConstraint(
                condition=~Q(state="OPEN") | Q(opened_at__isnull=False),
                name="ai_circuit_open_requires_time",
            ),
        ]


class CircuitTransition(Entity):
    slot_key = models.CharField(max_length=96, db_index=True)
    transition_seq = models.PositiveIntegerField(default=1)
    from_state = models.CharField(max_length=12)
    to_state = models.CharField(max_length=12)
    from_mode = models.CharField(max_length=16)
    to_mode = models.CharField(max_length=16)
    signal_type = models.CharField(max_length=24, blank=True, default="")
    reason = models.TextField(blank=True, default="")
    actor_id = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "ai_circuit_transition"
        constraints = [
            states("from_state", CIRCUIT_STATES, "ai_trans_from_state_valid"),
            states("to_state", CIRCUIT_STATES, "ai_trans_to_state_valid"),
            states("from_mode", SLOT_MODES, "ai_trans_from_mode_valid"),
            states("to_mode", SLOT_MODES, "ai_trans_to_mode_valid"),
            models.UniqueConstraint(
                fields=["slot_key", "transition_seq"], name="ai_trans_seq_uniq"
            ),
        ]
