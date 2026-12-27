"""声明式微插件定义与审计运行持久化模型。"""

from __future__ import annotations

import uuid

from django.db import models

SCOPE_LEVELS = ("PRIVATE", "DEPT_SHARED", "HOSPITAL_APPROVED")
PLUGIN_STATUSES = ("ACTIVE", "DISABLED", "TRIPPED")
AUDIT_RUN_MODES = ("SYNTHETIC_PREVIEW", "CLINICAL_RUN", "DRAFT_APPLY")
AUDIT_RUN_STATUSES = ("SUCCEEDED", "BLOCKED", "FAILED")


class MicroPluginDefinition(models.Model):
    plugin_id = models.UUIDField(
        primary_key=True, default=uuid.uuid4, editable=False,
    )
    plugin_key = models.CharField(max_length=80, unique=True)
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True, default="")
    scope_level = models.CharField(
        max_length=32, choices=[(v, v) for v in SCOPE_LEVELS], default="PRIVATE",
    )
    department_code = models.CharField(max_length=32, blank=True, default="")
    owner_id = models.CharField(max_length=64)
    owner_name = models.CharField(max_length=120, blank=True, default="")
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(
        max_length=24, choices=[(v, v) for v in PLUGIN_STATUSES], default="ACTIVE",
    )
    dsl_schema_version = models.CharField(
        max_length=40, default="micro_plugin_dsl_v1",
    )
    dsl_json = models.JSONField(default=dict)
    dsl_hash = models.CharField(max_length=64, blank=True, default="")
    prompt_summary = models.TextField(blank=True, default="")
    approved_by = models.CharField(max_length=64, blank=True, default="")
    approved_at = models.DateTimeField(null=True, blank=True)
    tripped_by = models.CharField(max_length=64, blank=True, default="")
    tripped_reason = models.TextField(blank=True, default="")
    tripped_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "ai_micro_plugin_definition"
        indexes = [
            models.Index(fields=["status", "scope_level"]),
            models.Index(fields=["owner_id"]),
        ]

    def __str__(self) -> str:
        return f"{self.plugin_key}@v{self.version}:{self.status}"


class MicroPluginAuditRun(models.Model):
    run_id = models.UUIDField(
        primary_key=True, default=uuid.uuid4, editable=False,
    )
    plugin = models.ForeignKey(
        MicroPluginDefinition, on_delete=models.PROTECT,
        related_name="audit_runs",
    )
    plugin_version = models.PositiveIntegerField(default=1)
    actor_id = models.CharField(max_length=64)
    actor_role = models.CharField(max_length=32)
    department_code = models.CharField(max_length=32, blank=True, default="")
    mode = models.CharField(
        max_length=32, choices=[(v, v) for v in AUDIT_RUN_MODES],
    )
    patient_id = models.CharField(max_length=64, blank=True, default="")
    encounter_id = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(
        max_length=24, choices=[(v, v) for v in AUDIT_RUN_STATUSES],
    )
    duration_ms = models.FloatField(default=0.0)
    input_digest = models.CharField(max_length=64, blank=True, default="")
    output_digest = models.CharField(max_length=64, blank=True, default="")
    error_code = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ai_micro_plugin_audit_run"
        indexes = [
            models.Index(fields=["plugin", "created_at"]),
            models.Index(fields=["actor_id", "mode"]),
        ]

    def __str__(self) -> str:
        return f"{self.plugin_id}:{self.mode}:{self.status}"
