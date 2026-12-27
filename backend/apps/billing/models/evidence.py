"""医嘱执行确认证据核验留痕模型。"""

from __future__ import annotations

from django.db import models

from .base import Entity, states


class ExecutionEvidenceCheck(Entity):
    order_id = models.UUIDField(db_index=True)
    plan_id = models.UUIDField(null=True, blank=True, db_index=True)
    encounter_id = models.UUIDField(null=True, blank=True, db_index=True)
    patient_id = models.UUIDField(null=True, blank=True, db_index=True)
    action = models.CharField(max_length=32, default="EXECUTE")
    execution_type = models.CharField(max_length=32, default="MEDICATION")
    specimen_id = models.UUIDField(null=True, blank=True)
    decision = models.CharField(max_length=16, default="ALLOW")
    reason_code = models.CharField(max_length=64, blank=True, default="OK")
    evidence_snapshot = models.JSONField(default=dict)
    evidence_hash = models.CharField(max_length=64, default="")
    request_hash = models.CharField(max_length=64, blank=True, default="")
    actor_id = models.UUIDField(null=True, blank=True)
    idempotency_key = models.CharField(max_length=160, null=True, blank=True, unique=True)

    class Meta:
        db_table = "billing_executionevidencecheck"
        constraints = [
            states("decision", ("ALLOW", "DENY", "ALLOWED", "DENIED"),
                   "billing_exec_decision_valid"),
        ]
        indexes = [
            models.Index(fields=["order_id", "execution_type", "created_at"]),
            models.Index(fields=["specimen_id", "decision"]),
        ]

    @property
    def allowed(self) -> bool:
        return self.decision in ("ALLOW", "ALLOWED")
