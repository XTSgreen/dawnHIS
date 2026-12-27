"""五级质控、院感预警上报与院长 BI 模型。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from dawn_his.exceptions import DomainError

from .base import Entity, Versioned, states


def _default_export_expiry():
    return timezone.now() + timedelta(hours=2)


def _new_watermark():
    return "WM-" + uuid.uuid4().hex[:16].upper()


class QCRulePackage(Versioned):
    code = models.CharField(max_length=64)

    def __init__(self, *args, **kwargs):
        if "dsl_json" in kwargs and "dsl_jsonb" not in kwargs:
            kwargs["dsl_jsonb"] = kwargs.pop("dsl_json")
        super().__init__(*args, **kwargs)

    @property
    def dsl_json(self):
        return self.dsl_jsonb

    @dsl_json.setter
    def dsl_json(self, value):
        self.dsl_jsonb = value
    version = models.PositiveIntegerField(default=1)
    dsl_jsonb = models.JSONField(default=dict)
    effective_from = models.DateTimeField(default=timezone.now)
    status = models.CharField(max_length=16, default="PUBLISHED")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["code", "version"], name="emr_qc_pkg_code_version"),
            states("status", ("DRAFT", "PUBLISHED", "DEPRECATED"), "emr_qc_pkg_status"),
        ]


class EMRQualityDefect(Versioned):
    def __init__(self, *args, **kwargs):
        if "evidence_json" in kwargs and "evidence_jsonb" not in kwargs:
            kwargs["evidence_jsonb"] = kwargs.pop("evidence_json")
        super().__init__(*args, **kwargs)

    @property
    def evidence_json(self):
        return self.evidence_jsonb

    @evidence_json.setter
    def evidence_json(self, value):
        self.evidence_jsonb = value
    encounter_id = models.UUIDField(db_index=True)
    note_id = models.UUIDField()
    note_version = models.ForeignKey(
        "emr.ClinicalNoteVersion", on_delete=models.PROTECT, related_name="quality_defects",
    )
    rule_code = models.CharField(max_length=64)
    rule_version = models.PositiveIntegerField(default=1)
    severity = models.CharField(max_length=16, default="MEDIUM")
    status = models.CharField(max_length=16, default="OPEN")
    assignee_id = models.UUIDField(null=True, blank=True)
    evidence_jsonb = models.JSONField(default=dict)

    class Meta:
        constraints = [
            states("severity", ("LOW", "MEDIUM", "HIGH", "CRITICAL"), "emr_defect_severity"),
            states(
                "status", ("OPEN", "RECTIFYING", "CLOSED", "APPEALED", "REOPENED"),
                "emr_defect_status",
            ),
            models.UniqueConstraint(
                fields=["encounter_id", "rule_code", "note_version"],
                condition=Q(status__in=("OPEN", "RECTIFYING", "APPEALED", "REOPENED")),
                name="emr_defect_active_uniq",
            ),
        ]


class QualityRectification(Entity):
    defect = models.ForeignKey(
        EMRQualityDefect, on_delete=models.PROTECT, related_name="rectifications",
    )
    action = models.CharField(max_length=24, default="RECTIFY")
    evidence_refs = models.JSONField(default=list)
    summary = models.TextField(blank=True, default="")
    submitted_by = models.UUIDField()
    reviewed_by = models.UUIDField(null=True, blank=True)
    status = models.CharField(max_length=16, default="SUBMITTED")
    submitted_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(reviewed_by__isnull=True) | ~Q(reviewed_by=F("submitted_by")),
                name="emr_rect_distinct_reviewer",
            ),
            states("status", ("SUBMITTED", "REVIEWED", "ACCEPTED", "REJECTED"), "emr_rect_status"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise DomainError("IMMUTABLE_ROW", "QualityRectification 仅可追加", 409)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise DomainError("IMMUTABLE_ROW", "QualityRectification 不可删除", 409)


class InfectionAlert(Versioned):
    def __init__(self, *args, **kwargs):
        if "evidence_json" in kwargs and "evidence_jsonb" not in kwargs:
            kwargs["evidence_jsonb"] = kwargs.pop("evidence_json")
        super().__init__(*args, **kwargs)

    @property
    def evidence_json(self):
        return self.evidence_jsonb

    @evidence_json.setter
    def evidence_json(self, value):
        self.evidence_jsonb = value
    encounter_id = models.UUIDField(db_index=True)
    patient_id = models.UUIDField()
    rule_code = models.CharField(max_length=64)
    risk_level = models.CharField(max_length=16, default="MEDIUM")
    evidence_jsonb = models.JSONField(default=dict)
    status = models.CharField(max_length=16, default="DETECTED")
    detected_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            states("risk_level", ("LOW", "MEDIUM", "HIGH", "CRITICAL"), "emr_inf_risk"),
            states(
                "status", ("DETECTED", "ACKNOWLEDGED", "REPORTED", "DISMISSED"),
                "emr_inf_alert_status",
            ),
            models.UniqueConstraint(
                fields=["encounter_id", "rule_code"],
                condition=Q(status__in=("DETECTED", "ACKNOWLEDGED")),
                name="emr_inf_alert_active_uniq",
            ),
        ]


class InfectionReport(Entity):
    alert = models.OneToOneField(
        InfectionAlert, on_delete=models.PROTECT, related_name="report",
    )

    def __init__(self, *args, **kwargs):
        if "content_json" in kwargs and "content_jsonb" not in kwargs:
            kwargs["content_jsonb"] = kwargs.pop("content_json")
        super().__init__(*args, **kwargs)

    @property
    def content_json(self):
        return self.content_jsonb

    @content_json.setter
    def content_json(self, value):
        self.content_jsonb = value
    encounter_id = models.UUIDField(db_index=True)
    report_type = models.CharField(max_length=32, default="INFECTION")
    content_jsonb = models.JSONField(default=dict)
    reporter_id = models.UUIDField()
    reported_at = models.DateTimeField(default=timezone.now)
    status = models.CharField(max_length=16, default="REPORTED")

    class Meta:
        constraints = [
            states("status", ("REPORTED", "CORRECTED"), "emr_inf_report_status"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise DomainError("IMMUTABLE_ROW", "InfectionReport 仅可追加", 409)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise DomainError("IMMUTABLE_ROW", "InfectionReport 不可删除", 409)


class DirectorBIFact(Entity):
    metric_code = models.CharField(max_length=64, db_index=True)
    metric_version = models.PositiveIntegerField(default=1)
    definition_hash = models.CharField(max_length=64, default="")
    period_start = models.DateTimeField(default=timezone.now)
    period_end = models.DateTimeField(default=timezone.now)
    org_key = models.CharField(max_length=64, db_index=True)
    dimension_key = models.CharField(max_length=64, blank=True, default="")
    dimension_value = models.CharField(max_length=128, blank=True, default="")
    metric_value = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    sample_count = models.PositiveIntegerField(default=0)
    as_of = models.DateTimeField(default=timezone.now)
    refresh_batch = models.CharField(max_length=64, blank=True, default="")


class BIExportJob(Versioned):
    requester_id = models.UUIDField()
    query_hash = models.CharField(max_length=64)
    scope_json = models.JSONField(default=dict)
    status = models.CharField(max_length=16, default="PENDING")
    file_ref = models.CharField(max_length=256, blank=True, default="")
    idempotency_key = models.CharField(max_length=128, unique=True, null=True, blank=True)
    watermark_id = models.CharField(max_length=64, unique=True, default=_new_watermark)
    expires_at = models.DateTimeField(default=_default_export_expiry)

    class Meta:
        constraints = [
            states(
                "status",
                ("PENDING", "RUNNING", "READY", "DOWNLOADED", "EXPIRED", "FAILED", "CANCELLED"),
                "emr_bi_export_status",
            ),
            models.CheckConstraint(
                condition=Q(expires_at__gt=F("created_at")), name="emr_bi_export_window",
            ),
        ]


class EMRCommandReceipt(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    request_hash = models.CharField(max_length=64)
    result = models.JSONField(default=dict)
