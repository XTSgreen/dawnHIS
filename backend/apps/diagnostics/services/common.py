"""模块 06 公共服务工具：角色、校验、幂等、锁、事件与审计。"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone as dt_timezone
from uuid import UUID, uuid4

from django.db import connection, transaction
from django.utils import timezone

from apps.kernel import facade as kernel
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

PHYSICIANS = {"outpatient_doc", "inpatient_doc"}
NURSES = {"nurse"}
TECHNICIANS = {"technician"}
CLINICAL = PHYSICIANS | NURSES
DIAG_WRITERS = CLINICAL | TECHNICIANS
ADMIN_ROLES = {"sys_admin", "ops_director", "sec_auditor"}
READ_GLOBAL_ROLES = ADMIN_ROLES
PHARMACISTS = {"pharmacist"}


def error(code: str, message: str = "请求不符合当前业务状态", status: int = 409, detail=None):
    raise DomainError(code, message, int(status), detail)


def jsonable(value):
    return json.loads(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, default=str)
    )


def canonical_json(value) -> str:
    return json.dumps(
        jsonable(value), sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def digest(value, *, purpose: str = "diagnostics") -> str:
    material = canonical_json(value).encode("utf-8")
    return hashlib.sha256(purpose.encode("utf-8") + b"\0" + material).hexdigest()


def signed_hash(value, secret_hash: str, *, timestamp: str | int = "") -> str:
    import hmac

    key = str(secret_hash or "").encode("utf-8")
    body = f"{timestamp}|{canonical_json(value)}".encode("utf-8")
    return hmac.new(key, body, hashlib.sha256).hexdigest()


def db_now() -> datetime:
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT clock_timestamp()")
            return cursor.fetchone()[0]
    return timezone.now()


def utc_iso(value) -> str | None:
    if value is None:
        return None
    if timezone.is_naive(value):
        value = timezone.make_aware(value, dt_timezone.utc)
    return value.astimezone(dt_timezone.utc).isoformat()


def uuid_value(value, *, code: str = "INVALID_REQUEST_422", status: int = 422) -> UUID:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        error(code, "标识格式无效", status)


def parse_time(value, field: str = "时间") -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            error("INVALID_REQUEST_422", f"{field}格式无效", 422)
    if timezone.is_naive(moment):
        moment = timezone.make_aware(moment, timezone.get_current_timezone())
    return moment


def staff_snapshot(actor) -> dict:
    if actor is None:
        error("AUTH_REQUIRED", "需要有效员工身份", 401)
    if isinstance(actor, dict):
        raw = actor.get("id") or actor.get("pk") or actor.get("actor_id")
    else:
        raw = getattr(actor, "pk", None) or getattr(actor, "id", None)
    if raw is None:
        raw = actor
    try:
        staff_id = UUID(str(raw))
    except (TypeError, ValueError, AttributeError):
        error("AUTH_REQUIRED", "需要有效员工身份", 401)
    snapshot = kernel.get_staff_identity_snapshot(staff_id, include_department_code=True)
    if not snapshot or not snapshot.get("is_active"):
        error("AUTH_REQUIRED", "需要有效员工身份", 401)
    snapshot = dict(snapshot)
    snapshot["id"] = str(snapshot["id"])
    return snapshot


def require_roles(staff: dict, roles, *, code: str = "FORBIDDEN_403", message: str = "无权执行此操作"):
    if staff.get("role") not in set(roles):
        error(code, message, 403)
    return staff


def resolve_order_by_id(order_id) -> dict | None:
    return orders.get_order_for_diagnostics(order_id)


def require_order_by_id(order_id, *, code: str = "ORDER_NOT_FOUND_404") -> dict:
    dto = resolve_order_by_id(order_id)
    if dto is None:
        error(code, "医嘱不存在", 404)
    return dto


def require_active_order(order_id) -> dict:
    order = require_order_by_id(order_id, code="SPEC_ORDER_NOT_ACTIVE")
    if order.get("status") != "ACTIVE" or order.get("is_stopped"):
        error("SPEC_ORDER_NOT_ACTIVE", "医嘱未生效或已停嘱", 409, {"order_id": str(order_id)})
    return order


def patient_min(patient_id) -> dict:
    try:
        return pr.get_patient_min(str(patient_id))
    except DomainError as exc:
        if str(exc.code).endswith("404"):
            error("PATIENT_NOT_FOUND_404", "患者不存在", 404)
        raise


def encounter_dto(encounter_id) -> dict:
    try:
        return pr.get_encounter(str(encounter_id))
    except DomainError as exc:
        if str(exc.code).endswith("404"):
            error("ENCOUNTER_NOT_FOUND_404", "就诊不存在", 404)
        raise


def check_care_relation(staff: dict, encounter: dict, *, roles=PHYSICIANS) -> bool:
    if staff.get("role") not in set(roles):
        return False
    attending = encounter.get("attending_id")
    if attending:
        return str(attending) == str(staff["id"])
    return bool(
        encounter.get("department_code")
        and staff.get("department_code") == encounter.get("department_code")
    )


def run_idempotent(key: str, request_hash: str, fn):
    text = str(key or "").strip()
    if not text:
        return fn()
    return kernel.run_idempotent(text, request_hash, fn)


def audit_event(
    *,
    staff: dict,
    action: str,
    resource_type: str,
    resource_id,
    detail: dict | None = None,
    result: str = "SUCCESS",
    purpose_of_use: str = "",
    break_glass: bool = False,
    break_glass_reason: str = "",
    ip_address: str | None = None,
):
    return kernel.record_audit(
        actor_id=str(staff.get("id") or ""),
        actor_name=str(staff.get("username") or staff.get("display_name") or staff.get("role") or ""),
        actor_role=str(staff.get("role") or ""),
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id or ""),
        result=result,
        purpose_of_use=purpose_of_use,
        break_glass=break_glass,
        break_glass_reason=break_glass_reason,
        ip_address=ip_address,
        detail=jsonable(detail or {}),
    )


def emit_domain(
    *,
    staff: dict,
    stream_type: str,
    stream_id,
    action: str,
    resource_type: str,
    resource_id,
    events: list[tuple[str, dict]] | None = None,
    outbox: list[tuple[str, dict]] | None = None,
    detail: dict | None = None,
    event_key: str = "",
):
    """先写 L12 事件/Outbox，再追加审计；调用方不得持 L8/L9 之外逆序锁。"""
    outbox_ids: list[str] = []
    event_ids: list[str] = []
    events = events or []
    if events:
        actor_ref = kernel.ActorRef(
            id=str(staff.get("id") or ""),
            name=str(staff.get("username") or staff.get("display_name") or staff.get("role") or ""),
            role=str(staff.get("role") or "system"),
        )
        intents = [
            kernel.OutboxIntent(
                topic=topic,
                payload=jsonable(payload),
                aggregate_type=stream_type,
                aggregate_id=str(stream_id),
                idempotency_key=digest([topic, stream_id, event_key, idx], purpose="diag-outbox"),
            )
            for idx, (topic, payload) in enumerate(outbox or [], start=1)
        ]
        key_material = str(event_key or uuid4().hex)
        result = kernel.commit_domain_events(
            actor_ref,
            kernel.CommitEventsCmd(
                idempotency_key=digest(
                    [action, resource_type, str(resource_id), key_material, len(events)],
                    purpose="diag-event",
                ),
                stream_type=stream_type,
                stream_id=str(stream_id),
                events=[kernel.NewEvent(event_type, jsonable(payload)) for event_type, payload in events],
                outbox=intents,
            ),
        )
        event_ids = list(result.event_ids)
        outbox_ids = list(result.outbox_ids)
    receipt = audit_event(
        staff=staff,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        detail=detail or {},
    )
    return event_ids, outbox_ids, receipt


def next_version(model, **filters) -> int:
    from django.db.models import Max

    current = model.objects.filter(**filters).aggregate(value=Max("version"))["value"]
    return int(current or 0) + 1


def new_id() -> str:
    return str(uuid4())
