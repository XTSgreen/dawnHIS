"""内核事务帧栈、不可变、JSON、审计尾删、令牌与双时态反例回归测试。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone as dt_timezone

import pytest
from django.db import DatabaseError, connection, transaction
from django.test import override_settings
from django.utils import timezone

from apps.kernel.locking import (
    LockLevel,
    LockOrderViolationError,
    current_watermark,
    lock_rows,
)
from apps.kernel.models import AuditLog, EventLog, StaffUser, StateBT, StreamHead
from apps.kernel.services.audit import record_audit, verify_audit_chain
from apps.kernel.services.bootstrap import (
    build_purge_confirm_token,
    purge_demo_accounts,
)
from dawn_his.exceptions import DomainError

STRONG = "Prod#Admin2026x"
DEMO_PWD = "DawnHis@2026"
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


def _drop_audit_triggers():
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE kernel_audit_log DISABLE TRIGGER USER")
        return "pg-disabled"
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
            "AND name LIKE 'trg_audit_immutable%'"
        )
        saved = list(cursor.fetchall())
        for name, _sql in saved:
            cursor.execute(f'DROP TRIGGER IF EXISTS "{name}"')
    return saved


def _restore_triggers(saved):
    if saved == "pg-disabled":
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE kernel_audit_log ENABLE TRIGGER USER")
        return
    with connection.cursor() as cursor:
        for _name, sql in saved:
            if sql:
                cursor.execute(sql)


@pytest.mark.django_db(transaction=True)
def test_inner_committed_savepoint_watermark_blocks_outer_reverse_lock():
    user = make_user("r2_inner_admin")
    stream = StreamHead.objects.create(stream_type="R2", stream_id="INNER")
    with pytest.raises(LockOrderViolationError):
        with transaction.atomic():
            with transaction.atomic():
                lock_rows(StreamHead, [stream.pk], level=LockLevel.L12)
                assert current_watermark().level == 12
            assert current_watermark().level == 12
            lock_rows(StaffUser, [user.pk], level=LockLevel.L0)
    assert current_watermark() is None


@pytest.mark.django_db(transaction=True)
def test_reused_atomic_decorator_rollback_does_not_pollute_next_call():
    user = make_user("r2_deco_admin")
    stream = StreamHead.objects.create(stream_type="R2", stream_id="DECO")

    @transaction.atomic
    def decorated(fail: bool):
        if fail:
            lock_rows(StreamHead, [stream.pk], level=LockLevel.L12)
            raise RuntimeError("force rollback")
        lock_rows(StaffUser, [user.pk], level=LockLevel.L0)
        return current_watermark().level

    with pytest.raises(RuntimeError):
        decorated(True)
    assert current_watermark() is None
    assert decorated(False) == 0
    assert current_watermark() is None


@pytest.mark.django_db
def test_insert_or_replace_cannot_override_event_or_audit_log():
    actor = make_user("r2_replace_admin")
    base = datetime(2026, 2, 1, 8, 0, tzinfo=UTC)
    event = EventLog.objects.create(
        stream_type="R2", stream_id="REPLACE-EVT", seq=1, event_type="Created",
        valid_at=base, recorded_at=base, payload_json={"k": 1},
    )
    record_audit(
        actor_id=str(actor.id), actor_name="r2_replace", action="R2_REPLACE",
        chain_id="R2_REPLACE",
    )
    audit = AuditLog.objects.get(chain_id="R2_REPLACE", seq=1)
    if connection.vendor == "sqlite":
        event_sql = (
            "INSERT OR REPLACE INTO kernel_event_log "
            "SELECT id, stream_type, stream_id, seq, %s, valid_at, recorded_at, "
            "actor_id, idempotency_key, payload_json FROM kernel_event_log "
            "WHERE stream_type = %s AND stream_id = %s AND seq = %s"
        )
        audit_sql = (
            "INSERT OR REPLACE INTO kernel_audit_log "
            "SELECT id, chain_id, seq, prev_hash, entry_hash, actor_id, actor_name, "
            "actor_role, %s, resource_type, resource_id, result, purpose_of_use, "
            "break_glass, break_glass_reason, ip_address, detail_json, created_at "
            "FROM kernel_audit_log WHERE chain_id = %s AND seq = %s"
        )
    else:
        event_sql = (
            "INSERT INTO kernel_event_log "
            "(id, stream_type, stream_id, seq, event_type, valid_at, recorded_at, "
            "actor_id, idempotency_key, payload_json) "
            "SELECT id, stream_type, stream_id, seq, %s, valid_at, recorded_at, "
            "actor_id, idempotency_key, payload_json FROM kernel_event_log "
            "WHERE stream_type = %s AND stream_id = %s AND seq = %s "
            "ON CONFLICT (id) DO UPDATE SET event_type = EXCLUDED.event_type"
        )
        audit_sql = (
            "INSERT INTO kernel_audit_log "
            "(id, chain_id, seq, prev_hash, entry_hash, actor_id, actor_name, "
            "actor_role, action, resource_type, resource_id, result, purpose_of_use, "
            "break_glass, break_glass_reason, ip_address, detail_json, created_at) "
            "SELECT id, chain_id, seq, prev_hash, entry_hash, actor_id, actor_name, "
            "actor_role, %s, resource_type, resource_id, result, purpose_of_use, "
            "break_glass, break_glass_reason, ip_address, detail_json, created_at "
            "FROM kernel_audit_log WHERE chain_id = %s AND seq = %s "
            "ON CONFLICT (id) DO UPDATE SET action = EXCLUDED.action"
        )
    for sql, params in (
        (event_sql, ["HACKED", "R2", "REPLACE-EVT", 1]),
        (audit_sql, ["HACKED", "R2_REPLACE", 1]),
    ):
        with pytest.raises(DatabaseError) as exc:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(sql, params)
        assert "immutable_table_mutation_forbidden" in str(exc.value)
    event.refresh_from_db()
    audit.refresh_from_db()
    assert event.event_type == "Created" and audit.action == "R2_REPLACE"

    if connection.vendor == "sqlite":
        natural_event_sql = (
            "INSERT OR REPLACE INTO kernel_event_log "
            "(id, stream_type, stream_id, seq, event_type, valid_at, recorded_at, "
            "actor_id, idempotency_key, payload_json) "
            "VALUES (%s, 'R2', 'REPLACE-EVT', 1, 'HACKED', "
            "'2026-01-01 00:00:00', '2026-01-01 00:00:00', '', '', '{}')"
        )
    else:
        natural_event_sql = (
            "INSERT INTO kernel_event_log "
            "(id, stream_type, stream_id, seq, event_type, valid_at, recorded_at, "
            "actor_id, idempotency_key, payload_json) "
            "VALUES (%s, 'R2', 'REPLACE-EVT', 1, 'HACKED', "
            "'2026-01-01 00:00:00', '2026-01-01 00:00:00', '', '', '{}') "
            "ON CONFLICT (stream_type, stream_id, seq) "
            "DO UPDATE SET event_type = EXCLUDED.event_type"
        )
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(natural_event_sql, [uuid.uuid4().hex])
    assert "immutable_table_mutation_forbidden" in str(exc.value)


@pytest.mark.django_db
def test_db_rejects_json_array_and_whitespace_license():
    doctor = make_user("r2_lic_doc", "outpatient_doc", license_no="LIC-OK-001")
    bad_event_sql = (
        "INSERT INTO kernel_event_log "
        "(id, stream_type, stream_id, seq, event_type, valid_at, recorded_at, "
        "actor_id, idempotency_key, payload_json) "
        "VALUES (%s, 'R2', 'JSON-BAD', 1, 'X', '2026-01-01 00:00:00', "
        "'2026-01-01 00:00:00', '', '', '[]')"
    )
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(bad_event_sql, [uuid.uuid4().hex])
    assert "json_object_required" in str(exc.value) or "event_payload_object" in str(exc.value)

    bad_audit_sql = (
        "INSERT INTO kernel_audit_log "
        "(chain_id, seq, prev_hash, entry_hash, actor_id, actor_name, "
        "actor_role, action, resource_type, resource_id, result, "
        "purpose_of_use, break_glass, break_glass_reason, ip_address, "
        "detail_json, created_at) "
        "VALUES ('R2_JSON', 1, 'GENESIS', %s, '', '', '', 'X', '', '', "
        "'SUCCESS', '', FALSE, '', '', '[]', '2026-01-01 00:00:00')"
    )
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(bad_audit_sql, ["a" * 64])
    assert "json_object_required" in str(exc.value) or "audit_detail_object" in str(exc.value)

    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE kernel_staff_user SET license_no = %s WHERE username = %s",
                    ["   ", doctor.username],
                )
    assert "license_required" in str(exc.value) or "license_not_blank" in str(exc.value)
    doctor.refresh_from_db()
    assert doctor.license_no == "LIC-OK-001"


@pytest.mark.django_db(transaction=True)
def test_audit_continuous_tail_delete_reports_first_missing_and_zero_head_invalid():
    actor = make_user("r2_audit_actor")
    for idx in range(1, 5):
        record_audit(
            actor_id=str(actor.id), actor_name="r2_audit",
            action=f"R2_AUDIT_{idx}", chain_id="R2_TAIL",
        )
    assert verify_audit_chain("R2_TAIL").valid is True

    saved = _drop_audit_triggers()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM kernel_audit_log WHERE chain_id = %s AND seq IN (%s, %s)",
                ["R2_TAIL", 3, 4],
            )
    finally:
        _restore_triggers(saved)
    tail = verify_audit_chain("R2_TAIL")
    assert tail.valid is False and tail.broken_seq == 3
    assert tail.broken_reason == "audit_chain_truncated"

    for idx in range(1, 4):
        record_audit(
            actor_id=str(actor.id), actor_name="r2_audit",
            action=f"R2_ZERO_{idx}", chain_id="R2_ZERO",
        )
    assert verify_audit_chain("R2_ZERO").valid is True
    StreamHead.objects.filter(
        stream_type="SYSTEM", stream_id="AUDIT_CHAIN:R2_ZERO"
    ).update(last_seq=0)
    zero = verify_audit_chain("R2_ZERO")
    assert zero.valid is False and zero.broken_seq is not None


@pytest.mark.django_db
def test_production_purge_requires_valid_confirm_token():
    approver = make_user("r2_prod_approver", "sys_admin")
    demo = make_user("r2_demo_nurse", "nurse", password=DEMO_PWD, is_demo_account=True)
    with override_settings(DAWN_DEMO_MODE=False):
        with pytest.raises(DomainError) as exc:
            purge_demo_accounts(
                operator="cli", reason="清理演示账号",
                approver_username="r2_prod_approver",
            )
        assert exc.value.code == "invalid_confirm_token"
        assert exc.value.status_code == 400
        with pytest.raises(DomainError) as exc:
            purge_demo_accounts(
                operator="cli", reason="清理演示账号",
                approver_username="r2_prod_approver", confirm_token="BAD-TOKEN",
            )
        assert exc.value.code == "invalid_confirm_token"
        with pytest.raises(DomainError) as exc:
            purge_demo_accounts(
                operator="cli", reason="清理演示账号",
                approver_username="r2_prod_approver", confirm_token="错误令牌",
            )
        assert exc.value.code == "invalid_confirm_token"
        assert exc.value.status_code == 400
        demo.refresh_from_db()
        assert demo.is_active is True
        token = build_purge_confirm_token(
            "cli", "r2_prod_approver", "清理演示账号"
        )
        report = purge_demo_accounts(
            operator="cli", reason="清理演示账号",
            approver_username="r2_prod_approver", confirm_token=token,
        )
        assert report["purged_count"] >= 1
    demo.refresh_from_db()
    approver.refresh_from_db()
    assert demo.is_active is False and approver.is_active is True


@pytest.mark.django_db
def test_state_bt_no_overlap_blocks_duplicate_bitemporal_interval():
    now = timezone.now()
    StateBT.objects.create(
        entity_type="enc_r2", entity_id="OV-1",
        valid_from=now, valid_to=None, tx_from=now, tx_to=None,
        state_json={"k": 1},
    )
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic():
            StateBT.objects.create(
                entity_type="enc_r2", entity_id="OV-1",
                valid_from=now, valid_to=None, tx_from=now, tx_to=None,
                state_json={"k": 2},
            )
    assert "bitemporal_interval_overlap" in str(exc.value) or "kernel_state_bt_no_overlap" in str(exc.value)
    assert StateBT.objects.filter(entity_id="OV-1").count() == 1

    first = StateBT.objects.get(entity_id="OV-1")
    first.state_json = {"k": 3}
    first.save(update_fields=["state_json"])
    assert StateBT.objects.get(pk=first.pk).state_json == {"k": 3}

    StateBT.objects.create(
        entity_type="enc_r2", entity_id="OV-2",
        valid_from=now, valid_to=None, tx_from=now, tx_to=None,
        state_json={"k": 1},
    )
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE kernel_state_bt SET entity_id = %s WHERE entity_id = %s",
                    ["OV-1", "OV-2"],
                )
    assert "bitemporal_interval_overlap" in str(exc.value) or "kernel_state_bt_no_overlap" in str(exc.value)
    assert StateBT.objects.filter(entity_id="OV-1").count() == 1
    assert StateBT.objects.filter(entity_id="OV-2").count() == 1
