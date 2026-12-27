"""停嘱 Outbox 传播、回执单调状态机与超时失败重试。"""

from __future__ import annotations

from uuid import uuid4

from django.db import transaction

from apps.kernel import facade as kernel
from apps.orders_med import facade as orders

from ..models import StopPropagation
from .common import (
    DIAG_WRITERS, ADMIN_ROLES, db_now, digest, emit_domain, error, jsonable,
    require_roles, staff_snapshot, utc_iso, uuid_value,
)

SYSTEM_STAFF = {"id": "system", "username": "diagnostics.stop", "role": "system"}


def stop_dto(row: StopPropagation) -> dict:
    return {
        "stop_id": str(row.pk),
        "order_id": str(row.order_id),
        "stop_version": int(row.stop_version),
        "channel": row.channel,
        "status": row.status,
        "ack_no": row.ack_no,
        "acked_at": utc_iso(row.acked_at),
        "sent_at": utc_iso(row.sent_at),
        "outbox_event_id": str(row.outbox_event_id) if row.outbox_event_id else None,
        "attempts": int(row.attempts),
        "last_error": row.last_error,
        "version": int(row.version),
    }


def _actor_or_system(actor):
    if actor is None:
        return dict(SYSTEM_STAFF)
    return staff_snapshot(actor)


def _propagate_one(staff, order, version: int, channel: str) -> dict:
    with transaction.atomic():
        existing = StopPropagation.objects.filter(
            order_id=order["order_id"], stop_version=version, channel=channel,
        ).first()
        if existing is not None:
            return stop_dto(existing)
        now = db_now()
        row = StopPropagation.objects.create(
            order_id=order["order_id"], stop_version=version, channel=channel,
            status="PENDING", version=0, attempts=0, last_error="", created_at=now,
            updated_at=now,
        )
        payload = {
            "stop_id": str(row.pk), "order_id": str(order["order_id"]),
            "order_no": order["order_no"], "stop_version": version,
            "channel": channel,
        }
        actor_ref = kernel.ActorRef(
            id=str(staff.get("id") or "system"),
            name=str(staff.get("username") or staff.get("role") or "system"),
            role=str(staff.get("role") or "system"),
        )
        result = kernel.commit_domain_events(
            actor_ref,
            kernel.CommitEventsCmd(
                idempotency_key=digest(["stop-propagate", str(row.pk), channel], purpose="diag-stop"),
                stream_type="clinical_order", stream_id=str(order["order_id"]),
                events=[kernel.NewEvent("OrderStopPropagated", jsonable(payload))],
                outbox=[kernel.OutboxIntent(
                    topic="diagnostics.stop.propagate", payload=jsonable(payload),
                    aggregate_type="stop_propagation", aggregate_id=str(row.pk),
                    idempotency_key=digest(["stop-outbox", str(row.pk)], purpose="diag-stop"),
                )],
            ),
        )
        row.outbox_event_id = uuid_value(result.outbox_ids[0])
        row.version = 1
        row.updated_at = db_now()
        row.save(update_fields=["outbox_event_id", "version", "updated_at"])
        kernel.record_audit(
            actor_id=str(staff.get("id") or "system"),
            actor_name=str(staff.get("username") or staff.get("role") or "system"),
            actor_role=str(staff.get("role") or "system"),
            action="STOP_PROPAGATE", resource_type="stop_propagation",
            resource_id=str(row.pk),
            detail={"order_id": str(order["order_id"]), "stop_version": version, "channel": channel},
        )
        return stop_dto(row)


def propagate_stop(
    order_id,
    stop_version=None,
    channel=None,
    channels=None,
    actor=None,
    idempotency_key="",
):
    staff = _actor_or_system(actor)
    if actor is not None:
        require_roles(staff, DIAG_WRITERS | ADMIN_ROLES | {"pharmacist"}, code="FORBIDDEN_403")
    order = orders.get_order_for_diagnostics(order_id)
    if order is None:
        error("ORDER_NOT_FOUND_404", "医嘱不存在", 404)
    local_stop = int(order.get("stop_version") or 0)
    version = int(stop_version) if stop_version is not None else local_stop
    if version < 1:
        error("STOP_VERSION_REQUIRED", "医嘱尚未停嘱或缺少停嘱版本", 409)
    if local_stop and version < local_stop:
        error("STOP_VERSION_STALE", "停嘱版本不得回退", 409,
              {"current_stop_version": local_stop})
    raw_channels = channels if channels is not None else channel
    if raw_channels is None:
        target_channels = ["LIS", "PACS"]
    elif isinstance(raw_channels, str):
        target_channels = [raw_channels.upper()]
    else:
        target_channels = [str(item).upper() for item in raw_channels]
    unique_channels = []
    for item in target_channels:
        if item not in ("LIS", "PACS"):
            error("INVALID_REQUEST_422", "停嘱传播通道必须为 LIS/PACS", 422)
        if item not in unique_channels:
            unique_channels.append(item)
    if not unique_channels:
        error("INVALID_REQUEST_422", "缺少停嘱传播通道", 422)
    rows = [_propagate_one(staff, order, version, ch) for ch in unique_channels]
    result = {
        "order_id": str(order["order_id"]),
        "stop_version": version,
        "channels": unique_channels,
        "propagations": rows,
        "LIS": next((row for row in rows if row["channel"] == "LIS"), None),
        "PACS": next((row for row in rows if row["channel"] == "PACS"), None),
        "stop_ids": [row["stop_id"] for row in rows],
        "outbox_event_ids": [row["outbox_event_id"] for row in rows],
    }
    statuses = {row["status"] for row in rows}
    result["status"] = next(iter(statuses)) if len(statuses) == 1 else "MIXED"
    if len(rows) == 1:
        result.update(rows[0])
    return result


def list_stop_propagations(order_id=None, status=None, channel=None) -> dict:
    qs = StopPropagation.objects.all()
    if order_id is not None:
        qs = qs.filter(order_id=uuid_value(order_id))
    if status:
        qs = qs.filter(status=str(status).upper())
    if channel:
        qs = qs.filter(channel=str(channel).upper())
    rows = list(qs.order_by("order_id", "channel", "stop_version"))
    items = [stop_dto(row) for row in rows]
    return {"count": len(items), "items": items, "propagations": items}


def _find_stop(
    stop_id=None, *, order_id=None, channel=None, stop_version=None, require_latest=True
):
    if stop_id is not None:
        key = uuid_value(stop_id, code="STOP_PROPAGATION_NOT_FOUND", status=404)
        row = StopPropagation.objects.filter(pk=key).first()
        if row is None:
            error("STOP_PROPAGATION_NOT_FOUND", "停嘱传播记录不存在", 404)
        return row
    if order_id is None or channel is None:
        error("INVALID_REQUEST_422", "需要 stop_id 或 order_id+channel", 422)
    qs = StopPropagation.objects.filter(
        order_id=uuid_value(order_id), channel=str(channel).upper(),
    )
    if stop_version is not None:
        qs = qs.filter(stop_version=int(stop_version))
    else:
        qs = qs.order_by("-stop_version")
    row = qs.first()
    if row is None:
        error("STOP_PROPAGATION_NOT_FOUND", "停嘱传播记录不存在", 404)
    return row


def _latest_for_channel(row: StopPropagation):
    return (
        StopPropagation.objects.filter(order_id=row.order_id, channel=row.channel)
        .order_by("-stop_version")
        .first()
    )


def record_stop_receipt(
    stop_id=None,
    *,
    order_id=None,
    channel=None,
    stop_version=None,
    status="ACKED",
    ack_no=None,
    acked_at=None,
    actor=None,
):
    staff = _actor_or_system(actor)
    target_status = str(status or "ACKED").upper()
    if target_status not in ("PENDING", "SENT", "ACKED", "FAILED"):
        error("INVALID_REQUEST_422", "回执状态非法", 422)
    with transaction.atomic():
        row = _find_stop(
            stop_id, order_id=order_id, channel=channel, stop_version=stop_version,
        )
        latest = _latest_for_channel(row)
        if latest is not None and int(row.stop_version) < int(latest.stop_version):
            return {
                "accepted": False, "stale": True, "reason": "STOP_RECEIPT_STALE",
                "stop_id": str(row.pk), "stop_version": int(row.stop_version),
                "latest_stop_version": int(latest.stop_version),
                "status": latest.status, "propagation": stop_dto(latest),
            }
        if row.status == "ACKED":
            if target_status == "ACKED":
                return {
                    "accepted": True, "idempotent": True,
                    "propagation": stop_dto(row), **stop_dto(row),
                }
            return {
                "accepted": False, "stale": True, "reason": "STOP_ALREADY_ACKED",
                "propagation": stop_dto(row), **stop_dto(row),
            }
        if row.status == "SENT" and target_status == "PENDING":
            return {
                "accepted": False, "stale": True, "reason": "STOP_STATUS_REGRESSION",
                "propagation": stop_dto(row), **stop_dto(row),
            }
        now = db_now()
        updates = {"version": int(row.version) + 1, "updated_at": now}
        event_type = "StopReceiptRecorded"
        if target_status == "ACKED":
            if not str(ack_no or "").strip() and not row.ack_no:
                updates["ack_no"] = f"ACK-{uuid4().hex[:12].upper()}"
            elif ack_no:
                updates["ack_no"] = str(ack_no).strip()
            updates["acked_at"] = acked_at or now
            updates["status"] = "ACKED"
            updates["last_error"] = ""
            event_type = "StopPropagationAcked"
        elif target_status == "SENT":
            updates["status"] = "SENT"
            updates["sent_at"] = now
            if ack_no:
                updates["ack_no"] = str(ack_no).strip()
            event_type = "StopPropagationSent"
        elif target_status == "FAILED":
            updates["status"] = "FAILED"
            updates["attempts"] = int(row.attempts) + 1
            if ack_no:
                updates["last_error"] = str(ack_no)[:256]
        updated = StopPropagation.objects.filter(
            pk=row.pk, version=row.version, status=row.status,
        ).update(**updates)
        if updated != 1:
            error("VERSION_STALE_409", "停嘱传播记录状态已变化", 409)
        for name, value in updates.items():
            setattr(row, name, value)
        emit_domain(
            staff=staff, stream_type="stop_propagation", stream_id=row.pk,
            action="STOP_RECEIPT", resource_type="stop_propagation", resource_id=row.pk,
            events=[(event_type, {
                "stop_id": str(row.pk), "order_id": str(row.order_id),
                "channel": row.channel, "stop_version": int(row.stop_version),
                "status": row.status,
            })],
            detail={"stop_id": str(row.pk), "status": row.status,
                    "stop_version": int(row.stop_version)},
        )
        payload = stop_dto(row)
        return {"accepted": True, "stale": False, "propagation": payload, **payload}


def record_stop_failure(
    stop_id=None,
    *,
    order_id=None,
    channel=None,
    stop_version=None,
    error_text="",
    timeout=True,
    status_code=None,
    actor=None,
):
    staff = _actor_or_system(actor)
    failure_is_retryable = bool(timeout) or status_code in (404, 408, 503, 504)
    with transaction.atomic():
        row = _find_stop(
            stop_id, order_id=order_id, channel=channel, stop_version=stop_version,
        )
        latest = _latest_for_channel(row)
        if latest is not None and int(row.stop_version) < int(latest.stop_version):
            return {
                "accepted": False, "stale": True, "reason": "STOP_RECEIPT_STALE",
                "propagation": stop_dto(latest),
            }
        if row.status == "ACKED":
            payload = stop_dto(row)
            return {
                "accepted": False, "reason": "STOP_ALREADY_ACKED",
                "propagation": payload, **payload,
            }
        new_status = "PENDING" if failure_is_retryable else "FAILED"
        now = db_now()
        updates = {
            "status": new_status, "attempts": int(row.attempts) + 1,
            "last_error": str(error_text or "delivery_failed")[:256],
            "version": int(row.version) + 1, "updated_at": now,
        }
        updated = StopPropagation.objects.filter(
            pk=row.pk, version=row.version, status=row.status,
        ).update(**updates)
        if updated != 1:
            error("VERSION_STALE_409", "停嘱传播记录状态已变化", 409)
        for name, value in updates.items():
            setattr(row, name, value)
        emit_domain(
            staff=staff, stream_type="stop_propagation", stream_id=row.pk,
            action="STOP_DELIVERY_FAILED", resource_type="stop_propagation",
            resource_id=row.pk,
            events=[("StopDeliveryFailed", {
                "stop_id": str(row.pk), "channel": row.channel,
                "status": row.status, "retryable": failure_is_retryable,
            })],
            detail={"stop_id": str(row.pk), "status": row.status,
                    "attempts": int(row.attempts)},
        )
        payload = stop_dto(row)
        return {"accepted": True, "propagation": payload, **payload}


def mark_stop_sent(stop_id=None, *, order_id=None, channel=None, stop_version=None, actor=None):
    return record_stop_receipt(
        stop_id, order_id=order_id, channel=channel, stop_version=stop_version,
        status="SENT", actor=actor,
    )


def ack_stop_propagation(
    order_id=None, channel=None, stop_version=None, *, stop_id=None,
    ack_no="", status="ACKED", actor=None,
):
    return record_stop_receipt(
        stop_id, order_id=order_id, channel=channel, stop_version=stop_version,
        status=status, ack_no=ack_no, actor=actor,
    )
