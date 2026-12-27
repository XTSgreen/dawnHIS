"""危急值识别与送达服务。"""

from __future__ import annotations

from uuid import uuid4

from django.db import transaction

from apps.kernel import facade as kernel

from ..models import CriticalValueAttempt, CriticalValueDelivery, LabReport
from .common import (
    ADMIN_ROLES, DIAG_WRITERS, PHYSICIANS, db_now, digest, emit_domain, error,
    jsonable, run_idempotent, staff_snapshot, utc_iso, uuid_value,
)
from .critical_common import (
    SYSTEM_STAFF, actor_staff, delivery_dto, extract_critical_items, get_delivery,
    target_from_encounter,
)


def identify_critical_values(
    report_id,
    version=None,
    items=None,
    trigger_items=None,
    rule_version="CRITICAL_RULES:v1",
    target_doctor_id=None,
    actor=None,
    idempotency_key="",
):
    staff = actor_staff(actor, DIAG_WRITERS | ADMIN_ROLES) if actor is not None else dict(SYSTEM_STAFF)
    explicit = trigger_items if trigger_items is not None else items
    params = {
        "report_id": str(report_id), "version": version,
        "items": explicit, "rule_version": rule_version,
        "target_doctor_id": str(target_doctor_id or ""),
    }

    def run():
        with transaction.atomic():
            key = uuid_value(report_id, code="REPORT_NOT_FOUND_404", status=404)
            if not LabReport.objects.filter(pk=key).exists():
                error("REPORT_NOT_FOUND_404", "检验报告不存在", 404)
            report = kernel.lock_one(LabReport, key)
            if version is not None and int(version) != int(report.version):
                error("CRIT_REPORT_NOT_RELEASED", "报告版本不一致", 409)
            if report.status != "RELEASED" or not report.current or report.late_after_stop:
                error("CRIT_REPORT_NOT_RELEASED", "仅当前已发布且非迟到的报告可触发危急值", 409,
                      {"status": report.status, "current": bool(report.current),
                       "late_after_stop": bool(report.late_after_stop)})
            parsed = extract_critical_items(report.result_json or {}, explicit)
            if not parsed:
                return {"report_id": str(report.pk), "report_version": int(report.version),
                        "count": 0, "deliveries": []}
            codes = [item["item_code"] for item in parsed]
            if len(set(codes)) != len(codes):
                error("CRIT_DUPLICATE_DELIVERY", "同一报告项重复危急值项", 409)
            if CriticalValueDelivery.objects.filter(
                report_id=report.pk, report_version=report.version, item_code__in=codes,
            ).exists():
                error("CRIT_DUPLICATE_DELIVERY", "同报告版本项已生成危急值递送", 409)
            target = (
                uuid_value(target_doctor_id) if target_doctor_id
                else target_from_encounter(report.encounter_id)
            )
            now = db_now()
            deliveries = []
            for item in parsed:
                code = item["item_code"]
                snapshot = jsonable({
                    "item_code": code,
                    "value": str(item.get("value", item.get("result", ""))),
                    "unit": str(item.get("unit") or ""),
                    "flag": str(item.get("flag") or item.get("severity") or "CRITICAL"),
                    "reference_range": str(item.get("reference_range") or item.get("ref_range") or ""),
                    "report_id": str(report.pk),
                    "report_version": int(report.version),
                    "report_snapshot_hash": report.snapshot_hash,
                    "captured_at": utc_iso(now),
                })
                row = CriticalValueDelivery.objects.create(
                    report=report, report_version=int(report.version), item_code=code,
                    value_hash=digest(snapshot, purpose="diag-crit-value"),
                    value_snapshot=snapshot, rule_version=str(rule_version or ""),
                    target_doctor_id=target, patient_id=report.patient_id,
                    encounter_id=report.encounter_id, status="PENDING", version=0,
                )
                deliveries.append(row)
            emit_domain(
                staff=staff, stream_type="lab_report", stream_id=report.pk,
                action="CRITICAL_IDENTIFY", resource_type="lab_report", resource_id=report.pk,
                events=[("CriticalValueIdentified", {
                    "report_id": str(report.pk), "report_version": int(report.version),
                    "delivery_ids": [str(row.pk) for row in deliveries],
                    "item_codes": codes, "count": len(deliveries),
                })],
                outbox=[("diagnostics.critical.identified", {
                    "report_id": str(report.pk),
                    "delivery_ids": [str(row.pk) for row in deliveries],
                })],
                detail={"report_id": str(report.pk), "count": len(deliveries)},
            )
            result = {
                "report_id": str(report.pk), "report_version": int(report.version),
                "count": len(deliveries),
                "deliveries": [delivery_dto(row) for row in deliveries],
            }
            if len(deliveries) == 1:
                result["delivery_id"] = str(deliveries[0].pk)
            return result

    action = "identify_critical_values"
    if idempotency_key:
        return run_idempotent(
            "diag:" + digest([action, staff["id"], str(idempotency_key)], purpose="diag-receipt")[:56],
            digest([action, params], purpose="diag-request"), run,
        )
    return run()


def deliver_critical_value(
    delivery_id,
    target_doctor_id=None,
    channel="IN_APP",
    message="",
    actor=None,
    idempotency_key="",
):
    staff = actor_staff(actor, DIAG_WRITERS | ADMIN_ROLES) if actor is not None else dict(SYSTEM_STAFF)
    params = {"delivery_id": str(delivery_id), "target_doctor_id": str(target_doctor_id or ""),
              "channel": str(channel or "IN_APP")}

    def run():
        with transaction.atomic():
            row = get_delivery(delivery_id)
            if row.status in ("ACKED", "CLOSED"):
                error("CRIT_ALREADY_ACKED", "危急值已确认，禁止重复送达", 409)
            if row.status == "DELIVERED":
                can = staff.get("role") in PHYSICIANS and row.status in ("DELIVERED", "ESCALATED")
                return {**delivery_dto(row, can_ack=can), "delivered": True, "idempotent": True}
            target = row.target_doctor_id
            if target_doctor_id is not None:
                candidate = uuid_value(target_doctor_id)
                snapshot = kernel.get_staff_identity_snapshot(candidate)
                if (
                    not snapshot or not snapshot.get("is_active")
                    or snapshot.get("role") not in PHYSICIANS
                ):
                    error("CRIT_DOCTOR_UNAUTHORIZED", "目标接收人必须为执业医师", 403)
                target = candidate
            now = db_now()
            updated = CriticalValueDelivery.objects.filter(
                pk=row.pk, version=row.version, status__in=("PENDING", "ESCALATED"),
            ).update(status="DELIVERED", target_doctor_id=target, delivered_at=now,
                     version=int(row.version) + 1, updated_at=now)
            if updated != 1:
                error("CRIT_ILLEGAL_TRANSITION", "危急值递送状态已变化", 409)
            row.status, row.target_doctor_id, row.delivered_at = "DELIVERED", target, now
            row.version = int(row.version) + 1
            attempt = CriticalValueAttempt.objects.create(
                delivery=row, channel=str(channel or "IN_APP")[:32],
                target=str(target or ""), sent_at=now,
                ack_ref=f"DELIV-{uuid4().hex[:12].upper()}", result="SENT",
                detail=jsonable({"message_present": bool(message)}),
            )
            emit_domain(
                staff=staff, stream_type="critical_delivery", stream_id=row.pk,
                action="CRITICAL_DELIVER", resource_type="critical_value_delivery",
                resource_id=row.pk,
                events=[("CriticalValueDelivered", {
                    "delivery_id": str(row.pk), "attempt_id": str(attempt.pk),
                    "channel": attempt.channel, "status": row.status,
                })],
                outbox=[("diagnostics.critical.deliver", {
                    "delivery_id": str(row.pk), "target_doctor_id": str(target or ""),
                    "channel": attempt.channel, "ack_ref": attempt.ack_ref,
                })],
                detail={"delivery_id": str(row.pk), "channel": attempt.channel,
                        "status": row.status},
            )
            can = staff.get("role") in PHYSICIANS and row.status in ("DELIVERED", "ESCALATED")
            return {**delivery_dto(row, can_ack=can), "attempt_id": str(attempt.pk), "delivered": True}

    action = "deliver_critical_value"
    if idempotency_key:
        return run_idempotent(
            "diag:" + digest([action, staff["id"], str(idempotency_key)], purpose="diag-receipt")[:56],
            digest([action, params], purpose="diag-request"), run,
        )
    return run()


def auto_handle_report_criticals(report, *, staff=None):
    """报告发布同事务内按 (report_id, report_version, item_code) 幂等创建并自动送达危急值。

    只写业务行并返回 (delivery, attempt) 列表，由发布流程合并进同一域事件事务提交，
    避免同一事务重复锁定 L12 StreamHead 破坏锁序守卫。
    """
    parsed = extract_critical_items(report.result_json or {})
    if not parsed:
        return []
    target = target_from_encounter(report.encounter_id)
    now = db_now()
    deliveries = []
    for item in parsed:
        code = item["item_code"]
        if CriticalValueDelivery.objects.filter(
            report_id=report.pk, report_version=int(report.version), item_code=code,
        ).exists():
            continue
        snapshot = jsonable({
            "item_code": code,
            "value": str(item.get("value", item.get("result", ""))),
            "unit": str(item.get("unit") or ""),
            "flag": str(item.get("flag") or item.get("severity") or "CRITICAL"),
            "reference_range": str(item.get("reference_range") or item.get("ref_range") or ""),
            "report_id": str(report.pk),
            "report_version": int(report.version),
            "report_snapshot_hash": report.snapshot_hash,
            "captured_at": utc_iso(now),
        })
        row = CriticalValueDelivery.objects.create(
            report=report, report_version=int(report.version), item_code=code,
            value_hash=digest(snapshot, purpose="diag-crit-value"),
            value_snapshot=snapshot, rule_version="CRITICAL_RULES:v1",
            target_doctor_id=target, patient_id=report.patient_id,
            encounter_id=report.encounter_id, status="DELIVERED",
            delivered_at=now, version=1,
        )
        attempt = CriticalValueAttempt.objects.create(
            delivery=row, channel="IN_APP", target=str(target or ""),
            sent_at=now, ack_ref=f"DELIV-{uuid4().hex[:12].upper()}", result="SENT",
            detail=jsonable({"auto": True, "report_id": str(report.pk)}),
        )
        deliveries.append((row, attempt))
    return deliveries
