"""检验报告与影像报告版本化模型。"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from .base import Entity, states, version_gte0

REPORT_STATUSES = (
    "DRAFT",
    "PRELIMINARY",
    "VERIFIED",
    "RELEASED",
    "LATE_AFTER_STOP",
    "QUARANTINED",
    "ARCHIVED",
)


def _report_common_constraints(prefix: str):
    return [
        states("status", REPORT_STATUSES, f"{prefix}_status"),
        version_gte0(f"{prefix}_version_gte0"),
        models.CheckConstraint(
            condition=Q(late_after_stop=False) | ~Q(status="RELEASED"),
            name=f"{prefix}_late_not_released",
        ),
    ]


class LabReport(Entity):
    specimen = models.ForeignKey(
        "diagnostics.Specimen", on_delete=models.PROTECT, related_name="lab_reports"
    )
    order_id = models.UUIDField(db_index=True)
    patient_id = models.UUIDField(db_index=True)
    encounter_id = models.UUIDField(db_index=True)
    version = models.PositiveBigIntegerField(default=1)
    status = models.CharField(max_length=24, default="DRAFT")
    result_json = models.JSONField(default=dict)
    snapshot_hash = models.CharField(max_length=64)
    current = models.BooleanField(default=False)
    late_after_stop = models.BooleanField(default=False)
    published_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.UUIDField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    released_by = models.UUIDField(null=True, blank=True)
    source_message_id = models.UUIDField(null=True, blank=True)
    rule_version = models.CharField(max_length=64, blank=True, default="")
    updated_at = models.DateTimeField(auto_now_add=False, null=True, blank=True)

    class Meta:
        db_table = "diagnostics_labreport"
        constraints = [
            models.UniqueConstraint(
                fields=["specimen", "version"], name="diag_labreport_spec_ver_uniq"
            ),
            models.UniqueConstraint(
                fields=["specimen"],
                condition=Q(current=True),
                name="diag_labreport_current_uniq",
            ),
            models.CheckConstraint(
                condition=Q(version__gte=1), name="diag_labreport_version_gte1"
            ),
            *_report_common_constraints("diag_labreport"),
        ]
        indexes = [
            models.Index(fields=["order_id", "current"]),
            models.Index(fields=["patient_id", "encounter_id"]),
        ]


class ImagingReport(Entity):
    order_id = models.UUIDField(db_index=True)
    accession_no = models.CharField(max_length=128, db_index=True)
    patient_id = models.UUIDField(db_index=True)
    encounter_id = models.UUIDField(db_index=True)
    version = models.PositiveBigIntegerField(default=1)
    status = models.CharField(max_length=24, default="DRAFT")
    report_json = models.JSONField(default=dict)
    snapshot_hash = models.CharField(max_length=64)
    current = models.BooleanField(default=False)
    late_after_stop = models.BooleanField(default=False)
    published_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.UUIDField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    released_by = models.UUIDField(null=True, blank=True)
    source_message_id = models.UUIDField(null=True, blank=True)
    rule_version = models.CharField(max_length=64, blank=True, default="")
    updated_at = models.DateTimeField(auto_now_add=False, null=True, blank=True)

    class Meta:
        db_table = "diagnostics_imagingreport"
        constraints = [
            models.UniqueConstraint(
                fields=["order_id", "version"], name="diag_imagingreport_order_ver_uniq"
            ),
            models.UniqueConstraint(
                fields=["order_id"],
                condition=Q(current=True),
                name="diag_imagingreport_current_uniq",
            ),
            models.CheckConstraint(
                condition=Q(version__gte=1), name="diag_imagingreport_version_gte1"
            ),
            *_report_common_constraints("diag_imagingreport"),
        ]
        indexes = [
            models.Index(fields=["order_id", "current"]),
            models.Index(fields=["patient_id", "encounter_id"]),
        ]
