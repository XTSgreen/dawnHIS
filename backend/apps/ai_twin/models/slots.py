"""AI 插槽声明、调用日志与人工决定模型。"""

from __future__ import annotations

from decimal import Decimal

from django.db import models
from django.db.models import F, Q

from .base import Entity, Versioned, nonneg, states

SLOT_MODES = ("RULE_ONLY", "AI_SHADOW", "AI_HITL", "AI_AUTO")
MODE_ORDINAL = {name: idx for idx, name in enumerate(SLOT_MODES)}
INVOCATION_STATUSES = (
    "PENDING", "RUNNING", "SUCCEEDED", "REJECTED", "TIMED_OUT", "FAILED",
    "DEGRADED", "AWAITING_HUMAN",
)
TERMINAL_STATUSES = ("SUCCEEDED", "REJECTED", "TIMED_OUT", "FAILED", "DEGRADED")
HUMAN_DECISIONS = ("ACCEPT", "REJECT", "OVERRIDE")


class AIPluginSlot(Versioned):
    slot_key = models.CharField(max_length=96, db_index=True)
    slot_version = models.PositiveIntegerField(default=1)
    mode = models.CharField(max_length=16, default="RULE_ONLY")
    input_schema = models.JSONField(default=dict)
    output_schema = models.JSONField(default=dict)
    data_scope = models.JSONField(default=dict)
    evidence_required = models.BooleanField(default=True)
    min_confidence = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.0000")
    )
    model_version = models.CharField(max_length=128)
    prompt_version = models.CharField(max_length=128)
    timeout_ms = models.PositiveIntegerField(default=3000)
    cost_budget = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal("0.0000")
    )
    owner = models.CharField(max_length=128)
    fallback_mode = models.CharField(max_length=16, default="RULE_ONLY")
    whitelist_tags = models.JSONField(default=list, blank=True)
    enabled = models.BooleanField(default=False)
    # version 继承自 Versioned，作为配置版本条件更新字段。

    class Meta:
        db_table = "ai_plugin_slot"
        constraints = [
            states("mode", SLOT_MODES, "ai_slot_mode_valid"),
            states("fallback_mode", SLOT_MODES, "ai_slot_fallback_valid"),
            models.CheckConstraint(
                condition=(
                    (Q(mode="RULE_ONLY") & Q(fallback_mode="RULE_ONLY"))
                    | (Q(mode="AI_SHADOW") & Q(fallback_mode__in=("RULE_ONLY", "AI_SHADOW")))
                    | (Q(mode="AI_HITL") & Q(fallback_mode__in=("RULE_ONLY", "AI_SHADOW", "AI_HITL")))
                    | Q(mode="AI_AUTO")
                ),
                name="ai_slot_fallback_not_higher",
            ),
            models.CheckConstraint(
                condition=Q(timeout_ms__gte=100, timeout_ms__lte=30000),
                name="ai_slot_timeout_range",
            ),
            nonneg("cost_budget", "ai_slot_cost_budget_gte0"),
            models.CheckConstraint(
                condition=Q(min_confidence__gte=0, min_confidence__lte=1),
                name="ai_slot_min_conf_range",
            ),
            models.CheckConstraint(condition=Q(slot_version__gt=0), name="ai_slot_version_gt0"),
            models.CheckConstraint(condition=Q(version__gte=0), name="ai_slot_version_gte0"),
            models.UniqueConstraint(
                fields=["slot_key", "slot_version"], name="ai_slot_key_version_uniq"
            ),
            models.UniqueConstraint(
                fields=["slot_key"], condition=Q(enabled=True), name="ai_slot_one_enabled"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.slot_key}@v{self.slot_version}:{self.mode}"


class AIInvocationLog(Versioned):
    slot = models.ForeignKey(
        AIPluginSlot, on_delete=models.PROTECT, related_name="invocations"
    )
    slot_key = models.CharField(max_length=96, db_index=True)
    slot_version = models.PositiveIntegerField(default=1)
    requester_id = models.UUIDField(db_index=True)
    subject_ref = models.CharField(max_length=128, blank=True, default="")
    purpose = models.CharField(max_length=64, blank=True, default="")
    idempotency_key = models.CharField(max_length=160, unique=True)
    request_digest = models.CharField(max_length=64)
    request_payload_redacted = models.JSONField(default=dict)
    guardrail_context = models.JSONField(default=dict)
    mode_requested = models.CharField(max_length=16, default="RULE_ONLY")
    mode_used = models.CharField(max_length=16, default="RULE_ONLY")
    degraded_from = models.CharField(max_length=16, blank=True, default="")
    status = models.CharField(max_length=16, default="PENDING")
    output = models.JSONField(default=dict)
    evidence = models.JSONField(default=list)
    confidence = models.DecimalField(
        max_digits=5, decimal_places=4, default=Decimal("0.0000")
    )
    rule_codes = models.JSONField(default=list)
    latency_ms = models.PositiveIntegerField(default=0)
    cost = models.DecimalField(
        max_digits=18, decimal_places=4, default=Decimal("0.0000")
    )
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "ai_invocation_log"
        constraints = [
            states("status", INVOCATION_STATUSES, "ai_inv_status_valid"),
            states("mode_requested", SLOT_MODES, "ai_inv_mode_req_valid"),
            states("mode_used", SLOT_MODES, "ai_inv_mode_used_valid"),
            models.CheckConstraint(
                condition=Q(confidence__gte=0, confidence__lte=1),
                name="ai_inv_confidence_range",
            ),
            nonneg("cost", "ai_inv_cost_gte0"),
            models.CheckConstraint(condition=Q(version__gte=0), name="ai_inv_version_gte0"),
            models.CheckConstraint(
                condition=Q(finished_at__isnull=True) | Q(finished_at__gte=F("created_at")),
                name="ai_inv_finished_after_created",
            ),
        ]
        indexes = [
            models.Index(fields=["slot_key", "status"], name="ai_inv_slot_status_idx"),
            models.Index(fields=["requester_id", "created_at"], name="ai_inv_requester_idx"),
        ]


class AIHumanDecision(Versioned):
    invocation = models.OneToOneField(
        AIInvocationLog, on_delete=models.PROTECT, related_name="human_decision"
    )
    decider_id = models.UUIDField()
    requester_id = models.UUIDField()
    decision = models.CharField(max_length=12)
    reason = models.TextField(blank=True, default="")
    decided_at = models.DateTimeField()

    class Meta:
        db_table = "ai_human_decision"
        constraints = [
            states("decision", HUMAN_DECISIONS, "ai_human_decision_valid"),
            models.CheckConstraint(
                condition=~Q(decider_id=F("requester_id")), name="ai_human_decider_distinct"
            ),
            models.CheckConstraint(condition=Q(version__gte=0), name="ai_human_version_gte0"),
        ]
