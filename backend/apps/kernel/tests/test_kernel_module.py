"""核心内核与安全自动化测试（锁序/双时态/审计链/破窗/十角色/清理）。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.db import connection, transaction

from apps.kernel import facade
from apps.kernel.locking import (
    LOCK_TABLE_ORDER,
    LockLevel,
    LockOrderViolationError,
    lock_rows,
)
from apps.kernel.models import (
    AuditLog,
    CommandReceipt,
    EventLog,
    OutboxEvent,
    StaffUser,
    StateBT,
    StreamHead,
)
from apps.kernel.services.audit import record_audit, verify_audit_chain
from apps.kernel.services.break_glass import (
    assert_break_glass_read,
    create_break_glass,
    expire_break_glass,
    has_active_break_glass,
)
from apps.kernel.services.events import (
    CommitEventsCmd,
    NewEvent,
    StateUpdate,
    commit_domain_events,
    next_atomic_seq,
)
from dawn_his.exceptions import DomainError

STRONG = "Prod#Admin2026x"
UTC = dt_timezone.utc


def make_user(username, role="sys_admin", *, password=STRONG, **extra):
    if role in {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"} and "license_no" not in extra:
        extra["license_no"] = "LIC-2026-0001"
    return StaffUser.objects.create_user(
        username=username,
        password=password,
        staff_no=f"EMP-{username}",
        role=role,
        display_name=extra.pop("display_name", username),
        **extra,
    )


@pytest.mark.django_db(transaction=True)
def test_lock_order_guard_rules():
    user = make_user("lock_admin")
    stream1 = StreamHead.objects.create(stream_type="T", stream_id="s1")
    stream2 = StreamHead.objects.create(stream_type="T", stream_id="s2")
    audit = AuditLog.objects.create(
        chain_id="X", seq=1, prev_hash="GENESIS", entry_hash="a" * 64, action="X"
    )
    receipt = CommandReceipt.objects.create(
        idempotency_key="r1", request_hash="h", response_json={}
    )
    assert "emr.consultinvite" in LOCK_TABLE_ORDER[LockLevel.L5]
    assert "orders_med.drugrecallorder" in LOCK_TABLE_ORDER[LockLevel.L9]

    with pytest.raises(DomainError) as exc:
        lock_rows(StaffUser, [user.pk], level=LockLevel.L0)
    assert exc.value.code == "transaction_required" and exc.value.status_code == 500

    with transaction.atomic():
        assert lock_rows(StaffUser, [user.pk], level=LockLevel.L0)
        locked = lock_rows(
            StreamHead, [stream2.pk, stream1.pk], level=LockLevel.L12
        )
        assert [row.pk for row in locked] == sorted([stream1.pk, stream2.pk])

    with pytest.raises(LockOrderViolationError) as exc:
        with transaction.atomic():
            lock_rows(StreamHead, [stream1.pk], level=LockLevel.L12)
            lock_rows(StaffUser, [user.pk], level=LockLevel.L0)
    assert exc.value.code == "lock_order_violation"

    with pytest.raises(LockOrderViolationError) as exc:
        with transaction.atomic():
            lock_rows(AuditLog, [audit.pk], level=LockLevel.L12)
            lock_rows(StreamHead, [stream1.pk], level=LockLevel.L12)
    assert exc.value.code == "lock_order_violation"

    heads = sorted(
        [stream1, stream2, StreamHead.objects.create(stream_type="T", stream_id="s3")],
        key=lambda h: h.pk,
    )
    with pytest.raises(LockOrderViolationError) as exc:
        with transaction.atomic():
            lock_rows(StreamHead, [heads[-1].pk], level=LockLevel.L12)
            lock_rows(StreamHead, [heads[0].pk], level=LockLevel.L12)
    assert exc.value.code == "lock_order_violation"

    with pytest.raises(LockOrderViolationError) as exc:
        with transaction.atomic():
            lock_rows(CommandReceipt, [receipt.pk], level=LockLevel.L12)
    assert exc.value.code == "unregistered_lock_table"

    users = [make_user(f"sort_{i}") for i in range(3)]
    with transaction.atomic():
        rows = lock_rows(
            StaffUser, [u.pk for u in reversed(users)], level=LockLevel.L0
        )
        assert [r.pk for r in rows] == sorted(u.pk for u in users)


@pytest.mark.django_db(transaction=True)
def test_bitemporal_events_and_immutability():
    actor = make_user("event_actor")
    base = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)
    rec1 = datetime(2026, 1, 1, 10, 0, tzinfo=UTC)
    rec2 = datetime(2026, 1, 1, 11, 0, tzinfo=UTC)
    cmd1 = CommitEventsCmd(
        idempotency_key="evt-1",
        stream_type="encounter",
        stream_id="E1",
        events=[NewEvent("Admitted", {"loc": "A"}, valid_at=base)],
        state_updates=[
            StateUpdate(
                entity_type="encounter",
                entity_id="E1",
                state_json={"loc": "A"},
                valid_from=base,
            )
        ],
        outbox=[facade.OutboxIntent("encounter.changed", {"id": "E1"})],
        recorded_at=rec1,
    )
    result1 = commit_domain_events(actor, cmd1)
    assert result1.committed_seq == [1] and result1.new_version == 1
    assert len(result1.event_ids) == 1 and len(result1.outbox_ids) == 1
    assert OutboxEvent.objects.get(pk=result1.outbox_ids[0]).status == "PENDING"
    assert EventLog.objects.filter(stream_id="E1").count() == 1

    replay = commit_domain_events(actor, cmd1)
    assert replay.replayed is True and replay.committed_seq == [1]
    assert EventLog.objects.filter(stream_id="E1").count() == 1
    conflict = CommitEventsCmd(
        idempotency_key="evt-1",
        stream_type="encounter",
        stream_id="E1",
        events=[NewEvent("Admitted", {"loc": "Z"}, valid_at=base)],
        recorded_at=rec1,
    )
    with pytest.raises(DomainError) as exc:
        commit_domain_events(actor, conflict)
    assert exc.value.code == "IDEMPOTENCY_CONFLICT" and exc.value.status_code == 409

    cmd2 = CommitEventsCmd(
        idempotency_key="evt-2",
        stream_type="encounter",
        stream_id="E1",
        expected_version=1,
        events=[NewEvent("Corrected", {"loc": "B"}, valid_at=base + timedelta(hours=1))],
        state_updates=[
            StateUpdate(
                entity_type="encounter",
                entity_id="E1",
                state_json={"loc": "B"},
                valid_from=base + timedelta(hours=1),
                valid_to=base + timedelta(hours=2),
            )
        ],
        recorded_at=rec2,
    )
    result2 = commit_domain_events(actor, cmd2)
    assert result2.committed_seq == [2] and result2.new_version == 2

    def loc(valid_minutes, as_of):
        snapshot = facade.state_as_of(
            "encounter",
            "E1",
            base + timedelta(minutes=valid_minutes),
            as_of,
        )
        return snapshot.state_json["loc"] if snapshot else None

    assert loc(30, rec1 + timedelta(minutes=1)) == "A"
    assert loc(90, rec1 + timedelta(minutes=1)) == "A"
    assert loc(90, rec2 + timedelta(minutes=1)) == "B"
    assert loc(150, rec2 + timedelta(minutes=1)) == "A"
    assert StateBT.objects.filter(entity_id="E1").count() >= 3

    with pytest.raises(DomainError) as exc:
        commit_domain_events(
            actor,
            CommitEventsCmd(
                idempotency_key="evt-3",
                stream_type="encounter",
                stream_id="E1",
                expected_version=1,
                events=[NewEvent("Bad", {}, valid_at=base)],
            ),
        )
    assert exc.value.code == "VERSION_CONFLICT"

    assert next_atomic_seq("case-seq") == 1
    assert next_atomic_seq("case-seq") == 2

    row = EventLog.objects.filter(stream_id="E1").first()
    row.event_type = "Tampered"
    with pytest.raises(DomainError) as exc:
        row.save()
    assert exc.value.code == "IMMUTABLE_ROW"
    with pytest.raises(DomainError):
        row.delete()
    with pytest.raises(DomainError):
        EventLog.objects.filter(pk=row.pk).update(event_type="X")


@pytest.mark.django_db(transaction=True)
def test_audit_hash_chain_and_tamper_detection():
    user = make_user("auditor_admin")
    r1 = record_audit(
        actor_id=str(user.id),
        actor_name="auditor",
        actor_role="sec_auditor",
        action="TEST_A",
        detail={"k": "v1"},
        chain_id="CHAIN_TEST",
    )
    r2 = record_audit(
        actor_id=str(user.id),
        actor_name="auditor",
        actor_role="sec_auditor",
        action="TEST_B",
        detail={"k": "v2"},
        chain_id="CHAIN_TEST",
    )
    assert r1.seq == 1 and r1.prev_hash == "GENESIS"
    assert r2.seq == 2 and r2.prev_hash == r1.entry_hash
    ok = verify_audit_chain("CHAIN_TEST")
    assert ok.valid is True and ok.checked_count == 2 and ok.full_chain_checked is True

    log = AuditLog.objects.get(chain_id="CHAIN_TEST", seq=1)
    log.action = "MODIFIED"
    with pytest.raises(DomainError) as exc:
        log.save()
    assert exc.value.code == "IMMUTABLE_ROW"
    with pytest.raises(DomainError):
        log.delete()
    with pytest.raises(DomainError):
        AuditLog.objects.filter(pk=log.pk).update(action="X")

    record_audit(
        actor_id=str(user.id), actor_name="a", action="T1", detail={"x": 1},
        chain_id="CHAIN_TAMPER",
    )
    r_tamper = record_audit(
        actor_id=str(user.id), actor_name="a", action="T2", detail={"x": 2},
        chain_id="CHAIN_TAMPER",
    )
    AuditLog.objects.bulk_create([
        AuditLog(
            chain_id="CHAIN_TAMPER", seq=3, prev_hash=r_tamper.entry_hash,
            entry_hash="b" * 64, action="T3",
        )
    ])
    StreamHead.objects.filter(
        stream_type="SYSTEM", stream_id="AUDIT_CHAIN:CHAIN_TAMPER"
    ).update(last_seq=3)
    broken = verify_audit_chain("CHAIN_TAMPER")
    assert broken.valid is False and broken.broken_seq == 3
    assert broken.broken_reason == "entry_hash_mismatch"

    record_audit(
        actor_id=str(user.id), actor_name="a", action="G1", chain_id="CHAIN_GAP",
    )
    AuditLog.objects.bulk_create([
        AuditLog(
            chain_id="CHAIN_GAP", seq=3, prev_hash="a" * 64,
            entry_hash="c" * 64, action="G3",
        )
    ])
    StreamHead.objects.filter(
        stream_type="SYSTEM", stream_id="AUDIT_CHAIN:CHAIN_GAP"
    ).update(last_seq=3)
    gap = verify_audit_chain("CHAIN_GAP")
    assert gap.valid is False and gap.broken_reason == "sequence_gap"
    assert gap.broken_seq == 2

    with pytest.raises(DomainError) as exc:
        record_audit(action="NO_ACTOR")
    assert exc.value.code == "AUDIT_ACTOR_REQUIRED"


@pytest.mark.django_db
def test_break_glass_lifecycle_and_audit():
    nurse = make_user("bg_nurse", "nurse", license_no="NURSE-2026-001")
    admin = make_user("bg_admin", "sys_admin")
    with pytest.raises(DomainError) as exc:
        create_break_glass(nurse, "P001", "紧急", ttl_minutes=30)
    assert exc.value.code == "BREAK_GLASS_REASON_TOO_SHORT"
    with pytest.raises(DomainError) as exc:
        create_break_glass(nurse, "P001", "患者突发休克需紧急核对抢救用药", ttl_minutes=61)
    assert exc.value.code == "BREAK_GLASS_TTL_INVALID"
    with pytest.raises(DomainError):
        create_break_glass(admin, "P001", "患者突发休克需紧急核对抢救用药")

    grant = create_break_glass(
        nurse,
        "P001",
        "患者突发过敏性休克需紧急核对抢救用药",
        ttl_minutes=30,
        idempotency_key="bg-key-1",
    )
    assert grant.status == "ACTIVE" and grant.grant_no.startswith("BG-")
    assert grant.audit_seq is not None
    assert has_active_break_glass(nurse, "P001") is True
    assert has_active_break_glass(nurse, "P001", now=grant.expires_at + timedelta(minutes=1)) is False
    same = create_break_glass(
        nurse,
        "P001",
        "患者突发过敏性休克需紧急核对抢救用药",
        idempotency_key="bg-key-1",
    )
    assert same.id == grant.id
    with pytest.raises(DomainError) as exc:
        create_break_glass(
            nurse, "P001", "患者突发过敏性休克需紧急核对抢救用药",
            idempotency_key="bg-key-2",
        )
    assert exc.value.code == "BREAK_GLASS_ACTIVE_EXISTS"

    open_audit = AuditLog.objects.filter(
        action="BREAK_GLASS_OPEN", resource_id="P001"
    ).last()
    assert open_audit.break_glass is True
    assert open_audit.break_glass_reason.startswith("患者突发")

    with pytest.raises(DomainError) as exc:
        assert_break_glass_read(nurse, "P001", action="WRITE")
    assert exc.value.code == "BREAK_GLASS_WRITE_DENIED"

    report = expire_break_glass(now=grant.expires_at + timedelta(minutes=1))
    assert report["expired_count"] >= 1
    grant.refresh_from_db()
    assert grant.status == "EXPIRED"
    assert AuditLog.objects.filter(action="BREAK_GLASS_EXPIRE").exists()
    with pytest.raises(DomainError) as exc:
        assert_break_glass_read(nurse, "P001")
    assert exc.value.code == "BREAK_GLASS_EXPIRED"

    grant2 = create_break_glass(
        nurse, "P002", "急诊抢救患者需核对既往过敏史与用药"
    )
    assert assert_break_glass_read(nurse, "P002").id == grant2.id
    assert AuditLog.objects.filter(action="BREAK_GLASS_READ").exists()
