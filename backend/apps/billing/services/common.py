"""模块 07 服务公共工具：认证范围、金额校验、幂等摘要与事件审计。"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID, uuid4

from django.db import transaction
from django.utils import timezone

from apps.kernel import facade as kernel
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

MONEY = Decimal("0.01")
QTY = Decimal("0.0001")

CHARGE_ROLES = {"front_desk", "sys_admin", "ops_director"}
EXEC_ROLES = {
    "outpatient_doc", "inpatient_doc", "nurse", "pharmacist", "technician",
    "sys_admin", "ops_director",
}
ADMIN_ROLES = {"sys_admin", "ops_director"}
FINANCE_ROLES = ADMIN_ROLES | {"front_desk"}


def error(code: str, message: str, status: int = 409, detail=None):
    raise DomainError(code, message, status, detail)


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      default=str)


def digest(value, *, purpose: str = "billing") -> str:
    material = canonical_json(value).encode("utf-8")
    return hashlib.sha256(purpose.encode() + b"\0" + material).hexdigest()


def jsonable(value):
    return json.loads(json.dumps(value, sort_keys=True, default=str))


def uuid_value(value, *, code: str = "INVALID_REQUEST_422", status: int = 422):
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        error(code, "标识格式无效", status)


def uuid_or_none(value):
    if value is None or value == "":
        return None
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def decimal_value(value, places: str = "0.01", *, field: str = "金额",
                  positive: bool = False, nonzero: bool = False,
                  code: str = "INVALID_REQUEST_422") -> Decimal:
    if value is None or isinstance(value, bool):
        error(code, f"{field}无效", 422)
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        error(code, f"{field}无效", 422)
    if not number.is_finite():
        error(code, f"{field}无效", 422)
    unit = Decimal(places)
    quantized = number.quantize(unit)
    if quantized != number:
        error(code, f"{field}精度超出允许位数", 422)
    if positive and quantized <= 0:
        error(code, f"{field}必须大于 0", 422)
    if nonzero and quantized == 0:
        error(code, f"{field}不能为 0", 422)
    return quantized


def text_value(value, *, field: str = "文本", max_length: int = 256,
               required: bool = True, code: str = "INVALID_REQUEST_422") -> str:
    text = "" if value is None else str(value).strip()
    if required and not text:
        error(code, f"{field}不能为空", 422)
    if len(text) > max_length:
        error(code, f"{field}过长", 422)
    return text


def actor_id(actor) -> UUID | None:
    if actor is None:
        return None
    if isinstance(actor, dict):
        raw = actor.get("id") or actor.get("pk")
    else:
        raw = getattr(actor, "pk", None) or getattr(actor, "id", None)
    value = uuid_or_none(raw)
    return value


def actor_info(actor) -> dict:
    if actor is None:
        return {"id": None, "name": "system", "role": "system", "username": "system"}
    if isinstance(actor, dict):
        raw_id = actor.get("id") or actor.get("pk")
        return {
            "id": uuid_or_none(raw_id),
            "name": str(actor.get("display_name") or actor.get("username") or actor.get("name") or "system"),
            "username": str(actor.get("username") or actor.get("name") or "system"),
            "role": str(actor.get("role") or "system"),
        }
    raw_id = getattr(actor, "pk", None) or getattr(actor, "id", None)
    role = str(getattr(actor, "role", "") or "system")
    username = str(getattr(actor, "username", "") or getattr(actor, "display_name", "") or "system")
    return {
        "id": uuid_or_none(raw_id),
        "name": str(getattr(actor, "display_name", "") or username),
        "username": username,
        "role": role,
    }


def require_roles(actor, roles: set[str], *, code: str = "BILL_SCOPE_DENIED"):
    if actor is None:
        return
    info = actor_info(actor)
    if info["role"] not in roles:
        raise DomainError(code, "当前身份无权执行该财务操作", 403,
                          {"role": info["role"], "required": sorted(roles)})
    if info["id"] is None:
        raise DomainError("AUTH_REQUIRED", "需要有效员工身份", 401)


def assert_encounter_access(encounter_id, actor=None, *, code: str = "BILL_SCOPE_DENIED"):
    key = uuid_value(encounter_id, code=code, status=403)
    try:
        if actor is None:
            return pr.get_encounter_billing_ref(str(key))
        return pr.get_encounter_billing_ref(str(key), actor=actor)
    except DomainError as exc:
        if exc.status_code in (403, 404) or "FORBIDDEN" in str(exc.code):
            raise DomainError(code, "就诊不存在或访问越权", 403,
                              {"encounter_id": str(key)}) from exc
        raise


def assert_patient_access(patient_id, actor=None, *, code: str = "BILL_SCOPE_DENIED"):
    key = uuid_value(patient_id, code=code, status=403)
    try:
        if actor is None:
            return pr.get_patient_billing_ref(str(key))
        return pr.get_patient_billing_ref(str(key), actor=actor)
    except DomainError as exc:
        if exc.status_code in (403, 404) or "FORBIDDEN" in str(exc.code):
            raise DomainError(code, "患者不存在或访问越权", 403,
                              {"patient_id": str(key)}) from exc
        raise


def db_now():
    return timezone.now()


def local_date(moment: datetime | None = None) -> date:
    return timezone.localtime(moment or timezone.now()).date()


def emit_event(
    actor,
    *,
    stream_type: str,
    stream_id,
    event_type: str,
    payload: dict,
    action: str,
    resource_type: str,
    resource_id,
    detail: dict | None = None,
    outbox_topic: str | None = None,
) -> list[str]:
    """同事务写 L12 事件/Outbox 与显式审计。"""
    info = actor_info(actor)
    serial = jsonable(payload)
    outbox = [
        kernel.OutboxIntent(
            outbox_topic or event_type, serial, aggregate_type=stream_type,
            aggregate_id=str(stream_id),
        )
    ]
    result = kernel.commit_domain_events(
        kernel.ActorRef(
            id=str(info["id"]) if info["id"] else "system",
            name=info["name"], role=info["role"],
        ),
        kernel.CommitEventsCmd(
            idempotency_key="",
            stream_type=stream_type,
            stream_id=str(stream_id),
            events=[kernel.NewEvent(event_type, serial)],
            outbox=outbox,
        ),
    )
    kernel.record_audit(
        actor_id=str(info["id"] or "system"),
        actor_name=info["name"],
        actor_role=info["role"],
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id),
        detail=jsonable(detail or {}),
    )
    return list(result.event_ids)


def audit_only(actor, *, action: str, resource_type: str, resource_id,
               detail: dict | None = None, result: str = "SUCCESS") -> None:
    info = actor_info(actor)
    kernel.record_audit(
        actor_id=str(info["id"] or "system"),
        actor_name=info["name"],
        actor_role=info["role"],
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id),
        result=result,
        detail=jsonable(detail or {}),
    )


def new_key(prefix: str = "bill") -> str:
    return f"{prefix}-{uuid4().hex}"


def run_guard(fn):
    """统一捕获数据库唯一/检查冲突，转为稳定财务领域错误。"""
    try:
        return fn()
    except DomainError:
        raise
    except Exception as exc:
        from django.db import DatabaseError

        if isinstance(exc, DatabaseError):
            raise DomainError("BILL_DB_CONSTRAINT", f"数据库约束拒绝: {exc}", 409) from exc
        raise


def atomic():
    return transaction.atomic()
