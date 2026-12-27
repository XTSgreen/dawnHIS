"""模块 05 公共服务工具：事务命令、幂等、审计、事件、时区与校验。"""

from __future__ import annotations

import hashlib
import inspect
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time
from datetime import timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from functools import wraps
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.utils import timezone

from apps.kernel import facade as kernel
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

SHANGHAI = ZoneInfo("Asia/Shanghai")
PHYSICIANS = {"outpatient_doc", "inpatient_doc"}
NURSES = {"nurse"}
PHARMACISTS = {"pharmacist"}
CLINICAL = PHYSICIANS | NURSES
APPROVER_ROLES = PHYSICIANS | {"sys_admin", "ops_director"}
RECALL_ROLES = PHARMACISTS | {"sys_admin", "ops_director"}
READ_ROLES = CLINICAL | PHARMACISTS | {"sys_admin", "ops_director", "sec_auditor"}
ACTIVE_ENCOUNTERS = {
    "PLANNED", "ARRIVED", "IN_PROGRESS", "ACTIVE", "REGISTERED", "IN_CONSULTATION",
}
CONTROLLED_ROUTES = {
    "PO", "IV", "IVGTT", "IM", "SC", "IH", "SL", "TOP", "PR", "NEB", "ORAL",
    "INHALATION", "SUBCUTANEOUS", "INTRAMUSCULAR", "INTRAVENOUS",
}
DEFAULT_TZ = "Asia/Shanghai"


def error(code: str, message: str = "请求不符合当前业务状态", status: int | None = None,
          detail=None):
    if status is None:
        suffix = code.rsplit("_", 1)[-1]
        status = int(suffix) if suffix.isdigit() else 409
    raise DomainError(code, message, status, detail)


def jsonable(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True, allow_nan=False))


def canonical_json(value) -> str:
    return json.dumps(jsonable(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value, *, purpose: str = "orders_med") -> str:
    material = canonical_json(value).encode("utf-8")
    return hashlib.sha256(purpose.encode() + b"\0" + material).hexdigest()


def sha256_text(value: str) -> str:
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def db_now():
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT clock_timestamp()")
            return cursor.fetchone()[0]
    return timezone.now()


def uuid_value(value, *, code: str = "INVALID_REQUEST_422", status: int = 422):
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        error(code, "标识格式无效", status)


def text_value(value, *, field: str = "文本", max_length: int = 512, required: bool = True) -> str:
    if not isinstance(value, str) or len(value) > max_length:
        error("INVALID_REQUEST_422", f"{field}无效", 422)
    if required and not value.strip():
        error("INVALID_REQUEST_422", f"{field}不能为空", 422)
    return value


def decimal_value(value, *, field: str = "数值", positive: bool = False,
                  places: str = "0.0001", positive_code: str = "INVALID_REQUEST_422") -> Decimal:
    if value is None or isinstance(value, bool):
        error("INVALID_REQUEST_422", f"{field}无效", 422)
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        error("INVALID_REQUEST_422", f"{field}无效", 422)
    if not number.is_finite():
        error("INVALID_REQUEST_422", f"{field}无效", 422)
    if positive and number <= 0:
        error(positive_code, f"{field}必须大于 0", 422)
    return number.quantize(Decimal(places))


def int_value(value, *, field: str = "整数", minimum: int | None = None) -> int:
    if isinstance(value, bool):
        error("INVALID_REQUEST_422", f"{field}无效", 422)
    try:
        number = int(value)
    except (TypeError, ValueError):
        error("INVALID_REQUEST_422", f"{field}无效", 422)
    if minimum is not None and number < minimum:
        error("INVALID_REQUEST_422", f"{field}不得小于 {minimum}", 422)
    return number


def staff_snapshot(actor) -> dict:
    if actor is None:
        error("AUTH_REQUIRED", "需要有效员工身份", 401)
    if isinstance(actor, dict):
        raw = actor.get("id") or actor.get("pk")
    else:
        raw = getattr(actor, "pk", None) or getattr(actor, "id", None)
    if raw is None:
        raw = actor
    snapshot = kernel.get_staff_identity_snapshot(uuid_value(raw, code="AUTH_REQUIRED", status=401),
                                                 include_department_code=True)
    if not snapshot or not snapshot.get("is_active"):
        error("AUTH_REQUIRED", "需要有效员工身份", 401)
    return snapshot


def require_roles(ctx, roles, *, code: str = "FORBIDDEN_403", message: str = "无权执行此操作"):
    if ctx.staff["role"] not in roles:
        error(code, message, 403)


def encounter_dto(encounter_id) -> dict:
    try:
        return pr.get_encounter(str(uuid_value(encounter_id)))
    except DomainError as exc:
        if str(exc.code).endswith("404"):
            error("ENCOUNTER_NOT_FOUND_404", "就诊不存在", 404)
        raise


def patient_min(patient_id) -> dict:
    try:
        return pr.get_patient_min(str(uuid_value(patient_id)))
    except DomainError as exc:
        if str(exc.code).endswith("404"):
            error("PATIENT_NOT_FOUND_404", "患者不存在", 404)
        raise


def assert_encounter_active(encounter: dict) -> dict:
    if encounter.get("status") not in ACTIVE_ENCOUNTERS:
        error("ENCOUNTER_NOT_ACTIVE_409", "就诊不在活动状态", 409)
    return encounter


def same_id(a, b) -> bool:
    return a is not None and b is not None and str(a) == str(b)


def require_care_relation(ctx, encounter: dict, *, roles=PHYSICIANS,
                          code: str = "FORBIDDEN_403"):
    require_roles(ctx, roles, code=code)
    attending = encounter.get("attending_id")
    if attending:
        if not same_id(attending, ctx.actor_id):
            error(code, "缺少就诊诊疗关系", 403)
        return
    if ctx.staff.get("department_code") != encounter.get("department_code"):
        error(code, "缺少就诊诊疗科室关系", 403)


def require_read_access(ctx, encounter: dict, *, code: str = "FORBIDDEN_403"):
    require_roles(ctx, READ_ROLES, code=code)
    if ctx.staff["role"] in {"sys_admin", "ops_director", "sec_auditor", "pharmacist"}:
        return
    attending = encounter.get("attending_id")
    if attending and same_id(attending, ctx.actor_id):
        return
    if ctx.staff.get("department_code") != encounter.get("department_code"):
        error(code, "无权访问该就诊数据", 403)


def local_parts(moment: datetime):
    local = moment.astimezone(SHANGHAI)
    return local.date(), local.timetz().replace(tzinfo=None)


def today_shanghai(now: datetime | None = None) -> date:
    return (now or db_now()).astimezone(SHANGHAI).date()


def aware_time(value, field: str = "时间") -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            error("INVALID_REQUEST_422", f"{field}格式无效", 422)
    if not isinstance(value, datetime) or timezone.is_naive(value):
        error("INVALID_REQUEST_422", f"{field}需要带时区", 422)
    return value


def parse_hhmm(value: str) -> dt_time:
    text = str(value or "").strip()
    parts = text.split(":")
    if len(parts) not in (2, 3):
        error("SCHEDULE_RULE_INVALID_422", "固定时点格式无效", 422)
    try:
        hour, minute = int(parts[0]), int(parts[1])
        second = int(parts[2]) if len(parts) == 3 else 0
        return dt_time(hour=hour, minute=minute, second=second)
    except ValueError:
        error("SCHEDULE_RULE_INVALID_422", "固定时点格式无效", 422)


def fmt_time(value) -> str:
    if value is None:
        return ""
    return value.strftime("%H:%M:%S")


def utc_iso(value) -> str | None:
    if value is None:
        return None
    if timezone.is_naive(value):
        value = timezone.make_aware(value, dt_timezone.utc)
    return value.astimezone(dt_timezone.utc).isoformat()


def lock_row(model, pk, **filters):
    obj = model.objects.filter(pk=uuid_value(pk), **filters).first()
    if obj is None:
        error("NOT_FOUND_404", "资源不存在", 404)
    return kernel.lock_one(model, obj.pk)


def row_or_404(model, pk, *, code: str = "NOT_FOUND_404", message: str = "资源不存在"):
    try:
        key = uuid_value(pk)
    except DomainError as exc:
        error(code, message, 404)
        raise exc
    obj = model.objects.filter(pk=key).first()
    if obj is None:
        error(code, message, 404)
    return obj


def expect_version(obj, expected_version, *, code: str = "VERSION_STALE_409"):
    if expected_version is None:
        error("IF_MATCH_REQUIRED_428", "既有资源写命令需要 If-Match 强版本", 428)
    if type(expected_version) is not int or expected_version < 0:
        error("INVALID_REQUEST_422", "If-Match 版本格式无效", 422)
    if int(obj.version) != int(expected_version):
        error(code, "资源版本已变化", 409)


def cas_update(obj, *, expected_version=None, guards=None, code: str = "VERSION_STALE_409",
               **updates):
    version = int(obj.version)
    if expected_version is not None and int(expected_version) != version:
        error(code, "资源版本已变化", 409)
    updates.setdefault("version", version + 1)
    if hasattr(obj, "updated_at"):
        updates.setdefault("updated_at", db_now())
    updated = type(obj).objects.filter(pk=obj.pk, version=version, **(guards or {})).update(**updates)
    if updated != 1:
        error(code, "资源状态已变化", 409)
    for name, value in updates.items():
        setattr(obj, name, value)
    return obj


@dataclass
class CommandContext:
    key: str
    actor_id: UUID
    staff: dict
    role: str
    events: list = field(default_factory=list)
    stream: tuple | None = None
    last_commit: object | None = None

    def emit(self, stream_type: str, stream_id, event_type: str, **payload):
        if self.stream is None:
            self.stream = (stream_type, str(stream_id))
        safe = {key: value for key, value in payload.items() if key not in _SENSITIVE_KEYS}
        self.events.append(kernel.NewEvent(event_type, jsonable(safe)))

    def commit(self, action: str, *, resource_type: str, resource_id, detail: dict | None = None,
               stream_type: str | None = None, stream_id=None):
        event_ids: list[str] = []
        outbox_ids: list[str] = []
        if self.events:
            stype = stream_type or (self.stream[0] if self.stream else "orders_med")
            sid = str(stream_id if stream_id is not None else (self.stream[1] if self.stream else self.actor_id))
            result = kernel.commit_domain_events(
                kernel.ActorRef(id=str(self.actor_id), name=self.staff.get("username", ""), role=self.role),
                kernel.CommitEventsCmd(
                    idempotency_key=f"om-evt:{action}:{self.key[:48]}",
                    stream_type=stype,
                    stream_id=sid,
                    events=self.events,
                    outbox=[
                        kernel.OutboxIntent(
                            event.event_type, event.payload, aggregate_type=stype,
                            aggregate_id=sid, idempotency_key=f"om:{event.event_type}",
                        )
                        for event in self.events
                    ],
                ),
            )
            self.last_commit = result
            event_ids = list(result.event_ids)
            outbox_ids = list(result.outbox_ids)
            self.events = []
        kernel.record_audit(
            actor_id=str(self.actor_id),
            actor_name=self.staff.get("username", ""),
            actor_role=self.role,
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id),
            detail=jsonable(detail or {}),
        )
        return event_ids, outbox_ids


_SENSITIVE_KEYS = {
    "password", "reauth_password", "approval_token", "token", "raw_token", "diagnosis",
    "allergy_detail", "patient_name",
}
_SECRET_RESULT_KEYS = {"approval_token", "ack_token"}


def audit_denial(staff_id, role, action: str, code: str, resource_type: str = "orders_med"):
    try:
        with transaction.atomic():
            kernel.record_audit(
                actor_id=str(staff_id), actor_role=str(role or ""), action=action,
                resource_type=resource_type, result="DENIED", detail={"code": str(code)},
            )
    except Exception:
        pass


def command(fn):
    signature = inspect.signature(fn)

    @wraps(fn)
    def execute(*args, actor=None, idempotency_key: str = "", **kwargs):
        key_text = str(idempotency_key or "").strip()
        if not key_text:
            error("IDEMPOTENCY_KEY_REQUIRED_422", "写命令需要 Idempotency-Key", 422)
        staff = staff_snapshot(actor)
        try:
            bound = signature.bind(None, *args, **kwargs)
        except TypeError:
            error("INVALID_REQUEST_422", "命令参数无效", 422)
        bound.apply_defaults()
        params = {name: value for name, value in bound.arguments.items() if name != "ctx"}
        request_hash = digest([fn.__name__, params], purpose="om-request")
        receipt_key = "om:" + digest([str(staff["id"]), key_text], purpose="om-receipt")[:56]
        holder: dict = {}

        def run():
            with transaction.atomic():
                kernel.lock_staff_identity(staff["id"])
                current = staff_snapshot(staff["id"])
                ctx = CommandContext(
                    key=receipt_key, actor_id=current["id"], staff=current, role=current["role"],
                )
                bound.arguments["ctx"] = ctx
                raw = jsonable(fn(*bound.args, **bound.kwargs))
                secrets = {}
                if isinstance(raw, dict):
                    for name in list(raw.keys()):
                        if name in _SECRET_RESULT_KEYS:
                            secrets[name] = raw.pop(name)
                holder["result"] = {**raw, **secrets} if isinstance(raw, dict) else raw
                return raw

        try:
            stored = kernel.run_idempotent(receipt_key, request_hash, run)
            return holder["result"] if "result" in holder else stored
        except DomainError as exc:
            if exc.code == "IDEMPOTENCY_CONFLICT":
                audit_denial(staff["id"], staff["role"], fn.__name__, "IDEMPOTENCY_MISMATCH_409")
                raise DomainError("IDEMPOTENCY_MISMATCH_409", "幂等键已用于其他请求", 409) from exc
            audit_denial(staff["id"], staff["role"], fn.__name__, exc.code)
            raise
        except IntegrityError:
            audit_denial(staff["id"], staff["role"], fn.__name__, "RESOURCE_CONFLICT_409")
            error("RESOURCE_CONFLICT_409", "资源约束冲突", 409)
        except (ValidationError, TypeError, ValueError, OverflowError):
            audit_denial(staff["id"], staff["role"], fn.__name__, "INVALID_REQUEST_422")
            error("INVALID_REQUEST_422", "命令参数无效", 422)

    return execute


def new_uuid() -> UUID:
    return uuid4()


def approval_no_value(prefix: str = "OVR") -> str:
    return f"{prefix}-{uuid4().hex[:16].upper()}"


__all__ = [
    "ACTIVE_ENCOUNTERS", "APPROVER_ROLES", "CLINICAL", "CONTROLLED_ROUTES", "CommandContext",
    "DEFAULT_TZ", "DomainError", "NURSES", "PHARMACISTS", "PHYSICIANS", "READ_ROLES",
    "RECALL_ROLES", "SHANGHAI", "approval_no_value", "assert_encounter_active", "audit_denial",
    "aware_time", "canonical_json", "cas_update", "command", "db_now", "decimal_value", "digest",
    "encounter_dto", "error", "expect_version", "fmt_time", "int_value", "jsonable",
    "local_parts", "lock_row", "new_uuid", "parse_hhmm", "patient_min", "require_care_relation",
    "require_read_access", "require_roles", "row_or_404", "same_id", "sha256_text", "staff_snapshot",
    "text_value", "today_shanghai", "utc_iso", "uuid_value",
]
