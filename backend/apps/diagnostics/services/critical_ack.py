"""危急值执业医师独立重认证确认、超时升级与闭环服务。"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models.functions import Coalesce

from apps.kernel import facade as kernel
from apps.patient_resource import facade as pr

from ..models import CREDENTIAL_METHODS, CriticalValueAck, CriticalValueAttempt, CriticalValueDelivery
from .common import (
    ADMIN_ROLES, DIAG_WRITERS, PHYSICIANS, db_now, digest, emit_domain, error,
    jsonable, parse_time, run_idempotent, staff_snapshot, utc_iso, uuid_value,
)
from .critical_common import SYSTEM_STAFF, ack_dto, actor_staff, delivery_dto, get_delivery


def _check_physician_relation(staff: dict, delivery: CriticalValueDelivery) -> None:
    try:
        encounter = pr.get_encounter(str(delivery.encounter_id))
    except Exception:
        encounter = {}
    if encounter and str(encounter.get("patient_id")) not in ("", str(delivery.patient_id)):
        error("CRIT_ACK_NOT_TARGET", "确认医师与患者就诊归属不一致", 403)
    target = delivery.target_doctor_id
    actor_id = str(staff["id"])
    allowed = bool(target and str(target) == actor_id)
    attending = encounter.get("attending_id")
    if not allowed and attending and str(attending) == actor_id:
        allowed = True
    if (
        not allowed
        and not attending
        and encounter.get("department_code")
        and staff.get("department_code") == encounter.get("department_code")
    ):
        allowed = True
    if not allowed:
        error("CRIT_ACK_NOT_TARGET", "非目标医师或缺少诊疗关系", 403)


def acknowledge_critical_value(
    delivery_id,
    doctor=None,
    actor=None,
    password=None,
    reauth_password=None,
    credential_method="PASSWORD_REAUTH",
    opinion="",
    expected_version=None,
    evidence=None,
    session_id="",
    device_id="",
    ip_address=None,
    idempotency_key="",
    doctor_id=None,
):
    staff = staff_snapshot(actor if actor is not None else (doctor if doctor is not None else doctor_id))
    if staff.get("role") not in PHYSICIANS:
        error("CRIT_DOCTOR_UNAUTHORIZED", "仅执业医师可确认危急值", 403)
    method = str(credential_method or "PASSWORD_REAUTH").strip().upper()
    if method not in CREDENTIAL_METHODS:
        error("INVALID_REQUEST_422", "认证方式非法", 422)
    opinion_text = str(opinion or "").strip()
    if not opinion_text:
        error("INVALID_REQUEST_422", "确认意见不能为空", 422)
    password_text = password if password is not None else reauth_password
    if password_text is None or str(password_text) == "":
        error("CRIT_REAUTH_REQUIRED", "确认前必须完成独立重认证", 401)
    params = {"delivery_id": str(delivery_id), "opinion": opinion_text,
              "method": method, "expected_version": expected_version}

    def run():
        delivery_pre = get_delivery(delivery_id)
        if delivery_pre.status in ("ACKED", "CLOSED"):
            error("CRIT_ALREADY_ACKED", "危急值已确认，禁止重复确认或改签", 409)
        if delivery_pre.status not in ("DELIVERED", "ESCALATED", "PENDING"):
            error("CRIT_ILLEGAL_TRANSITION", "危急值状态不允许确认", 409,
                  {"status": delivery_pre.status})
        _check_physician_relation(staff, delivery_pre)
        if not kernel.verify_staff_password(staff["id"], str(password_text)):
            error("CRIT_REAUTH_REQUIRED", "独立重认证失败", 401)
        with transaction.atomic():
            kernel.lock_staff_identity(staff["id"])
            current_staff = staff_snapshot(staff["id"])
            if current_staff.get("role") not in PHYSICIANS or not current_staff.get("is_active"):
                error("CRIT_DOCTOR_UNAUTHORIZED", "执业医师身份已失效", 403)
            delivery = get_delivery(delivery_id)
            if delivery.status in ("ACKED", "CLOSED"):
                error("CRIT_ALREADY_ACKED", "危急值已确认，禁止重复确认或改签", 409)
            if delivery.status not in ("DELIVERED", "ESCALATED"):
                error("CRIT_ILLEGAL_TRANSITION", "危急值必须已送达或升级后可确认", 409,
                      {"status": delivery.status})
            if expected_version is not None:
                if type(expected_version) is not int or int(expected_version) != int(delivery.version):
                    error("VERSION_STALE_409", "危急值递送版本已变化", 409)
            now = db_now()
            updated = CriticalValueDelivery.objects.filter(
                pk=delivery.pk, version=delivery.version,
                status__in=("DELIVERED", "ESCALATED"),
            ).update(status="ACKED", acked_by=uuid_value(staff["id"]),
                     acked_at=now, version=int(delivery.version) + 1, updated_at=now)
            if updated != 1:
                error("CRIT_ALREADY_ACKED", "并发确认冲突，危急值已确认", 409)
            delivery.status, delivery.acked_by, delivery.acked_at = "ACKED", uuid_value(staff["id"]), now
            delivery.version = int(delivery.version) + 1
            evidence_data = jsonable({
                "credential_method": method, "password_verified": True,
                "verified_at": utc_iso(now), "session_id": str(session_id or ""),
                "device_id": str(device_id or ""), "ip_address": str(ip_address or ""),
                **(evidence if isinstance(evidence, dict) else {}),
            })
            try:
                with transaction.atomic():
                    ack = CriticalValueAck.objects.create(
                        delivery=delivery, acked_by=uuid_value(staff["id"]),
                        credential_method=method, opinion=opinion_text,
                        acked_at=now, evidence=evidence_data,
                    )
            except IntegrityError:
                error("CRIT_ALREADY_ACKED", "危急值已存在确认记录", 409)
            emit_domain(
                staff=current_staff, stream_type="critical_delivery", stream_id=delivery.pk,
                action="CRITICAL_ACK", resource_type="critical_value_delivery",
                resource_id=delivery.pk,
                events=[("CriticalValueAcknowledged", {
                    "delivery_id": str(delivery.pk), "ack_id": str(ack.pk),
                    "acked_by": str(staff["id"]), "credential_method": method,
                    "report_id": str(delivery.report_id),
                    "report_version": int(delivery.report_version),
                })],
                outbox=[("diagnostics.critical.acked", {
                    "delivery_id": str(delivery.pk), "ack_id": str(ack.pk),
                    "report_id": str(delivery.report_id),
                    "report_version": int(delivery.report_version),
                })],
                detail={"delivery_id": str(delivery.pk), "ack_id": str(ack.pk),
                        "credential_method": method},
            )
            return ack_dto(ack, delivery)

    action = "acknowledge_critical_value"
    if idempotency_key:
        return run_idempotent(
            "diag:" + digest([action, staff["id"], str(idempotency_key)], purpose="diag-receipt")[:56],
            digest([action, params], purpose="diag-request"), run,
        )
    return run()


def escalate_critical_value(
    delivery_id, level=None, reason="", actor=None, idempotency_key=""
):
    staff = actor_staff(actor, DIAG_WRITERS | ADMIN_ROLES) if actor is not None else dict(SYSTEM_STAFF)
    with transaction.atomic():
        row = get_delivery(delivery_id)
        if row.status in ("ACKED", "CLOSED"):
            error("CRIT_ALREADY_ACKED", "已确认危急值无需升级", 409)
        current_level = int(row.escalation_level or 0)
        max_level = int(getattr(settings, "CRITICAL_MAX_ESCALATION_LEVEL", 3) or 3)
        new_level = int(level) if level is not None else current_level + 1
        if new_level < 1:
            error("INVALID_REQUEST_422", "升级级别无效", 422)
        if new_level <= current_level or new_level > max_level:
            error("CRIT_ESCALATION_DUPLICATE", "同一危急值该升级级别已推进或超过上限", 409,
                  {"current_level": current_level, "requested_level": new_level})
        now = db_now()
        updated = CriticalValueDelivery.objects.filter(
            pk=row.pk, version=row.version, escalation_level=current_level,
            status__in=("PENDING", "DELIVERED", "ESCALATED"),
        ).update(status="ESCALATED", escalation_level=new_level, escalated_at=now,
                 version=int(row.version) + 1, updated_at=now)
        if updated != 1:
            error("CRIT_ILLEGAL_TRANSITION", "危急值递送状态已变化", 409)
        row.status, row.escalation_level, row.escalated_at = "ESCALATED", new_level, now
        row.version = int(row.version) + 1
        attempt = CriticalValueAttempt.objects.create(
            delivery=row, channel="ESCALATION", target=str(row.target_doctor_id or ""),
            sent_at=now, ack_ref=f"ESC-{uuid4().hex[:12].upper()}", result="ESCALATED",
            detail=jsonable({"level": new_level, "reason": str(reason or "")[:120]}),
        )
        emit_domain(
            staff=staff, stream_type="critical_delivery", stream_id=row.pk,
            action="CRITICAL_ESCALATE", resource_type="critical_value_delivery",
            resource_id=row.pk,
            events=[("CriticalValueEscalated", {
                "delivery_id": str(row.pk), "level": new_level,
                "attempt_id": str(attempt.pk), "status": row.status,
            })],
            outbox=[("diagnostics.critical.escalate", {
                "delivery_id": str(row.pk), "level": new_level,
                "target_doctor_id": str(row.target_doctor_id or ""),
            })],
            detail={"delivery_id": str(row.pk), "level": new_level, "status": row.status},
        )
        can = staff.get("role") in PHYSICIANS and row.status in ("DELIVERED", "ESCALATED")
        return {**delivery_dto(row, can_ack=can), "attempt_id": str(attempt.pk), "escalated": True}


def _locked_still_overdue(locked, *, cutoff, max_level) -> bool:
    """拿锁后基于最新行状态与时效二次复核，防止并发巡检连升两级。"""
    if (
        locked is None
        or locked.status not in ("PENDING", "DELIVERED", "ESCALATED")
        or int(locked.escalation_level or 0) >= max_level
    ):
        return False
    due_at = locked.escalated_at or locked.created_at
    return due_at is not None and due_at <= cutoff


def escalate_overdue_criticals(deadline_minutes=30, now=None, actor=None) -> dict:
    staff = actor_staff(actor, ADMIN_ROLES | DIAG_WRITERS) if actor is not None else dict(SYSTEM_STAFF)
    current = parse_time(now) if now is not None else db_now()
    deadline = max(1, int(deadline_minutes))
    cutoff = current - timedelta(minutes=deadline)
    max_level = int(getattr(settings, "CRITICAL_MAX_ESCALATION_LEVEL", 3) or 3)
    escalated = []
    candidate_ids = list(
        CriticalValueDelivery.objects.filter(
            status__in=("PENDING", "DELIVERED", "ESCALATED"),
            escalation_level__lt=max_level,
        )
        .annotate(due_at=Coalesce("escalated_at", "created_at"))
        .filter(due_at__lte=cutoff)
        .order_by("due_at", "pk")
        .values_list("pk", flat=True)[:200]
    )
    for delivery_id in candidate_ids:
        try:
            # 每条记录独立事务 + 单行锁，避免同批锁序水位污染后续记录。
            with transaction.atomic():
                locked = (
                    CriticalValueDelivery.objects.select_for_update(skip_locked=True)
                    .filter(
                        pk=delivery_id,
                        status__in=("PENDING", "DELIVERED", "ESCALATED"),
                        escalation_level__lt=max_level,
                    )
                    .first()
                )
                if not _locked_still_overdue(locked, cutoff=cutoff, max_level=max_level):
                    continue
                escalated.append(escalate_critical_value(
                    locked.pk, level=int(locked.escalation_level or 0) + 1,
                    reason="SLA_TIMEOUT", actor=actor,
                ))
        except Exception:
            continue
    if escalated:
        emit_domain(
            staff=staff, stream_type="critical_delivery", stream_id="SLA_SCAN",
            action="CRITICAL_SLA_SCAN", resource_type="critical_value_delivery",
            resource_id="SLA_SCAN",
            detail={"escalated_count": len(escalated), "deadline_minutes": deadline},
        )
    return {"scanned": len(candidate_ids), "escalated_count": len(escalated), "escalated": escalated}

def close_critical_value(delivery_id, actor=None, idempotency_key="") -> dict:
    staff = actor_staff(actor, ADMIN_ROLES | DIAG_WRITERS) if actor is not None else dict(SYSTEM_STAFF)
    with transaction.atomic():
        row = get_delivery(delivery_id)
        if row.status == "CLOSED":
            can = staff.get("role") in PHYSICIANS and row.status in ("DELIVERED", "ESCALATED")
            return delivery_dto(row, can_ack=can)
        if row.status != "ACKED":
            error("CRIT_ILLEGAL_TRANSITION", "仅已确认危急值可闭环", 409, {"status": row.status})
        now = db_now()
        updated = CriticalValueDelivery.objects.filter(
            pk=row.pk, version=row.version, status="ACKED",
        ).update(status="CLOSED", closed_at=now, version=int(row.version) + 1, updated_at=now)
        if updated != 1:
            error("CRIT_ILLEGAL_TRANSITION", "危急值状态已变化", 409)
        row.status, row.closed_at = "CLOSED", now
        row.version = int(row.version) + 1
        emit_domain(
            staff=staff, stream_type="critical_delivery", stream_id=row.pk,
            action="CRITICAL_CLOSE", resource_type="critical_value_delivery",
            resource_id=row.pk,
            events=[("CriticalValueClosed", {"delivery_id": str(row.pk), "status": "CLOSED"})],
            detail={"delivery_id": str(row.pk), "status": "CLOSED"},
        )
        return delivery_dto(row)
