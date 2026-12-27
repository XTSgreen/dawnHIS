"""工作站实时概览聚合：按角色与科室范围输出隔离视图（只读统计，无 PII）。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.db.models import Sum
from django.utils import timezone

from apps.ai_twin.models import AIPluginSlot, SimulationRun
from apps.billing.models import CashierShift, ChargeItem, RefundTransaction
from apps.diagnostics.models import (
    CriticalValueDelivery, ImagingReport, LabReport, Specimen,
)
from apps.emr.models import ClinicalNote
from apps.interop_research.models import ExportRequest, ResearchCohort
from apps.kernel import facade as kernel
from apps.kernel.models import (
    AuditLog, BreakGlassGrant, Department, OutboxEvent, StaffUser,
)
from apps.orders_med.models import (
    ClinicalOrder, DrugInventoryBatch, PharmacyDispense,
)
from apps.patient_resource.models import (
    Bed, DoctorSchedule, Encounter, QueueTicket, ScheduleSlot,
)
from apps.realtime.models import WorkstationTerminal
from dawn_his.exceptions import DomainError

GLOBAL_ROLES = {"sys_admin", "ops_director", "sec_auditor"}
ACTIVE_ENCOUNTER_STATUSES = (
    "PLANNED", "ARRIVED", "IN_PROGRESS", "ACTIVE", "REGISTERED", "IN_CONSULTATION",
)
FROZEN_REFUND_STATUSES = ("REQUESTED", "SUBMITTED", "UNKNOWN", "RECONCILING")


def _actor_identity(actor: Any) -> dict[str, Any]:
    if actor is None:
        raise DomainError("AUTH_REQUIRED", "未认证", 401)
    if isinstance(actor, dict):
        raw_id = actor.get("id") or actor.get("pk")
    else:
        raw_id = getattr(actor, "pk", None) or getattr(actor, "id", None)
    if raw_id is None:
        raise DomainError("AUTH_REQUIRED", "未认证", 401)
    snap = kernel.get_staff_identity_snapshot(raw_id, include_department_code=True)
    if snap is None:
        raise DomainError("AUTH_REQUIRED", "账号不存在或令牌无效", 401)
    if not snap.get("is_active"):
        raise DomainError("AUTH_ACCOUNT_DISABLED", "账号已停用", 401)
    return {
        "id": str(snap["id"]),
        "role": str(snap.get("role") or ""),
        "department_id": str(snap.get("department_id")) if snap.get("department_id") else None,
        "department_code": str(snap.get("department_code") or ""),
    }


def _queue_summary(dept: str | None) -> dict[str, Any]:
    qs = QueueTicket.objects.all()
    if dept is not None:
        qs = qs.filter(department_code=dept)
    waiting = qs.filter(status="WAITING")
    oldest = waiting.order_by("enqueued_at").values_list("enqueued_at", flat=True).first()
    wait_minutes = 0
    if oldest is not None:
        delta = (timezone.now() - oldest).total_seconds() / 60.0
        wait_minutes = max(0, int(delta))
    return {
        "waiting": waiting.count(),
        "called": qs.filter(status="CALLED").count(),
        "in_consultation": qs.filter(status="IN_CONSULTATION").count(),
        "completed": qs.filter(status="COMPLETED").count(),
        "oldest_wait_minutes": wait_minutes,
    }


def _encounter_summary(dept: str | None) -> dict[str, Any]:
    qs = Encounter.objects.all()
    if dept is not None:
        qs = qs.filter(department_code=dept)
    active = qs.filter(status__in=ACTIVE_ENCOUNTER_STATUSES)
    return {
        "total": qs.count(),
        "active": active.count(),
        "inpatient": active.filter(mode="INPATIENT").count(),
        "emergency": active.filter(mode="EMERGENCY").count(),
    }


def _order_summary(enc_ids: list[Any] | None) -> dict[str, Any]:
    qs = ClinicalOrder.objects.all()
    if enc_ids is not None:
        qs = qs.filter(encounter_id__in=enc_ids)
    return {
        "active": qs.filter(status="ACTIVE").count(),
        "draft": qs.filter(status="DRAFT").count(),
        "pending_review": qs.filter(
            status__in=("VERIFIED", "ACTIVE"), review_status="PENDING",
        ).count(),
        "total": qs.count(),
    }


def _note_summary(enc_ids: list[Any] | None) -> dict[str, Any]:
    qs = ClinicalNote.objects.all()
    if enc_ids is not None:
        qs = qs.filter(encounter_id__in=enc_ids)
    return {
        "signed": qs.filter(status__in=("SIGNED", "AMENDED", "ARCHIVED")).count(),
        "draft": qs.filter(status="DRAFT").count(),
        "total": qs.count(),
    }


def _critical_summary(enc_ids: list[Any] | None) -> dict[str, Any]:
    qs = CriticalValueDelivery.objects.all()
    if enc_ids is not None:
        qs = qs.filter(encounter_id__in=enc_ids)
    return {
        "pending": qs.filter(status="PENDING").count(),
        "delivered": qs.filter(status="DELIVERED").count(),
        "escalated": qs.filter(status="ESCALATED").count(),
        "unacked": qs.filter(status__in=("PENDING", "DELIVERED", "ESCALATED")).count(),
        "acked": qs.filter(status__in=("ACKED", "CLOSED")).count(),
    }


def _bed_summary(dept: str | None) -> dict[str, Any]:
    qs = Bed.objects.all()
    if dept is not None:
        qs = qs.filter(department_code=dept)
    return {
        "total": qs.count(),
        "available": qs.filter(status="AVAILABLE").count(),
        "occupied": qs.filter(status="OCCUPIED").count(),
        "reserved": qs.filter(status="RESERVED").count(),
    }


def _schedule_summary(dept: str | None) -> dict[str, Any]:
    qs = DoctorSchedule.objects.all()
    if dept is not None:
        qs = qs.filter(department_code=dept)
    published = qs.filter(status="PUBLISHED")
    slots = ScheduleSlot.objects.filter(
        schedule__in=published, status="OPEN",
    )
    return {
        "published": published.count(),
        "open_slots": slots.count(),
        "capacity": int(slots.aggregate(v=Sum("capacity"))["v"] or 0),
        "used": int(slots.aggregate(v=Sum("used"))["v"] or 0),
    }


def _diagnostics_summary(enc_ids: list[Any] | None) -> dict[str, Any]:
    spec_qs = Specimen.objects.all()
    lab_qs = LabReport.objects.all()
    img_qs = ImagingReport.objects.all()
    if enc_ids is not None:
        spec_qs = spec_qs.filter(encounter_id__in=enc_ids)
        lab_qs = lab_qs.filter(encounter_id__in=enc_ids)
        img_qs = img_qs.filter(encounter_id__in=enc_ids)
    return {
        "specimens": {
            "total": spec_qs.count(),
            "applied": spec_qs.filter(status="APPLIED").count(),
            "collected": spec_qs.filter(status="COLLECTED").count(),
            "in_transit": spec_qs.filter(status="IN_TRANSIT").count(),
            "received": spec_qs.filter(status="RECEIVED").count(),
        },
        "lab_reports": {
            "total": lab_qs.count(),
            "draft": lab_qs.filter(status="DRAFT").count(),
            "released": lab_qs.filter(status="RELEASED", current=True).count(),
        },
        "imaging_reports": {
            "total": img_qs.count(),
            "draft": img_qs.filter(status="DRAFT").count(),
            "released": img_qs.filter(status="RELEASED", current=True).count(),
        },
    }


def _billing_summary(enc_ids: list[Any] | None, actor_id: str, role: str) -> dict[str, Any]:
    charges = ChargeItem.objects.all()
    refunds = RefundTransaction.objects.all()
    if enc_ids is not None:
        charges = charges.filter(encounter_id__in=enc_ids)
        refunds = refunds.filter(encounter_id__in=enc_ids)
    valid_charges = charges.filter(status__in=("POSTED", "INVOICED", "SETTLED"))
    charge_total = valid_charges.aggregate(v=Sum("amount"))["v"] or Decimal("0.00")
    success_refunds = refunds.filter(status="SUCCESS")
    refund_total = success_refunds.aggregate(v=Sum("amount"))["v"] or Decimal("0.00")
    result: dict[str, Any] = {
        "charges": {
            "total": charges.count(),
            "valid": valid_charges.count(),
            "amount": str(Decimal(str(charge_total)).quantize(Decimal("0.01"))),
        },
        "refunds": {
            "total": refunds.count(),
            "success": success_refunds.count(),
            "frozen": refunds.filter(status__in=FROZEN_REFUND_STATUSES).count(),
            "amount": str(Decimal(str(refund_total)).quantize(Decimal("0.01"))),
        },
    }
    if role == "front_desk":
        shift = CashierShift.objects.filter(cashier_id=actor_id).order_by("-opened_at").first()
        result["shift"] = {
            "shift_id": str(shift.pk) if shift else None,
            "status": shift.status if shift else "NONE",
            "opening_float": str(shift.opening_float) if shift else "0.00",
            "opened_at": shift.opened_at.isoformat() if shift and shift.opened_at else None,
        }
    else:
        result["open_shifts"] = CashierShift.objects.filter(
            status__in=("OPEN", "CLOSING")
        ).count()
    return result


def _pharmacy_summary(actor_id: str) -> dict[str, Any]:
    stores = StaffUser.objects.filter(pk=actor_id).values_list(
        "assigned_store_codes", flat=True,
    ).first() or []
    stores = [str(item) for item in stores if str(item).strip()]
    batches = DrugInventoryBatch.objects.filter(status="AVAILABLE")
    if stores:
        batches = batches.filter(warehouse_id__in=stores)
    today = timezone.localdate()
    expiring = batches.filter(expiry_date__lte=today + timedelta(days=30))
    dispenses = PharmacyDispense.objects.all()
    if stores:
        dispenses = dispenses.filter(warehouse_id__in=stores)
    return {
        "orders": _order_summary(None),
        "dispenses": {
            "total": dispenses.count(),
            "dispensed": dispenses.filter(status="DISPENSED").count(),
            "returned": dispenses.filter(status__in=("PARTIALLY_RETURNED", "RETURNED")).count(),
        },
        "inventory": {
            "warehouses": stores,
            "batch_count": batches.count(),
            "total_on_hand": str(batches.aggregate(v=Sum("on_hand"))["v"] or Decimal("0")),
            "expiring_30d": expiring.count(),
        },
    }


def _research_summary(actor_id: str, *, global_scope: bool) -> dict[str, Any]:
    cohorts = ResearchCohort.objects.all()
    exports = ExportRequest.objects.all()
    if not global_scope:
        cohorts = cohorts.filter(owner_id=actor_id)
        exports = exports.filter(applicant_id=actor_id)
    return {
        "cohorts": {
            "total": cohorts.count(),
            "draft": cohorts.filter(status="DRAFT").count(),
            "active": cohorts.filter(status="ACTIVE").count(),
            "archived": cohorts.filter(status="ARCHIVED").count(),
        },
        "exports": {
            "total": exports.count(),
            "requested": exports.filter(status__in=("REQUESTED", "FIRST_APPROVED")).count(),
            "approved": exports.filter(status="APPROVED").count(),
            "ready": exports.filter(status="READY").count(),
        },
    }


def _system_summary() -> dict[str, Any]:
    head: dict[str, Any] = {}
    try:
        head = kernel.audit_chain_head("DEFAULT") or {}
    except Exception:
        head = {}
    return {
        "active_staff": StaffUser.objects.filter(is_active=True).count(),
        "active_terminals": WorkstationTerminal.objects.filter(is_active=True).count(),
        "pending_outbox": OutboxEvent.objects.filter(status="PENDING").count(),
        "ai_slots_enabled": AIPluginSlot.objects.filter(enabled=True).count(),
        "queued_simulations": SimulationRun.objects.filter(status="QUEUED").count(),
        "audit_entries": AuditLog.objects.count(),
        "audit_head": head,
        "active_break_glass": BreakGlassGrant.objects.filter(status="ACTIVE").count(),
    }


def workstation_summary(actor: Any) -> dict[str, Any]:
    """按登录员工角色与科室范围聚合实时概览（不返回任何患者 PII）。"""
    identity = _actor_identity(actor)
    role = identity["role"]
    actor_id = identity["id"]
    dept = identity["department_code"]
    try:
        config = kernel.get_workstation_config(role).to_dict()
    except DomainError:
        raise
    is_global = role in GLOBAL_ROLES
    scope_dept = None if is_global else dept
    if is_global:
        enc_ids = None
    elif dept:
        enc_ids = list(
            Encounter.objects.filter(department_code=dept).values_list("pk", flat=True)
        )
    else:
        enc_ids = []
    dept_name = ""
    if dept:
        dept_name = Department.objects.filter(code=dept).values_list("name", flat=True).first() or ""
    base: dict[str, Any] = {
        "role": role,
        "role_display": config.get("display_name", role),
        "department_code": dept,
        "department_id": identity["department_id"],
        "department_name": dept_name,
        "scope": {
            "global": is_global,
            "department_code": scope_dept,
        },
        "workstation": {
            "home_route": config.get("home_route"),
            "workstation_type": config.get("workstation_type"),
            "dashboard": config.get("dashboard"),
            "menus": list(config.get("menus") or []),
            "allowed_terminal_types": list(config.get("allowed_terminal_types") or []),
        },
        "generated_at": timezone.now().isoformat(),
    }
    sections: dict[str, Any] = {}
    if role in ("outpatient_doc", "inpatient_doc"):
        sections["queue"] = _queue_summary(scope_dept)
        sections["encounters"] = _encounter_summary(scope_dept)
        sections["orders"] = _order_summary(enc_ids)
        sections["notes"] = _note_summary(enc_ids)
        sections["critical_values"] = _critical_summary(enc_ids)
        if role == "inpatient_doc":
            sections["beds"] = _bed_summary(scope_dept)
    elif role == "nurse":
        sections["queue"] = _queue_summary(scope_dept)
        sections["encounters"] = _encounter_summary(scope_dept)
        sections["orders"] = _order_summary(enc_ids)
        sections["critical_values"] = _critical_summary(enc_ids)
        sections["diagnostics"] = _diagnostics_summary(enc_ids)
        sections["beds"] = _bed_summary(scope_dept)
    elif role == "pharmacist":
        sections.update(_pharmacy_summary(actor_id))
    elif role == "front_desk":
        sections["queue"] = _queue_summary(scope_dept)
        sections["encounters"] = _encounter_summary(scope_dept)
        sections["billing"] = _billing_summary(enc_ids, actor_id, role)
    elif role == "technician":
        sections["diagnostics"] = _diagnostics_summary(enc_ids)
        sections["critical_values"] = _critical_summary(enc_ids)
    elif role == "researcher":
        sections["research"] = _research_summary(actor_id, global_scope=False)
    elif role == "ops_director":
        sections["operations"] = {
            "queue": _queue_summary(None),
            "encounters": _encounter_summary(None),
            "beds": _bed_summary(None),
            "schedules": _schedule_summary(None),
        }
        sections["orders"] = _order_summary(None)
        sections["critical_values"] = _critical_summary(None)
        sections["diagnostics"] = _diagnostics_summary(None)
        sections["billing"] = _billing_summary(None, actor_id, role)
        sections["research"] = _research_summary(actor_id, global_scope=True)
        sections["system"] = _system_summary()
    elif role == "sys_admin":
        sections["system"] = _system_summary()
        sections["security"] = {
            "active_break_glass": BreakGlassGrant.objects.filter(status="ACTIVE").count(),
            "audit_entries": AuditLog.objects.count(),
        }
    elif role == "sec_auditor":
        sections["audit"] = {
            "audit_entries": AuditLog.objects.count(),
            "audit_head": _system_summary().get("audit_head", {}),
            "active_break_glass": BreakGlassGrant.objects.filter(status="ACTIVE").count(),
        }
        sections["security"] = {
            "active_terminals": WorkstationTerminal.objects.filter(is_active=True).count(),
            "pending_outbox": OutboxEvent.objects.filter(status="PENDING").count(),
        }
    base["sections"] = sections
    base["metrics"] = sections
    for key, value in sections.items():
        if key not in base:
            base[key] = value
    return base


__all__ = ["workstation_summary"]
