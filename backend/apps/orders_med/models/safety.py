"""皮试双签、独立审批令牌、PRN 守卫与统一给药模型。"""

from __future__ import annotations

from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from .base import Entity, Versioned, states
from .orders import ClinicalOrder, OrderExecutionPlan

SKIN_TEST_STATUSES = ("ORDERED", "COMPLETED", "EXPIRED", "CANCELLED")
SKIN_TEST_RESULTS = ("PENDING", "NEGATIVE", "POSITIVE")
OVERRIDE_TYPES = ("WINDOW_OVERRIDE", "MIN_INTERVAL_OVERRIDE")
OVERRIDE_STATUSES = ("ISSUED", "CONSUMED", "EXPIRED", "REVOKED")
MAR_STATUSES = ("EXECUTED", "RETROSPECTIVE")


class ClinicalOverrideApproval(Versioned):
    approval_no = models.CharField(max_length=64, unique=True)
    token_hash = models.CharField(max_length=64, unique=True)
    request_version = models.PositiveIntegerField(default=1)
    patient_id = models.UUIDField()
    encounter_id = models.UUIDField()
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="override_approvals")
    plan = models.ForeignKey(OrderExecutionPlan, on_delete=models.PROTECT, related_name="override_approvals")
    override_type = models.CharField(max_length=32)
    reason_code = models.CharField(max_length=64)
    reason_text = models.TextField(blank=True, default="")
    dose = models.DecimalField(max_digits=18, decimal_places=4)
    drug_code = models.CharField(max_length=64)
    requester_id = models.UUIDField()
    approver_id = models.UUIDField()
    approver_role_snapshot = models.CharField(max_length=32)
    session_hash = models.CharField(max_length=64)
    auth_nonce = models.UUIDField()
    action_hash = models.CharField(max_length=64)
    issued_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=16, default="ISSUED")
    consumed_at = models.DateTimeField(null=True, blank=True)
    consumed_by = models.UUIDField(null=True, blank=True)
    consumed_mar_id = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "orders_med_clinicaloverrideapproval"
        constraints = [
            models.UniqueConstraint(
                fields=["order", "override_type", "request_version"],
                name="om_approval_order_type_ver_uniq",
            ),
            models.UniqueConstraint(fields=["session_hash", "auth_nonce"], name="om_approval_session_nonce_uniq"),
            models.CheckConstraint(condition=~Q(approver_id=F("requester_id")), name="om_approval_distinct"),
            models.CheckConstraint(condition=Q(expires_at__gt=F("issued_at")), name="om_approval_expiry"),
            models.CheckConstraint(condition=Q(dose__gt=0), name="om_approval_dose_gt0"),
            states("override_type", OVERRIDE_TYPES, "om_approval_type"),
            states("status", OVERRIDE_STATUSES, "om_approval_status"),
            models.CheckConstraint(
                condition=(Q(status="CONSUMED") & Q(consumed_at__isnull=False) & Q(consumed_by__isnull=False))
                | (~Q(status="CONSUMED") & Q(consumed_at__isnull=True) & Q(consumed_by__isnull=True)),
                name="om_approval_consumed_consistent",
            ),
            models.CheckConstraint(
                condition=Q(consumed_at__isnull=True) | Q(consumed_at__gte=F("issued_at")),
                name="om_approval_consumed_time",
            ),
        ]


class OverrideConsumption(Entity):
    approval = models.OneToOneField(
        ClinicalOverrideApproval, on_delete=models.PROTECT, related_name="consumption",
    )
    approval_no = models.CharField(max_length=64)
    mar_id = models.UUIDField(unique=True)
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="override_consumptions")
    plan = models.ForeignKey(OrderExecutionPlan, on_delete=models.PROTECT, related_name="override_consumptions")
    override_type = models.CharField(max_length=32)
    consumed_by = models.UUIDField()
    consumed_at = models.DateTimeField()
    action_hash_snapshot = models.CharField(max_length=64)

    class Meta:
        db_table = "orders_med_overrideconsumption"
        constraints = [
            states("override_type", OVERRIDE_TYPES, "om_consumption_type"),
        ]


class OverrideAuthEvidence(Entity):
    approval = models.ForeignKey(
        ClinicalOverrideApproval, on_delete=models.PROTECT, related_name="auth_evidence",
    )
    approver_id = models.UUIDField()
    session_id_hash = models.CharField(max_length=64)
    auth_method = models.CharField(max_length=32, default="PASSWORD_REAUTH")
    reauth_at = models.DateTimeField()
    role_snapshot = models.CharField(max_length=32)
    outcome = models.CharField(max_length=16, default="ISSUED")
    reason_code = models.CharField(max_length=64, default="")

    class Meta:
        db_table = "orders_med_overrideauthevidence"


class SkinTestRecord(Versioned):
    plan = models.OneToOneField(OrderExecutionPlan, on_delete=models.PROTECT, related_name="skin_test")
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="skin_tests")
    encounter_id = models.UUIDField()
    patient_id = models.UUIDField()
    drug_code = models.CharField(max_length=64)
    test_type = models.CharField(max_length=32, default="INTRADERMAL")
    result = models.CharField(max_length=16, default="PENDING")
    status = models.CharField(max_length=16, default="ORDERED")
    executed_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    valid_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        db_table = "orders_med_skintestrecord"
        constraints = [
            states("status", SKIN_TEST_STATUSES, "om_skin_status"),
            states("result", SKIN_TEST_RESULTS, "om_skin_result"),
            models.CheckConstraint(
                condition=~Q(status="COMPLETED")
                | (Q(result__in=("NEGATIVE", "POSITIVE"))
                   & Q(completed_at__isnull=False) & Q(valid_until__isnull=False)),
                name="om_skin_completed_requires_result",
            ),
            models.CheckConstraint(
                condition=Q(valid_until__isnull=True) | Q(completed_at__isnull=True)
                | Q(valid_until__gt=F("completed_at")),
                name="om_skin_validity_window",
            ),
        ]
        indexes = [
            models.Index(fields=["patient_id", "drug_code", "-created_at", "-id"], name="om_skin_latest_idx"),
        ]


class SkinTestSignature(Entity):
    skin_test = models.ForeignKey(SkinTestRecord, on_delete=models.PROTECT, related_name="signatures")
    signer_id = models.UUIDField()
    signer_role_snapshot = models.CharField(max_length=32, default="")
    auth_method = models.CharField(max_length=32, default="PASSWORD_REAUTH")
    signature_hash = models.CharField(max_length=64)
    signed_at = models.DateTimeField()
    signer_slot = models.CharField(max_length=1)

    class Meta:
        db_table = "orders_med_skintestsignature"
        constraints = [
            models.UniqueConstraint(fields=["skin_test", "signer_id"], name="om_skin_sig_signer_uniq"),
            models.UniqueConstraint(fields=["skin_test", "signer_slot"], name="om_skin_sig_slot_uniq"),
            states("signer_slot", ("A", "B"), "om_skin_sig_slot"),
        ]


class SkinTestRule(Versioned):
    drug_code = models.CharField(max_length=64)
    test_type = models.CharField(max_length=32, default="INTRADERMAL")
    validity_hours = models.PositiveIntegerField(default=72)
    required = models.BooleanField(default=True)
    status = models.CharField(max_length=16, default="PUBLISHED")
    checksum = models.CharField(max_length=64, default="")

    class Meta:
        db_table = "orders_med_skintestrule"
        constraints = [
            models.UniqueConstraint(
                fields=["drug_code", "test_type", "version"], name="om_skin_rule_code_type_ver_uniq",
            ),
            models.CheckConstraint(condition=Q(validity_hours__gt=0), name="om_skin_rule_validity_gt0"),
        ]


class DrugCrossReactionCode(Entity):
    source_drug_code = models.CharField(max_length=64)
    target_drug_code = models.CharField(max_length=64)
    rule_version = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=16, default="ACTIVE")

    class Meta:
        db_table = "orders_med_drugcrossreactioncode"
        constraints = [
            models.UniqueConstraint(
                fields=["source_drug_code", "target_drug_code", "rule_version"],
                name="om_cross_reaction_uniq",
            ),
        ]


class SkinTestGateEvidence(Entity):
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="skin_gate_evidences")
    plan = models.ForeignKey(OrderExecutionPlan, on_delete=models.PROTECT, related_name="skin_gate_evidences")
    skin_test = models.ForeignKey(
        SkinTestRecord, on_delete=models.PROTECT, null=True, blank=True,
        related_name="gate_evidences",
    )
    matched_record_id = models.UUIDField(null=True, blank=True)
    status_snapshot = models.CharField(max_length=16, blank=True, default="")
    result_snapshot = models.CharField(max_length=16, blank=True, default="")
    valid_until_snapshot = models.DateTimeField(null=True, blank=True)
    checked_at = models.DateTimeField()
    decision = models.CharField(max_length=8)
    reason_code = models.CharField(max_length=64, blank=True, default="")
    drug_code = models.CharField(max_length=64)
    rule_version = models.CharField(max_length=64, default="")

    class Meta:
        db_table = "orders_med_skintestgateevidence"
        constraints = [
            states("decision", ("ALLOW", "BLOCK"), "om_skin_gate_decision"),
        ]


class MedicationTask(Versioned):
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="med_tasks")
    plan = models.ForeignKey(OrderExecutionPlan, on_delete=models.PROTECT, related_name="med_tasks")
    patient_id = models.UUIDField()
    task_type = models.CharField(max_length=32, default="MEDICATION_ADMIN")
    status = models.CharField(max_length=16, default="PENDING")
    completed_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "orders_med_medicationtask"
        constraints = [
            states("status", ("PENDING", "COMPLETED", "CANCELLED"), "om_task_status"),
        ]


class MedicationAdministration(Versioned):
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="administrations")
    plan = models.ForeignKey(OrderExecutionPlan, on_delete=models.PROTECT, related_name="administrations")
    admin_seq = models.PositiveIntegerField(default=1)
    encounter_id = models.UUIDField()
    patient_id = models.UUIDField()
    patient_no = models.CharField(max_length=64)
    drug_code = models.CharField(max_length=64)
    batch = models.ForeignKey(
        "orders_med.DrugInventoryBatch", on_delete=models.PROTECT, related_name="administrations",
        null=True, blank=True,
    )
    batch_no = models.CharField(max_length=64)
    dose_given = models.DecimalField(max_digits=18, decimal_places=4)
    route = models.CharField(max_length=16)
    administered_at = models.DateTimeField()
    is_retrospective = models.BooleanField(default=False)
    retrospective_review_id = models.UUIDField(null=True, blank=True)
    approval_no = models.CharField(max_length=64, blank=True, default="")
    min_interval_minutes_snapshot = models.PositiveIntegerField(default=0)
    executed_by = models.UUIDField()
    status = models.CharField(max_length=16, default="EXECUTED")
    idempotency_key = models.CharField(max_length=128, unique=True)

    class Meta:
        db_table = "orders_med_medicationadministration"
        constraints = [
            models.UniqueConstraint(fields=["plan", "admin_seq"], name="om_mar_plan_seq_uniq"),
            models.CheckConstraint(condition=Q(dose_given__gt=0), name="om_mar_dose_gt0"),
            models.CheckConstraint(condition=~Q(patient_no=""), name="om_mar_patient_no_nonempty"),
            models.CheckConstraint(condition=~Q(batch_no=""), name="om_mar_batch_no_nonempty"),
            models.CheckConstraint(condition=~Q(route=""), name="om_mar_route_nonempty"),
            models.CheckConstraint(
                condition=(Q(is_retrospective=True) & Q(status="RETROSPECTIVE"))
                | (Q(is_retrospective=False) & Q(status="EXECUTED")),
                name="om_mar_retro_flag_matches_status",
            ),
            models.CheckConstraint(
                condition=Q(is_retrospective=False) | Q(retrospective_review_id__isnull=False),
                name="om_mar_retro_requires_review",
            ),
            states("status", MAR_STATUSES, "om_mar_status"),
        ]
        indexes = [
            models.Index(fields=["order", "administered_at"]),
            models.Index(fields=["patient_id", "administered_at"]),
        ]


class MedAdminEventLink(Entity):
    mar = models.OneToOneField(MedicationAdministration, on_delete=models.PROTECT, related_name="event_link")
    event_id = models.UUIDField(unique=True)
    task = models.OneToOneField(MedicationTask, on_delete=models.PROTECT, related_name="mar_link")

    class Meta:
        db_table = "orders_med_medadmineventlink"


class RetrospectiveAdminReview(Entity):
    mar_id = models.UUIDField(unique=True)
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="retro_reviews")
    plan = models.ForeignKey(OrderExecutionPlan, on_delete=models.PROTECT, related_name="retro_reviews")
    reason_code = models.CharField(max_length=64)
    evidence_ref = models.CharField(max_length=256)
    reviewer_a = models.UUIDField()
    reviewer_b = models.UUIDField()
    reviewed_at = models.DateTimeField()

    class Meta:
        db_table = "orders_med_retrospectiveadminreview"
        constraints = [
            models.CheckConstraint(condition=~Q(reviewer_a=F("reviewer_b")), name="om_retro_reviewers_distinct"),
        ]
