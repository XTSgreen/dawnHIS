"""双时态事件提交、流版本控制、Outbox 与幂等回执。"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Sequence

from django.db import transaction
from django.utils import timezone

from apps.kernel.locking import LockLevel, lock_rows, service_scope
from apps.kernel.middleware import get_request_id
from apps.kernel.models import (
    CommandReceipt,
    EventLog,
    OutboxEvent,
    StateBT,
    StreamHead,
)
from apps.kernel.bitemporal import apply_state_update, query_state_at, utc
from apps.kernel.services.audit import canonical_json, ensure_audit_head, record_audit
from dawn_his.exceptions import DomainError

@dataclass
class ActorRef:
    id: str = ""
    name: str = ""
    role: str = "system"

@dataclass
class NewEvent:
    event_type: str
    payload: dict[str, Any]
    valid_at: datetime | None = None
    causation_id: str | None = None
    correlation_id: str = ""

    def __post_init__(self) -> None:
        if self.valid_at is None:
            self.valid_at = timezone.now()
        if not isinstance(self.payload, dict):
            raise DomainError("EVENT_SCHEMA_INVALID", "事件 payload 必须为 object", 422)

@dataclass
class StateUpdate:
    entity_type: str
    entity_id: str
    state: dict[str, Any] | None = None
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    valid_at: datetime | None = None
    state_json: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.state_json is None and self.state is not None:
            self.state_json = self.state
        if self.state is None and self.state_json is not None:
            self.state = self.state_json
        if self.state_json is None:
            self.state_json = {}
            self.state = self.state_json
        if self.valid_from is None:
            self.valid_from = self.valid_at
        if not isinstance(self.state_json, dict):
            raise DomainError("EVENT_SCHEMA_INVALID", "state_json 必须为 object", 422)

@dataclass
class OutboxIntent:
    topic: str
    payload: dict[str, Any]
    aggregate_type: str = ""
    aggregate_id: str = ""
    idempotency_key: str = ""

@dataclass
class CommitEventsCmd:
    idempotency_key: str
    stream_type: str
    stream_id: str
    events: list[NewEvent] = field(default_factory=list)
    expected_version: int | None = None
    state_updates: list[StateUpdate] = field(default_factory=list)
    outbox: list[OutboxIntent] = field(default_factory=list)
    correlation_id: str = ""
    recorded_at: datetime | None = None

@dataclass
class CommitResult:
    batch_id: str
    stream_id: str
    committed_seq: list[int]
    new_version: int
    event_ids: list[str]
    outbox_ids: list[str]
    audit_seq: int
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

def normalize_actor_ref(actor: Any) -> ActorRef:
    if actor is None:
        return ActorRef(id="system", name="system", role="system")
    if isinstance(actor, ActorRef):
        return actor
    if isinstance(actor, str):
        return ActorRef(id=actor, name=actor, role="system")
    if isinstance(actor, dict):
        return ActorRef(
            id=str(actor.get("id") or ""),
            name=str(actor.get("name") or actor.get("username") or ""),
            role=str(actor.get("role") or "system"),
        )
    return ActorRef(
        id=str(getattr(actor, "id", "") or ""),
        name=str(getattr(actor, "username", "") or getattr(actor, "display_name", "")),
        role=str(getattr(actor, "role", "") or "system"),
    )

def _request_hash(cmd: CommitEventsCmd, recorded_at: datetime) -> str:
    events = []
    for event in cmd.events:
        events.append(
            {
                "event_type": event.event_type,
                "payload": event.payload,
                "valid_at": utc(event.valid_at).isoformat(),
                "causation_id": (
                    str(event.causation_id) if event.causation_id else None
                ),
                "correlation_id": event.correlation_id,
            }
        )
    states = [
        {
            "entity_type": su.entity_type,
            "entity_id": str(su.entity_id),
            "valid_from": utc(su.valid_from or recorded_at).isoformat(),
            "valid_to": utc(su.valid_to).isoformat() if su.valid_to else None,
            "state_json": su.state_json,
        }
        for su in cmd.state_updates
    ]
    outbox = [
        {
            "topic": item.topic,
            "payload": item.payload,
            "aggregate_type": item.aggregate_type,
            "aggregate_id": str(item.aggregate_id),
            "idempotency_key": item.idempotency_key,
        }
        for item in cmd.outbox
    ]
    material = {
        "stream_type": cmd.stream_type,
        "stream_id": cmd.stream_id,
        "expected_version": cmd.expected_version,
        "recorded_at": recorded_at.isoformat(),
        "events": events,
        "state_updates": states,
        "outbox": outbox,
    }
    return hashlib.sha256(canonical_json(material).encode("utf-8")).hexdigest()

def _tag_request(payload):
    rid = get_request_id()
    if not rid or not isinstance(payload, dict) or payload.get("request_id") or payload.get("correlation_id"):
        return payload
    return {**payload, "request_id": rid, "correlation_id": rid}


def _ensure_stream_head(stream_type: str, stream_id: str) -> StreamHead:
    head, _created = StreamHead.objects.get_or_create(
        stream_type=stream_type,
        stream_id=stream_id,
        defaults={"last_seq": 0, "version": 0},
    )
    return head

def _post_commit_notify(stream_id: str, seqs: list[int]) -> None:
    from django.db import connection

    def _notify():
        if connection.vendor != "postgresql" or not seqs:
            return
        try:
            with connection.cursor() as cursor:
                for seq in seqs:
                    payload = canonical_json({"stream_id": stream_id, "seq": seq})
                    cursor.execute(
                        "SELECT pg_notify('dawn_his_events', %s)", [payload]
                    )
        except Exception:
            pass

    transaction.on_commit(_notify, using=connection.alias)

def _coerce_cmd(cmd: Any) -> Any:
    if not isinstance(cmd, dict):
        return cmd
    events = [
        item if isinstance(item, NewEvent) else NewEvent(**item)
        for item in cmd.get("events", [])
    ]
    states = [
        item if isinstance(item, StateUpdate) else StateUpdate(**item)
        for item in cmd.get("state_updates", [])
    ]
    outbox = [
        item if isinstance(item, OutboxIntent) else OutboxIntent(**item)
        for item in cmd.get("outbox", [])
    ]
    return CommitEventsCmd(
        idempotency_key=str(cmd.get("idempotency_key", "")),
        stream_type=cmd.get("stream_type", ""),
        stream_id=cmd.get("stream_id", ""),
        events=events,
        expected_version=cmd.get("expected_version"),
        state_updates=states,
        outbox=outbox,
        correlation_id=cmd.get("correlation_id", ""),
        recorded_at=cmd.get("recorded_at"),
    )

@service_scope
def commit_domain_events(actor: Any, cmd: CommitEventsCmd) -> CommitResult:
    """同事务提交 EventLog + StateBT + OutboxEvent + AuditLog，并支持幂等回执。"""
    cmd = _coerce_cmd(cmd)
    if cmd is None:
        raise DomainError("EVENT_EMPTY", "缺少事件命令", 422)
    if not cmd.events:
        raise DomainError("EVENT_EMPTY", "事件列表不能为空", 422)
    if len(cmd.events) > 100:
        raise DomainError("EVENT_SCHEMA_INVALID", "单命令事件数不得超过 100", 422)
    if not str(cmd.stream_type or "").strip() or not str(cmd.stream_id or "").strip():
        raise DomainError("EVENT_STREAM_MISMATCH", "stream_type/stream_id 不能为空", 422)
    for event in cmd.events:
        if not str(event.event_type or "").strip():
            raise DomainError("EVENT_SCHEMA_INVALID", "event_type 不能为空", 422)
        if not isinstance(event.payload, dict):
            raise DomainError("EVENT_SCHEMA_INVALID", "payload 必须为 object", 422)

    actor_ref = normalize_actor_ref(actor)
    recorded_at = utc(cmd.recorded_at)
    request_hash = _request_hash(cmd, recorded_at)
    idem_key = str(cmd.idempotency_key or "").strip()

    with transaction.atomic():
        if idem_key:
            existing = CommandReceipt.objects.filter(idempotency_key=idem_key).first()
            if existing is not None:
                if existing.request_hash != request_hash:
                    raise DomainError(
                        "IDEMPOTENCY_CONFLICT",
                        "幂等键已被不同请求摘要占用",
                        409,
                    )
                stored = dict(existing.response_json or {})
                stored["replayed"] = True
                return CommitResult(**stored)
            scope_value = f"{actor_ref.id}:{cmd.stream_id}"
            if len(scope_value) > 64:
                scope_value = hashlib.sha256(scope_value.encode("utf-8")).hexdigest()
            receipt = CommandReceipt.objects.create(
                idempotency_key=idem_key,
                scope=scope_value,
                request_hash=request_hash,
                resource_type="stream",
                resource_id=str(cmd.stream_id),
                response_json={},
            )
        else:
            receipt = None

        business_head = _ensure_stream_head(cmd.stream_type, cmd.stream_id)
        audit_head = ensure_audit_head("DEFAULT")
        entity_heads: dict[tuple[str, str], StreamHead] = {}
        for su in cmd.state_updates:
            entity_key = (str(su.entity_type), str(su.entity_id))
            if entity_key not in entity_heads:
                entity_heads[entity_key] = _ensure_stream_head(*entity_key)
        head_pks = {business_head.pk, audit_head.pk}
        head_pks.update(head.pk for head in entity_heads.values())
        lock_pks = sorted(head_pks, key=lambda v: str(v))
        locked_rows = lock_rows(StreamHead, lock_pks, level=LockLevel.L12)
        locked_by_pk = {row.pk: row for row in locked_rows}
        head = locked_by_pk.get(business_head.pk) or business_head
        locked_audit_head = locked_by_pk.get(audit_head.pk) or audit_head

        current_version = int(head.last_seq)
        if cmd.expected_version is not None and int(cmd.expected_version) != current_version:
            if current_version == 0 and int(cmd.expected_version) != 0:
                raise DomainError("STREAM_NOT_FOUND", "事件流不存在", 404)
            raise DomainError(
                "VERSION_CONFLICT",
                f"期望版本 {cmd.expected_version} 与实际 {current_version} 不一致",
                409,
                {"expected": cmd.expected_version, "actual": current_version},
            )

        if int(locked_audit_head.version or 0) < 0:  # pragma: no cover
            locked_audit_head.version = 0

        committed_seq: list[int] = []
        event_ids: list[str] = []
        base_seq = current_version
        for idx, event in enumerate(cmd.events, start=1):
            seq = base_seq + idx
            event_row = EventLog.objects.create(
                stream_type=cmd.stream_type,
                stream_id=str(cmd.stream_id),
                seq=seq,
                event_type=str(event.event_type),
                valid_at=utc(event.valid_at),
                recorded_at=recorded_at,
                actor_id=actor_ref.id,
                idempotency_key=idem_key,
                payload_json=event.payload,
            )
            committed_seq.append(seq)
            event_ids.append(str(event_row.id))

        head.last_seq = base_seq + len(cmd.events)
        head.version = int(head.version or 0) + 1
        head.updated_at = timezone.now()
        head.save(update_fields=["last_seq", "version", "updated_at"])

        fallback_valid_at = utc(cmd.events[0].valid_at)
        for su in cmd.state_updates:
            apply_state_update(su, recorded_at, fallback_valid_at)

        outbox_ids: list[str] = []
        for intent in cmd.outbox:
            outbox_row = OutboxEvent.objects.create(
                topic=str(intent.topic),
                aggregate_type=str(intent.aggregate_type or cmd.stream_type),
                aggregate_id=str(intent.aggregate_id or cmd.stream_id),
                payload_json=_tag_request(intent.payload) if isinstance(intent.payload, dict) else {},
                status=OutboxEvent.STATUS_PENDING,
                retry_count=0,
                available_at=timezone.now(),
            )
            outbox_ids.append(str(outbox_row.id))

        audit_receipt = record_audit(
            actor_id=actor_ref.id,
            actor_name=actor_ref.name,
            actor_role=actor_ref.role,
            action="EVENT_COMMIT",
            resource_type="stream",
            resource_id=str(cmd.stream_id),
            detail={
                "stream_type": cmd.stream_type,
                "committed_seq": committed_seq,
                "event_count": len(cmd.events),
            },
        )

        result = CommitResult(
            batch_id=str(receipt.id) if receipt else str(business_head.id),
            stream_id=str(cmd.stream_id),
            committed_seq=committed_seq,
            new_version=int(head.last_seq),
            event_ids=event_ids,
            outbox_ids=outbox_ids,
            audit_seq=audit_receipt.seq,
            replayed=False,
        )
        if receipt is not None:
            receipt.resource_id = str(cmd.stream_id)
            receipt.response_json = result.to_dict()
            receipt.save(update_fields=["resource_id", "response_json"])

        _post_commit_notify(str(cmd.stream_id), committed_seq)
        return result

def append_event_batch(
    actor: Any, cmds: Sequence[CommitEventsCmd]
) -> list[CommitResult]:
    results = []
    with transaction.atomic():
        for cmd in cmds:
            results.append(commit_domain_events(actor, cmd))
    return results

def load_stream(
    stream_id: str, *, after_seq: int = 0, limit: int = 200
) -> dict[str, Any]:
    qs = EventLog.objects.filter(stream_id=str(stream_id), seq__gt=int(after_seq))
    rows = list(qs.order_by("seq")[: max(0, int(limit))])
    return {
        "stream_id": str(stream_id),
        "events": [
            {
                "event_id": str(row.id),
                "stream_type": row.stream_type,
                "stream_id": row.stream_id,
                "seq": row.seq,
                "event_type": row.event_type,
                "valid_at": row.valid_at.isoformat(),
                "recorded_at": row.recorded_at.isoformat(),
                "actor_id": row.actor_id,
                "payload_json": row.payload_json,
            }
            for row in rows
        ],
        "next_after_seq": rows[-1].seq if rows else int(after_seq),
        "has_more": len(rows) == max(0, int(limit)) and bool(rows),
    }

def resolve_stream_version(stream_id: str, at_recorded_at: datetime) -> int:
    count = EventLog.objects.filter(
        stream_id=str(stream_id), recorded_at__lte=utc(at_recorded_at)
    ).count()
    return int(count)

@service_scope
def next_atomic_seq(key: Any, *, stream_type: str = "ATOMIC") -> int:
    """基于 StreamHead 行锁的原子递增序号（同事务串行化）。"""
    if isinstance(key, (tuple, list)) and len(key) >= 2:
        stream_type = str(key[0])
        stream_id = str(key[1])
    else:
        stream_id = str(key)
    with transaction.atomic():
        head = _ensure_stream_head(stream_type, stream_id)
        locked = lock_rows(StreamHead, [head.pk], level=LockLevel.L12)[0]
        seq = int(locked.last_seq) + 1
        locked.last_seq = seq
        locked.version = int(locked.version or 0) + 1
        locked.updated_at = timezone.now()
        locked.save(update_fields=["last_seq", "version", "updated_at"])
        return seq

@service_scope
def enqueue_outbox(topic: str, payload: dict[str, Any], *, idempotency_key: str = "") -> str:
    if not isinstance(payload, dict):
        raise DomainError("EVENT_SCHEMA_INVALID", "payload 必须为 object", 422)
    row = OutboxEvent.objects.create(
        topic=str(topic),
        aggregate_type="outbox",
        aggregate_id=str(idempotency_key or topic),
        payload_json=_tag_request(payload),
        status=OutboxEvent.STATUS_PENDING,
        retry_count=0,
        available_at=timezone.now(),
    )
    return str(row.id)
