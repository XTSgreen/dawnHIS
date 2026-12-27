"""Outbox 安全投影 Worker 与到期回收/排队仿真定时任务。"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any
from uuid import uuid4

from django.db import connection, transaction
from django.utils import timezone

from apps.ai_twin import facade as ai_twin
from apps.ai_twin.models import SimulationRun
from apps.diagnostics import facade as diagnostics
from apps.emr import facade as emr
from apps.interop_research import facade as research
from apps.kernel import facade as kernel
from apps.kernel.middleware import bind_request_id, reset_request_id
from apps.kernel.models import OutboxEvent
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr
from apps.realtime import facade as realtime

from .dataflow import apply_dataflow_event
from .outbox_rules import (
    PHARMACY_EVENTS,
    PUBLIC_EVENT_TYPES,
    _derive_department,
    _map_event_type,
    _public_entity_key,
    _public_payload,
    _scrub,
    _staff_routing,
)

logger = logging.getLogger(__name__)
MAX_RETRIES = 5

def _project_row(row: OutboxEvent) -> None:
    payload = row.payload_json if isinstance(row.payload_json, dict) else {}
    token = bind_request_id(payload.get("request_id"))
    try:
        event_type = _map_event_type(row.topic)
        dept = _derive_department(row, payload)
        if event_type in PUBLIC_EVENT_TYPES:
            safe_payload = _public_payload(row, event_type, payload, dept)
            if event_type in PHARMACY_EVENTS:
                routing = {
                    "department_code": dept or "",
                    "target_terminal_types": ["PHARMACY_SCREEN", "PHARMACY", "KIOSK"],
                    "target_roles": ["pharmacist", "technician"],
                    "target_staff_ids": [],
                    "priority": "ROUTINE",
                }
            else:
                routing = {
                    "department_code": dept or "",
                    "target_terminal_types": ["QUEUE_SCREEN", "KIOSK"],
                    "target_roles": [],
                    "target_staff_ids": [],
                    "priority": "ROUTINE",
                }
        else:
            safe_payload = _scrub(payload)
            if dept:
                safe_payload["department_code"] = dept
            routing = _staff_routing(event_type, dept, payload)
        realtime.publish_event({
            "source_event_id": str(row.id),
            "event_type": event_type,
            "payload": safe_payload,
            "routing": routing,
            "entity_key": _public_entity_key(event_type, payload)
            if event_type in PUBLIC_EVENT_TYPES else None,
        })
        apply_dataflow_event(row, event_type, payload)
    finally:
        if token is not None:
            reset_request_id(token)


def process_outbox_once(limit: int = 100) -> dict[str, Any]:
    """扫描未处理 OutboxEvent 并幂等安全投影到 realtime。"""
    try:
        limit_value = max(1, min(int(limit or 100), 500))
    except (TypeError, ValueError):
        limit_value = 100
    stats: dict[str, Any] = {
        "processed": 0, "published": 0, "failed": 0, "dead": 0,
        "skipped": 0, "errors": [],
    }
    for _ in range(limit_value):
        with transaction.atomic():
            now = timezone.now()
            qs = OutboxEvent.objects.filter(
                status=OutboxEvent.STATUS_PENDING, available_at__lte=now,
            ).order_by("created_at", "pk")
            if connection.vendor == "postgresql":
                qs = qs.select_for_update(skip_locked=True)
            row = qs.first()
            if row is None:
                break
            stats["processed"] += 1
            try:
                with transaction.atomic():
                    _project_row(row)
                row.status = OutboxEvent.STATUS_PUBLISHED
                row.save(update_fields=["status"])
                stats["published"] += 1
            except Exception as exc:  # 单事件失败隔离，不阻塞其他事件
                stats["failed"] += 1
                row.retry_count = int(row.retry_count or 0) + 1
                if row.retry_count >= MAX_RETRIES:
                    row.status = OutboxEvent.STATUS_DEAD
                    stats["dead"] += 1
                else:
                    row.status = OutboxEvent.STATUS_PENDING
                    delay = min(300, 2 ** row.retry_count)
                    row.available_at = timezone.now() + timedelta(seconds=delay)
                row.save(update_fields=["status", "retry_count", "available_at"])
                stats["errors"].append({
                    "outbox_id": str(row.id), "topic": row.topic,
                    "error": f"{type(exc).__name__}: {exc}"[:240],
                })
                logger.warning("outbox projection failed id=%s topic=%s error=%s",
                               row.id, row.topic, exc)
    return stats


def _run_housekeeping_tasks() -> dict[str, Any]:
    system = pr.SYSTEM
    tasks = [
        ("expire_break_glass", lambda: kernel.expire_break_glass()),
        ("expire_holds", lambda: pr.expire_holds(
            actor=system, idempotency_key=f"housekeeping:holds:{uuid4().hex}")),
        ("expire_queue_leases", lambda: pr.expire_queue_leases(
            actor=system, idempotency_key=f"housekeeping:queue:{uuid4().hex}")),
        ("expire_recalls", lambda: pr.expire_recalls(
            actor=system, idempotency_key=f"housekeeping:recalls:{uuid4().hex}")),
        ("expire_bed_reservations", lambda: pr.expire_bed_reservations(
            actor=system, idempotency_key=f"housekeeping:beds:{uuid4().hex}")),
        ("expire_skin_tests", lambda: orders.expire_skin_tests()),
        ("expire_override_approvals", lambda: orders.expire_override_approvals()),
        ("freeze_after_window", lambda: emr.freeze_after_window()),
        ("expire_consults", lambda: emr.expire_consults()),
        ("process_bi_export_jobs", lambda: emr.process_bi_export_jobs()),
        ("escalate_overdue_criticals", lambda: diagnostics.escalate_overdue_criticals()),
        ("purge_expired_exports", lambda: research.purge_expired_exports()),
    ]
    results: dict[str, Any] = {}
    for name, task in tasks:
        try:
            results[name] = task()
        except Exception as exc:
            logger.exception("housekeeping task %s failed", name)
            results[name] = {"error": f"{type(exc).__name__}: {exc}"[:240]}
    # SimPy 排队仿真：领取所有 QUEUED 运行（run_simulation 内部按租约与状态机执行）
    sim_ids: list[str] = []
    try:
        sim_ids = [str(pk) for pk in SimulationRun.objects.filter(
            status="QUEUED",
        ).order_by("created_at", "pk").values_list("pk", flat=True)[:20]]
    except Exception as exc:
        logger.exception("queued simulation scan failed")
        results["queued_simulations"] = {"error": str(exc)[:240]}
    else:
        succeeded = 0
        failed = 0
        errors: list[dict[str, str]] = []
        for sim_id in sim_ids:
            try:
                run = ai_twin.run_simulation(
                    sim_id, actor=None, worker_id="dawn_worker",
                )
                if run.get("status") == "SUCCEEDED":
                    succeeded += 1
                else:
                    failed += 1
            except Exception as exc:
                failed += 1
                errors.append({"simulation_id": sim_id, "error": str(exc)[:200]})
                logger.exception("queued simulation %s failed", sim_id)
        results["queued_simulations"] = {
            "processed": len(sim_ids), "succeeded": succeeded,
            "failed": failed, "errors": errors,
        }
    return results


def run_scheduled_housekeeping() -> dict[str, Any]:
    """以受信 SYSTEM 身份执行各模块到期回收与排队仿真任务。"""
    return _run_housekeeping_tasks()


__all__ = [
    "process_outbox_once",
    "run_scheduled_housekeeping",
]
