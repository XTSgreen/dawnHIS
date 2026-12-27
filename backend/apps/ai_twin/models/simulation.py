"""数字孪生温启动 What-If 仿真场景、运行与快照引用模型。"""

from __future__ import annotations

from decimal import Decimal

from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from .base import Entity, Versioned, nonneg, states

SCENARIO_TYPES = ("BED", "SCHEDULE", "QUEUE")
RUN_STATUSES = ("QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELED")
TERMINAL_RUN_STATUSES = ("SUCCEEDED", "FAILED", "CANCELED")
SNAPSHOT_SOURCES = ("resource", "patient")


class SimulationScenario(Versioned):
    scenario_type = models.CharField(max_length=16)
    params = models.JSONField(default=dict)
    schema_version = models.PositiveIntegerField(default=1)
    seed = models.BigIntegerField()
    horizon_min = models.PositiveIntegerField(default=60)
    snapshot_digest = models.CharField(max_length=64)
    baseline_snapshot_digest = models.CharField(max_length=64, blank=True, default="")
    label = models.CharField(max_length=128, blank=True, default="")
    purpose = models.CharField(max_length=64, blank=True, default="")
    created_by = models.UUIDField(db_index=True)
    tenant_id = models.UUIDField(db_index=True)
    idempotency_key = models.CharField(max_length=160)
    request_digest = models.CharField(max_length=64)

    class Meta:
        db_table = "ai_simulation_scenario"
        constraints = [
            states("scenario_type", SCENARIO_TYPES, "ai_sim_scenario_type_valid"),
            models.CheckConstraint(
                condition=Q(horizon_min__gte=1, horizon_min__lte=43200),
                name="ai_sim_horizon_range",
            ),
            models.CheckConstraint(condition=Q(schema_version__gt=0), name="ai_sim_schema_gt0"),
            models.CheckConstraint(condition=Q(version__gte=0), name="ai_sim_scenario_version_gte0"),
            models.UniqueConstraint(
                fields=["tenant_id", "idempotency_key"], name="ai_sim_tenant_idem_uniq"
            ),
        ]
        indexes = [
            models.Index(fields=["tenant_id", "created_by"], name="ai_sim_tenant_creator_idx"),
        ]


class SimulationRun(Versioned):
    scenario = models.ForeignKey(
        SimulationScenario, on_delete=models.PROTECT, related_name="runs"
    )
    status = models.CharField(max_length=12, default="QUEUED")
    lease_id = models.UUIDField(null=True, blank=True, db_index=True)
    worker_id = models.CharField(max_length=96, blank=True, default="")
    started_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    attempt = models.PositiveIntegerField(default=1)
    error_code = models.CharField(max_length=64, blank=True, default="")
    error_detail = models.TextField(blank=True, default="")
    metrics = models.JSONField(null=True, blank=True)
    baseline_metrics = models.JSONField(null=True, blank=True)
    delta = models.JSONField(null=True, blank=True)
    result_digest = models.CharField(max_length=64, blank=True, default="")
    assumptions = models.JSONField(default=list, blank=True)
    warnings = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = "ai_simulation_run"
        constraints = [
            states("status", RUN_STATUSES, "ai_sim_run_status_valid"),
            models.CheckConstraint(condition=Q(attempt__gte=0), name="ai_sim_attempt_gte0"),
            models.CheckConstraint(condition=Q(version__gte=0), name="ai_sim_run_version_gte0"),
            models.UniqueConstraint(
                fields=["scenario", "attempt"], name="ai_sim_run_attempt_uniq"
            ),
            models.CheckConstraint(
                condition=Q(finished_at__isnull=True)
                | (Q(started_at__isnull=False) & Q(finished_at__gte=F("started_at"))),
                name="ai_sim_run_finished_after_start",
            ),
        ]
        indexes = [models.Index(fields=["status", "created_at"], name="ai_sim_run_status_idx")]


class SimulationSnapshotRef(Entity):
    run = models.ForeignKey(
        SimulationRun, on_delete=models.PROTECT, related_name="snapshot_refs"
    )
    source = models.CharField(max_length=16, default="resource")
    schema_version = models.PositiveIntegerField(default=1)
    digest = models.CharField(max_length=64)
    source_version = models.BigIntegerField(default=0)
    captured_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ai_simulation_snapshot_ref"
        constraints = [
            states("source", SNAPSHOT_SOURCES, "ai_sim_snapshot_source_valid"),
            models.CheckConstraint(condition=Q(source_version__gte=0), name="ai_sim_snapshot_ver_gte0"),
            models.UniqueConstraint(fields=["run", "source"], name="ai_sim_snapshot_run_source_uniq"),
        ]


class SimulationMetricPoint(Entity):
    run = models.ForeignKey(
        SimulationRun, on_delete=models.PROTECT, related_name="metric_points"
    )
    metric_key = models.CharField(max_length=64)
    bucket_start = models.DateTimeField()
    value = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0.0000"))
    unit = models.CharField(max_length=16, blank=True, default="")

    class Meta:
        db_table = "ai_simulation_metric_point"
        constraints = [
            nonneg("value", "ai_sim_metric_value_gte0"),
            models.UniqueConstraint(
                fields=["run", "metric_key", "bucket_start"],
                name="ai_sim_metric_point_uniq",
            ),
        ]
