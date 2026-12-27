"""医嘱、CPOE 安全规则、执行计划、PRN 守卫与 LONG 绑定模型。"""

from __future__ import annotations

from decimal import Decimal

from django.db import models
from django.db.models import F, Q

from .base import Entity, Versioned, states

ORDER_STATUSES = (
    "DRAFT", "VERIFIED", "ACTIVE", "COMPLETED", "DISCONTINUED", "CANCELLED",
)
PLAN_STATUSES = (
    "PLANNED", "READY", "RUNNING", "EXECUTED", "PAUSED", "FAILED", "CANCELLED",
)
FREQ_CODES = (
    "QD", "BID", "TID", "QID", "Q8H", "Q6H", "Q12H", "Q4H", "Q1H", "Q2H",
    "PRN", "LONG_PRN", "TEMP", "LONG", "FIXED_TIMES", "STAT",
)
REVIEW_STATUSES = ("PENDING", "APPROVED", "REJECTED")


class DrugCatalog(Versioned):
    drug_code = models.CharField(max_length=64, unique=True)
    drug_name = models.CharField(max_length=128, default="")
    allergy_group = models.CharField(max_length=64, blank=True, default="")
    cross_reaction_groups = models.JSONField(default=list)
    interaction_drug_codes = models.JSONField(default=list)
    dose_min = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    dose_max = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    daily_max_dose = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    unit = models.CharField(max_length=16, blank=True, default="")
    pack_dose = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("1.0000"))
    route = models.CharField(max_length=16, blank=True, default="")
    requires_skin_test = models.BooleanField(default=False)
    min_interval_minutes = models.PositiveIntegerField(default=0)
    prn_max_per_day = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=16, default="ACTIVE")

    class Meta:
        db_table = "orders_med_drugcatalog"
        constraints = [
            states("status", ("ACTIVE", "INACTIVE"), "om_catalog_status"),
            models.CheckConstraint(condition=Q(dose_max__gte=0), name="om_catalog_dose_max_gte0"),
            models.CheckConstraint(condition=Q(min_interval_minutes__gte=0), name="om_catalog_interval_gte0"),
        ]


class PatientAllergy(Versioned):
    patient_id = models.UUIDField(db_index=True)
    allergen_code = models.CharField(max_length=64)
    allergen_name = models.CharField(max_length=128, blank=True, default="")
    reaction = models.CharField(max_length=128, blank=True, default="")
    severity = models.CharField(max_length=16, default="HIGH")
    status = models.CharField(max_length=16, default="ACTIVE")

    class Meta:
        db_table = "orders_med_patientallergy"
        constraints = [
            states("status", ("ACTIVE", "INACTIVE"), "om_allergy_status"),
        ]
        indexes = [models.Index(fields=["patient_id", "allergen_code"])]


class ClinicalOrder(Versioned):
    encounter_id = models.UUIDField(db_index=True)
    patient_id = models.UUIDField(db_index=True)
    order_no = models.CharField(max_length=64)
    order_type = models.CharField(max_length=32, default="DRUG")
    drug_code = models.CharField(max_length=64)
    dose = models.DecimalField(max_digits=18, decimal_places=4)
    dose_unit = models.CharField(max_length=16, default="mg")
    route = models.CharField(max_length=16, default="PO")
    freq_code = models.CharField(max_length=24, default="QD")
    start_at = models.DateTimeField(null=True, blank=True)
    end_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=16, default="DRAFT")
    safety_snapshot = models.JSONField(default=dict)
    min_interval_minutes = models.PositiveIntegerField(default=0)
    window_seconds = models.PositiveIntegerField(default=0)
    max_doses = models.PositiveIntegerField(null=True, blank=True)
    total_doses = models.PositiveIntegerField(null=True, blank=True)
    max_daily_dose = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    prn_max_per_day = models.PositiveIntegerField(default=0)
    indication_codes = models.JSONField(default=list)
    authorized_qty = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    review_status = models.CharField(max_length=16, default="PENDING")
    reviewed_by = models.UUIDField(null=True, blank=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_opinion = models.TextField(blank=True, default="")
    created_by = models.UUIDField()
    verified_by = models.UUIDField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    discontinued_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "orders_med_clinicalorder"
        constraints = [
            models.UniqueConstraint(fields=["encounter_id", "order_no"], name="om_order_enc_no_uniq"),
            models.CheckConstraint(condition=Q(dose__gt=0), name="om_order_dose_gt0"),
            models.CheckConstraint(condition=Q(authorized_qty__gte=0), name="om_order_auth_qty_gte0"),
            models.CheckConstraint(
                condition=Q(end_at__isnull=True) | Q(start_at__isnull=True) | Q(end_at__gt=F("start_at")),
                name="om_order_time_range",
            ),
            states("status", ORDER_STATUSES, "om_order_status"),
            states("review_status", REVIEW_STATUSES, "om_order_review_status"),
        ]


class OrderSafetySnapshot(Entity):
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="safety_snapshots")
    order_version = models.PositiveBigIntegerField(default=0)
    rule_package_version = models.CharField(max_length=64, default="CPOE_RULES:v1")
    input_hash = models.CharField(max_length=64)
    result_level = models.CharField(max_length=16)
    findings_json = models.JSONField(default=list)
    evaluated_at = models.DateTimeField()

    class Meta:
        db_table = "orders_med_ordersafetysnapshot"
        constraints = [
            models.UniqueConstraint(fields=["order", "order_version"], name="om_safety_order_ver_uniq"),
            states("result_level", ("PASS", "WARN", "HARD_STOP"), "om_safety_level"),
        ]


class SafetyRulePackage(Entity):
    code = models.CharField(max_length=64)
    version = models.PositiveIntegerField(default=1)
    rules_jsonb = models.JSONField(default=dict)
    effective_from = models.DateTimeField()
    status = models.CharField(max_length=16, default="PUBLISHED")
    checksum = models.CharField(max_length=64, default="")

    class Meta:
        db_table = "orders_med_safetyrulepackage"
        constraints = [
            models.UniqueConstraint(fields=["code", "version"], name="om_rule_pkg_code_ver_uniq"),
            states("status", ("DRAFT", "PUBLISHED", "RETIRED"), "om_rule_pkg_status"),
        ]


class OrderDiscontinue(Entity):
    order = models.OneToOneField(ClinicalOrder, on_delete=models.PROTECT, related_name="discontinue_record")
    reason_code = models.CharField(max_length=64, default="")
    reason_text = models.TextField(default="")
    operator_id = models.UUIDField()
    discontinued_at = models.DateTimeField()
    version = models.PositiveBigIntegerField(default=1)

    class Meta:
        db_table = "orders_med_orderdiscontinue"


class OrderExecutionPlan(Versioned):
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="plans")
    seq = models.PositiveIntegerField()
    planned_at = models.DateTimeField()
    local_date = models.DateField(null=True, blank=True)
    local_time = models.TimeField(null=True, blank=True)
    rule_type = models.CharField(max_length=24, default="QD")
    status = models.CharField(max_length=16, default="PLANNED")
    prn_flags = models.JSONField(default=dict)
    max_doses = models.PositiveIntegerField(null=True, blank=True)
    max_daily_dose = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    min_interval_minutes = models.PositiveIntegerField(default=0)
    window_seconds = models.PositiveIntegerField(default=0)
    executed_count = models.PositiveIntegerField(default=0)
    executed_at = models.DateTimeField(null=True, blank=True)
    paused_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "orders_med_orderexecutionplan"
        constraints = [
            models.UniqueConstraint(fields=["order", "seq"], name="om_plan_order_seq_uniq"),
            models.CheckConstraint(condition=Q(seq__gte=1), name="om_plan_seq_gte1"),
            models.CheckConstraint(condition=Q(executed_count__gte=0), name="om_plan_executed_gte0"),
            states("status", PLAN_STATUSES, "om_plan_status"),
        ]


class OrderSchedulePolicy(Versioned):
    policy_code = models.CharField(max_length=64)
    version = models.PositiveIntegerField(default=1)
    timezone = models.CharField(max_length=32, default="Asia/Shanghai")
    fixed_times = models.JSONField(default=list)
    prn_rules_jsonb = models.JSONField(default=dict)
    status = models.CharField(max_length=16, default="PUBLISHED")
    checksum = models.CharField(max_length=64, default="")

    class Meta:
        db_table = "orders_med_orderschedulepolicy"
        constraints = [
            models.UniqueConstraint(fields=["policy_code", "version"], name="om_sched_policy_code_ver_uniq"),
            models.CheckConstraint(condition=Q(timezone="Asia/Shanghai"), name="om_sched_policy_tz"),
            states("status", ("DRAFT", "PUBLISHED", "RETIRED"), "om_sched_policy_status"),
        ]


class PrnAdministrationGuard(Versioned):
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="prn_guards")
    patient_id = models.UUIDField()
    local_date = models.DateField()
    given_count = models.PositiveIntegerField(default=0)
    given_dose = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    last_admin_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "orders_med_prnadministrationguard"
        constraints = [
            models.UniqueConstraint(fields=["order", "local_date"], name="om_prn_guard_order_date_uniq"),
            models.CheckConstraint(condition=Q(given_count__gte=0), name="om_prn_guard_count_gte0"),
            models.CheckConstraint(condition=Q(given_dose__gte=0), name="om_prn_guard_dose_gte0"),
        ]


class TempOrderQuota(Versioned):
    order = models.OneToOneField(ClinicalOrder, on_delete=models.PROTECT, related_name="temp_quota")
    total_doses = models.PositiveIntegerField()
    used_doses = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "orders_med_temporderquota"
        constraints = [
            models.CheckConstraint(condition=Q(total_doses__gt=0), name="om_temp_total_gt0"),
            models.CheckConstraint(
                condition=Q(used_doses__gte=0) & Q(used_doses__lte=F("total_doses")),
                name="om_temp_used_range",
            ),
        ]


class PlanPauseHistory(Entity):
    plan = models.ForeignKey(OrderExecutionPlan, on_delete=models.PROTECT, related_name="pause_history")
    action = models.CharField(max_length=16)
    reason = models.TextField(default="")
    actor_id = models.UUIDField()
    occurred_at = models.DateTimeField()

    class Meta:
        db_table = "orders_med_planpausehistory"
        constraints = [
            states("action", ("PAUSE", "RESUME", "CANCEL"), "om_plan_history_action"),
        ]


class LongOrderPlanBinding(Versioned):
    order = models.OneToOneField(ClinicalOrder, on_delete=models.PROTECT, related_name="long_binding")
    plan = models.OneToOneField(OrderExecutionPlan, on_delete=models.PROTECT, related_name="long_binding")
    verified_by = models.UUIDField()
    verified_at = models.DateTimeField()

    class Meta:
        db_table = "orders_med_longorderplanbinding"
