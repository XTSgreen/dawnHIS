"""模块 04 命令运行时：幂等回执、事件/审计上下文与系统事件。"""

from __future__ import annotations

import hmac
import inspect
from dataclasses import dataclass, field
from functools import wraps
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import DatabaseError, IntegrityError, transaction

from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from .common import (
    digest, error, hash_value, jsonable, reason_meta, sanitize_payload, sha256_hex,
    staff_snapshot, text_value, uuid_value,
)


@dataclass
class CommandContext:
    key: str
    actor_id: UUID
    staff: dict
    role: str
    events: list = field(default_factory=list)
    stream: tuple = ()
    before: dict = field(default_factory=dict)
    after: dict = field(default_factory=dict)
    before_hash: str = ""
    after_hash: str = ""
    reason_code: str = ""
    reason_hash: str = ""

    @property
    def audit_id(self) -> str:
        return str(self.actor_id)

    def emit(self, stream_type: str, stream_id, event_type: str, **payload):
        if not self.stream:
            self.stream = (stream_type, str(stream_id))
        self.events.append(kernel.NewEvent(event_type, sanitize_payload(payload)))

    def set_before(self, value):
        self.before = sanitize_payload(value)
        self.before_hash = hash_value(self.before, purpose="emr-before")
        return self.before

    def set_after(self, value):
        self.after = sanitize_payload(value)
        self.after_hash = hash_value(self.after, purpose="emr-after")
        return self.after

    def set_reason(self, reason="", reason_code=""):
        self.reason_code, self.reason_hash = reason_meta(reason, reason_code)
        return self.reason_code

    def commit(self, action: str, *, resource_type: str | None = None,
               resource_id: str | None = None, extra_detail: dict | None = None):
        stream_type, stream_id = self.stream if self.stream else ("emr", str(self.actor_id))
        if self.events:
            kernel.commit_domain_events(
                kernel.ActorRef(id=self.audit_id, role=self.role),
                kernel.CommitEventsCmd(
                    idempotency_key=f"emr:{self.key}",
                    stream_type=stream_type,
                    stream_id=stream_id,
                    events=self.events,
                    outbox=[
                        kernel.OutboxIntent(
                            event.event_type, event.payload, aggregate_type=stream_type,
                            aggregate_id=stream_id, idempotency_key=event.event_type,
                        )
                        for event in self.events
                    ],
                ),
            )
        detail = {
            "events": [sanitize_payload(event.payload) for event in self.events],
            "before": self.before,
            "after": self.after,
            "before_hash": self.before_hash,
            "after_hash": self.after_hash,
        }
        if self.reason_code:
            detail["reason_code"] = self.reason_code
        if self.reason_hash:
            detail["reason_hash"] = self.reason_hash
        if extra_detail:
            detail.update(sanitize_payload(extra_detail))
        kernel.record_audit(
            actor_id=self.audit_id,
            actor_role=self.role,
            action=action,
            resource_type=resource_type or stream_type,
            resource_id=str(resource_id if resource_id is not None else stream_id),
            detail=detail,
        )


def audit_denial(actor_id, role, action: str, code: str, resource_type="emr"):
    try:
        with transaction.atomic():
            kernel.record_audit(
                actor_id=str(actor_id or "anonymous"), actor_role=str(role or ""),
                action=action, resource_type=resource_type, result="DENIED",
                detail={"code": code},
            )
    except Exception:
        pass


def record_system_event(stream_type: str, stream_id, event_type: str, payload: dict,
                        *, action: str, detail: dict | None = None):
    sanitized = sanitize_payload(payload)
    actor_ref = kernel.ActorRef(id="system", name="system", role="system")
    key = f"emr:sys:{event_type}:{stream_id}:{sha256_hex(sanitized)[:16]}"
    kernel.commit_domain_events(
        actor_ref,
        kernel.CommitEventsCmd(
            idempotency_key=key,
            stream_type=stream_type,
            stream_id=str(stream_id),
            events=[kernel.NewEvent(event_type, sanitized)],
            outbox=[kernel.OutboxIntent(
                event_type, sanitized, aggregate_type=stream_type,
                aggregate_id=str(stream_id), idempotency_key=event_type,
            )],
        ),
    )
    kernel.record_audit(
        actor_id="system", actor_role="system", action=action,
        resource_type=stream_type, resource_id=str(stream_id),
        detail=sanitize_payload(detail or {"event": event_type}),
    )


def command(fn):
    signature = inspect.signature(fn)

    @wraps(fn)
    def execute(*args, actor=None, idempotency_key: str = "", **kwargs):
        try:
            bound = signature.bind(None, *args, **kwargs)
        except TypeError:
            error("INVALID_REQUEST_422", "命令参数无效", 422)
        bound.apply_defaults()
        key = text_value(idempotency_key, max_length=128, field="幂等键") if idempotency_key else ""
        if not key:
            error("IDEMPOTENCY_KEY_REQUIRED_422", "写命令需要 Idempotency-Key", 422)
        staff = staff_snapshot(actor)
        receipt_key = digest([str(staff["id"]), key], purpose="emr-receipt")
        params = {name: value for name, value in bound.arguments.items() if name != "ctx"}
        request_hash = digest([fn.__name__, params], purpose="emr-request")
        for name, value in list(bound.arguments.items()):
            if name.endswith("_id") and value is not None and not isinstance(value, (list, dict)):
                bound.arguments[name] = uuid_value(value)
        try:
            with transaction.atomic():
                kernel.lock_staff_identity(staff["id"])
                current = staff_snapshot(staff["id"])
                receipt, created = kernel_receipt_get_or_create(receipt_key, request_hash)
                if not created:
                    if not hmac.compare_digest(receipt.request_hash, request_hash):
                        error("IDEMPOTENCY_MISMATCH_409", "幂等键已用于其他请求", 409)
                    return receipt.result
                ctx = CommandContext(
                    key=receipt_key, actor_id=current["id"], staff=current, role=current["role"],
                )
                bound.arguments["ctx"] = ctx
                result = jsonable(fn(*bound.args, **bound.kwargs))
                receipt.result = result
                receipt.save(update_fields=["result"])
            return result
        except DomainError as exc:
            audit_denial(staff["id"], staff["role"], fn.__name__, exc.code)
            raise
        except IntegrityError:
            audit_denial(staff["id"], staff["role"], fn.__name__, "RESOURCE_CONFLICT_409")
            error("RESOURCE_CONFLICT_409", "资源约束冲突", 409)
        except DatabaseError as exc:
            text = str(exc).lower()
            if "unique" in text or "duplicate" in text or "constraint" in text or "immutable" in text:
                audit_denial(staff["id"], staff["role"], fn.__name__, "RESOURCE_CONFLICT_409")
                error("RESOURCE_CONFLICT_409", "资源约束冲突", 409)
            raise
        except (ValidationError, TypeError, ValueError, OverflowError):
            audit_denial(staff["id"], staff["role"], fn.__name__, "INVALID_REQUEST_422")
            error("INVALID_REQUEST_422", "命令参数无效", 422)

    return execute


def kernel_receipt_get_or_create(key: str, request_hash: str):
    from ..models import EMRCommandReceipt

    return EMRCommandReceipt.objects.get_or_create(
        key=key, defaults={"request_hash": request_hash, "result": {}},
    )
