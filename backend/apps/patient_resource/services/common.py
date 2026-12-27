import hashlib
import hmac
import inspect
import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from functools import wraps
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.utils import timezone

from apps.kernel import facade as kernel

from ..models import CommandReceipt
from .privacy import (
    hash_value, reason_metadata, sanitize_event_payload, sanitize_snapshot,
)

SYSTEM = object()
STAFF_CLINICAL = {"outpatient_doc", "inpatient_doc", "nurse"}
STAFF_PHYSICIANS = {"outpatient_doc", "inpatient_doc"}
STAFF_ADMIN = {"sys_admin", "ops_director"}
STAFF_REGISTRATION = {"front_desk", *STAFF_ADMIN}


def error(code, message="请求不符合当前业务状态", status=None):
    if status is None:
        suffix = code.rsplit("_", 1)[-1]
        status = int(suffix) if suffix.isdigit() else 409
    raise kernel.DomainError(code, message, status)


def jsonable(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True, allow_nan=False))


def digest(value, *, purpose="command"):
    data = json.dumps(jsonable(value), sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(settings.SECRET_KEY.encode(), purpose.encode() + b"\0" + data, hashlib.sha256).hexdigest()


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def db_now():
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT clock_timestamp()")
            return cursor.fetchone()[0]
    return timezone.now()


def uuid_value(value):
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        error("INVALID_REQUEST_422", "标识格式无效")


def text_value(value, *, max_length=500, required=True):
    if not isinstance(value, str) or len(value) > max_length or (required and not value.strip()):
        error("INVALID_REQUEST_422", "文本字段无效")
    return value.strip()


def same_id(a, b):
    return a is not None and b is not None and str(a) == str(b)


def row(model, pk, **filters):
    obj = model.objects.filter(pk=uuid_value(pk), **filters).first()
    if obj is None:
        error("NOT_FOUND_404", "资源不存在")
    return obj


def lock(model, pk):
    return kernel.lock_rows(model, [uuid_value(pk)])[0]


def lock_many(model, ids, *, require_all=True):
    ids = sorted(set(ids))
    return kernel.lock_rows(model, ids, require_all=require_all) if ids else []


def expect(obj, expected_version, code="VERSION_STALE_409"):
    if expected_version is None:
        error("IF_MATCH_REQUIRED_428", "既有资源写命令需要 If-Match 强版本")
    if type(expected_version) is not int or expected_version < 0:
        error("INVALID_REQUEST_422", "If-Match 版本格式无效")
    if obj.version != expected_version:
        error(code, "资源版本已变化")


def change(obj, *, stale="VERSION_STALE_409", guards=None, **updates):
    version = obj.version
    updates.update(version=version + 1, updated_at=db_now())
    updated = type(obj).objects.filter(pk=obj.pk, version=version, **(guards or {})).update(**updates)
    if updated != 1:
        error(stale, "资源状态已变化")
    for name, value in updates.items():
        setattr(obj, name, value)
    return obj


def create_locked(model, **values):
    obj = model.objects.create(**values)
    return lock(model, obj.pk)


def public(obj, key, *fields, **extra):
    return jsonable({key: obj.pk, **{name: getattr(obj, name) for name in fields}, **extra})


def validate_department(code):
    if not kernel.is_valid_department_code(code):
        error("DEPARTMENT_INVALID_422", "科室无效")


def staff_snapshot(actor):
    actor_id = actor.get("id") if isinstance(actor, dict) else getattr(actor, "pk", actor)
    try:
        actor_id = UUID(str(actor_id))
    except (TypeError, ValueError, AttributeError):
        error("AUTH_REQUIRED_401", "需要有效身份")
    snapshot = kernel.get_staff_identity_snapshot(actor_id, include_department_code=True)
    if not snapshot or not snapshot["is_active"]:
        error("AUTH_REQUIRED_401", "需要有效身份")
    return snapshot


def assert_department(ctx, department_code, roles, *, global_roles=("sys_admin", "ops_director")):
    if ctx.system:
        return
    if not ctx.staff or ctx.staff["role"] not in roles:
        error("FORBIDDEN_403", "角色无权执行此操作")
    if ctx.staff["role"] in global_roles:
        if department_code:
            validate_department(department_code)
        return
    if not department_code or ctx.staff["department_code"] != department_code:
        error("FORBIDDEN_403", "科室范围不匹配")
    validate_department(department_code)


def require_system(ctx):
    if not ctx.system:
        error("FORBIDDEN_403", "仅受信系统任务可执行此操作")


def validate_attending_id(attending_id, department_code):
    snapshot = kernel.get_staff_identity_snapshot(attending_id, include_department_code=True)
    if (
        not snapshot or not snapshot["is_active"] or snapshot["role"] not in STAFF_PHYSICIANS
        or snapshot["department_code"] != department_code
    ):
        error("ATTENDING_INVALID_422", "主治医师资格或科室无效")
    return snapshot


def assert_relationship(ctx, encounter, roles=STAFF_CLINICAL, *, allow_unassigned=False):
    global_roles = ("sys_admin", "ops_director")
    if "front_desk" in roles:
        global_roles = (*global_roles, "front_desk")
    assert_department(ctx, encounter.department_code, roles, global_roles=global_roles)
    if (ctx.system or ctx.staff["role"] in STAFF_ADMIN or ctx.staff["role"] == "nurse"
            or (ctx.staff["role"] == "front_desk" and "front_desk" in roles)):
        return
    if not same_id(encounter.attending_id, ctx.actor_id) and (encounter.attending_id or not allow_unassigned):
        error("FORBIDDEN_403", "缺少就诊诊疗关系")


@dataclass
class CommandContext:
    key: str
    actor_id: UUID | None = None
    staff: dict | None = None
    identity: object | None = None
    system: bool = False
    events: list = field(default_factory=list)
    stream: tuple = ()
    before: dict = field(default_factory=dict)
    after: dict = field(default_factory=dict)
    before_hash: str = ""
    after_hash: str = ""
    reason_code: str = ""
    reason_hash: str = ""
    failure: tuple = ()

    def emit(self, stream_type, stream_id, event_type, **payload):
        if not self.stream:
            self.stream = (stream_type, str(stream_id))
        self.events.append(kernel.NewEvent(event_type, sanitize_event_payload(payload)))

    def set_before(self, value):
        self.before = sanitize_snapshot(value)
        self.before_hash = hash_value(self.before, purpose="audit-before")
        return self.before

    def set_after(self, value):
        self.after = sanitize_snapshot(value)
        self.after_hash = hash_value(self.after, purpose="audit-after")
        return self.after

    def set_reason(self, reason="", reason_code=""):
        self.reason_code, self.reason_hash = reason_metadata(reason, reason_code)
        return self.reason_code

    @property
    def audit_id(self):
        if self.actor_id:
            return str(self.actor_id)
        return self.identity.audit_id if self.identity else "patient_resource.worker"

    @property
    def role(self):
        return self.staff["role"] if self.staff else ("self_service" if self.identity else "system")

    def commit(self, action):
        if not self.events:
            return
        stream_type, stream_id = self.stream
        kernel.commit_domain_events(
            kernel.ActorRef(id=self.audit_id, role=self.role),
            kernel.CommitEventsCmd(
                idempotency_key=f"patient-resource:{self.key}", stream_type=stream_type, stream_id=stream_id,
                events=self.events,
                outbox=[kernel.OutboxIntent(event.event_type, event.payload) for event in self.events],
            ),
        )
        detail = {
            "events": [sanitize_event_payload(event.payload) for event in self.events],
            "before": self.before,
            "after": self.after,
            "before_hash": self.before_hash,
            "after_hash": self.after_hash,
        }
        if self.reason_code:
            detail["reason_code"] = self.reason_code
        if self.reason_hash:
            detail["reason_hash"] = self.reason_hash
        kernel.record_audit(actor_id=self.audit_id, actor_role=self.role, action=action,
                            resource_type=stream_type, resource_id=stream_id, detail=detail)


def make_context(actor, key=""):
    from .identity_tokens import VerifiedIdentity

    if actor is SYSTEM:
        return CommandContext(key=key, system=True)
    if isinstance(actor, VerifiedIdentity):
        return CommandContext(key=key, identity=actor)
    staff = staff_snapshot(actor)
    return CommandContext(key=key, actor_id=staff["id"], staff=staff)


def database_conflict(exc):
    cause = exc.__cause__
    sqlstate = getattr(cause, "sqlstate", None)
    constraint = getattr(getattr(cause, "diag", None), "constraint_name", None)
    return sqlstate, constraint or str(cause or exc)


def retryable(exc):
    code, detail = database_conflict(exc)
    return code in {"23505", "40001", "40P01", "55P03"} or (
        connection.vendor == "sqlite" and "locked" in detail.lower()
    )


def command(fn):
    signature = inspect.signature(fn)

    @wraps(fn)
    def execute(*args, actor=None, idempotency_key="", **kwargs):
        try:
            bound = signature.bind(None, *args, **kwargs)
        except TypeError:
            error("INVALID_REQUEST_422", "命令参数无效")
        bound.apply_defaults()
        key = text_value(idempotency_key, max_length=128) if idempotency_key else ""
        if not key:
            error("IDEMPOTENCY_KEY_REQUIRED_422", "写命令需要 Idempotency-Key")
        for name, value in bound.arguments.items():
            if name.endswith("_id"):
                if value is None or (isinstance(value, str) and not value.strip()):
                    bound.arguments[name] = None
                else:
                    bound.arguments[name] = uuid_value(value)
        ctx = make_context(actor)
        ctx.key = digest([ctx.audit_id, key], purpose="receipt")
        params = {name: value for name, value in bound.arguments.items() if name != "ctx"}
        request_hash = digest([fn.__name__, params])
        for attempt in range(3):
            ctx.events.clear()
            ctx.stream, ctx.failure = (), ()
            ctx.before, ctx.after = {}, {}
            ctx.before_hash = ctx.after_hash = ctx.reason_code = ctx.reason_hash = ""
            try:
                with transaction.atomic():
                    if ctx.staff:
                        kernel.lock_staff_identity(ctx.actor_id)
                        ctx.staff = staff_snapshot(ctx.actor_id)
                    receipt, created = CommandReceipt.objects.get_or_create(
                        key=ctx.key, defaults={"request_hash": request_hash},
                    )
                    if not created:
                        if not hmac.compare_digest(receipt.request_hash, request_hash):
                            error("IDEMPOTENCY_MISMATCH_409", "幂等键已用于其他请求")
                        result = receipt.result
                    else:
                        bound.arguments["ctx"] = ctx
                        result = jsonable(fn(*bound.args, **bound.kwargs))
                        ctx.commit(fn.__name__)
                        stored = dict(result)
                        for secret in ("hold_token", "lease_token"):
                            stored.pop(secret, None)
                        if ctx.failure:
                            stored = {"error": list(ctx.failure)}
                        receipt.result = stored
                        receipt.save(update_fields=["result"])
                if ctx.failure or "error" in result:
                    error(*(ctx.failure or result["error"]))
                return result
            except kernel.DomainError as exc:
                if not ctx.failure:
                    audit_denial(ctx, fn.__name__, exc.code)
                raise
            except (ValidationError, TypeError, ValueError, OverflowError):
                error("INVALID_REQUEST_422", "命令参数无效")
            except DatabaseError as exc:
                if attempt < 2 and retryable(exc):
                    time.sleep(0.015 * (2 ** attempt))
                    continue
                if isinstance(exc, IntegrityError) or retryable(exc):
                    audit_denial(ctx, fn.__name__, "RESOURCE_CONFLICT_409")
                    error("RESOURCE_CONFLICT_409", "资源约束冲突")
                raise
    return execute


def audit_denial(ctx, action, code):
    with transaction.atomic():
        kernel.record_audit(actor_id=ctx.audit_id, actor_role=ctx.role, action=action,
                            resource_type="patient_resource", result="DENIED", detail={"code": code})


def worker_key(action, obj):
    return f"{action}:{obj.pk}:{obj.version}"


def lock_batch_skip_locked(queryset, limit):
    """PG 下以 SKIP LOCKED 批量取行，SQLite 退化为普通批读取。"""
    qs = queryset.select_for_update(skip_locked=True) if connection.vendor == "postgresql" else queryset
    return list(qs.order_by("pk")[:limit])


def new_reference():
    return uuid4().hex


def aware_datetime(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            value = None
    if not isinstance(value, datetime) or timezone.is_naive(value):
        error("INVALID_REQUEST_422", "需要带时区的时间")
    return value
