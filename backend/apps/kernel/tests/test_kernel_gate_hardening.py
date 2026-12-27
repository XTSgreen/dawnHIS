"""内核闸门阻断缺陷反例回归测试（锁水位、不可变、审计链、清理、双时态与鉴权）。"""

from __future__ import annotations

from datetime import datetime, timezone as dt_timezone

import pytest
from django.db import DatabaseError, connection, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.kernel import facade
from apps.kernel.locking import (
    LockLevel,
    LockOrderViolationError,
    current_watermark,
    lock_rows,
)
from apps.kernel.models import (
    AuditLog,
    EventLog,
    StaffUser,
    StateBT,
    StreamHead,
)
from apps.kernel.services.audit import record_audit, verify_audit_chain
from apps.kernel.services.bootstrap import (
    build_purge_confirm_token,
    purge_demo_accounts,
)
from apps.kernel.services.events import (
    CommitEventsCmd,
    NewEvent,
    StateUpdate,
    commit_domain_events,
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


def _snapshot_and_drop_sqlite_triggers():
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE kernel_audit_log DISABLE TRIGGER USER")
        return "pg-disabled"
    assert connection.vendor == "sqlite"
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
            "AND (name LIKE 'trg_event_log_immutable%' "
            "OR name LIKE 'trg_audit_immutable%')"
        )
        saved = list(cursor.fetchall())
        for name, _sql in saved:
            cursor.execute(f'DROP TRIGGER IF EXISTS "{name}"')
    return saved


def _restore_sqlite_triggers(saved):
    if saved == "pg-disabled":
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE kernel_audit_log ENABLE TRIGGER USER")
        return
    with connection.cursor() as cursor:
        for _name, sql in saved:
            if sql:
                cursor.execute(sql)


@pytest.mark.django_db(transaction=True)
def test_transaction_rollback_clears_and_savepoint_restores_watermark():
    user = make_user("wm_admin")
    stream = StreamHead.objects.create(stream_type="WM", stream_id="S-WM")
    try:
        with transaction.atomic():
            lock_rows(StreamHead, [stream.pk], level=LockLevel.L12)
            raise RuntimeError("force outer rollback")
    except RuntimeError:
        pass
    assert current_watermark() is None
    with transaction.atomic():
        assert lock_rows(StaffUser, [user.pk], level=LockLevel.L0)
    assert current_watermark() is None

    with transaction.atomic():
        lock_rows(StaffUser, [user.pk], level=LockLevel.L0)
        try:
            with transaction.atomic():
                lock_rows(StreamHead, [stream.pk], level=LockLevel.L12)
                assert current_watermark().level == 12
                raise RuntimeError("rollback savepoint")
        except RuntimeError:
            pass
        assert current_watermark().level == 0
        with transaction.atomic():
            lock_rows(StreamHead, [stream.pk], level=LockLevel.L12)
            assert current_watermark().level == 12
        assert current_watermark().level == 12
        lock_rows(StreamHead, [stream.pk], level=LockLevel.L12)
        assert current_watermark().level == 12


@pytest.mark.django_db(transaction=True)
def test_service_scope_does_not_clear_outer_watermark():
    user = make_user("scope_admin")
    stream = StreamHead.objects.create(stream_type="SCOPE", stream_id="S-SCOPE")
    with pytest.raises(LockOrderViolationError):
        with transaction.atomic():
            lock_rows(StreamHead, [stream.pk], level=LockLevel.L12)
            record_audit(
                actor_id=str(user.id), actor_name="scope", action="SCOPE_OK",
                chain_id="SCOPE_TEST",
            )
            assert current_watermark().level == 12
            lock_rows(StaffUser, [user.pk], level=LockLevel.L0)


@pytest.mark.django_db
def test_immutable_queryset_rejects_bulk_upsert_and_bulk_update():
    actor = make_user("bulk_actor")
    base = datetime(2026, 2, 1, 8, 0, tzinfo=UTC)
    result = commit_domain_events(
        actor,
        CommitEventsCmd(
            idempotency_key="bulk-1", stream_type="enc", stream_id="BULK-1",
            events=[NewEvent("Created", {"k": 1}, valid_at=base)],
            recorded_at=base,
        ),
    )
    row = EventLog.objects.get(pk=result.event_ids[0])
    with pytest.raises(DomainError) as exc:
        EventLog.objects.bulk_create(
            [EventLog(
                id=row.id, stream_type=row.stream_type, stream_id=row.stream_id,
                seq=row.seq, event_type="Tampered", valid_at=row.valid_at,
            )],
            update_conflicts=True, update_fields=["event_type"],
            unique_fields=["stream_type", "stream_id", "seq"],
        )
    assert exc.value.code == "immutable_table_mutation_forbidden"
    assert exc.value.status_code == 403
    row.refresh_from_db()
    assert row.event_type == "Created"
    with pytest.raises(DomainError):
        EventLog.objects.bulk_update([row], ["event_type"])
    with pytest.raises(DomainError):
        AuditLog.objects.bulk_create([], update_conflicts=True)


@pytest.mark.django_db(transaction=True)
def test_database_triggers_block_raw_sql_update_and_delete():
    actor = make_user("trigger_actor")
    base = datetime(2026, 2, 1, 9, 0, tzinfo=UTC)
    commit_domain_events(
        actor,
        CommitEventsCmd(
            idempotency_key="trig-1", stream_type="enc", stream_id="TRIG-1",
            events=[NewEvent("Created", {"k": 1}, valid_at=base)],
            recorded_at=base,
        ),
    )
    record_audit(
        actor_id=str(actor.id), actor_name="trigger", action="TRIG_TEST",
        chain_id="TRIG_CHAIN",
    )
    statements = [
        ("UPDATE kernel_event_log SET event_type = %s WHERE stream_id = %s", ["HACK", "TRIG-1"]),
        ("DELETE FROM kernel_event_log WHERE stream_id = %s", ["TRIG-1"]),
        ("UPDATE kernel_audit_log SET action = %s WHERE chain_id = %s", ["HACK", "TRIG_CHAIN"]),
        ("DELETE FROM kernel_audit_log WHERE chain_id = %s", ["TRIG_CHAIN"]),
    ]
    for sql, params in statements:
        with pytest.raises(DatabaseError) as exc:
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
        assert "immutable_table_mutation_forbidden" in str(exc.value)
    assert EventLog.objects.filter(stream_id="TRIG-1").count() == 1
    assert AuditLog.objects.filter(chain_id="TRIG_CHAIN").count() == 1


@pytest.mark.django_db
def test_audit_chain_detects_tail_delete_and_full_delete():
    actor = make_user("tail_actor")
    for idx in range(1, 4):
        record_audit(
            actor_id=str(actor.id), actor_name="tail", action=f"TAIL_{idx}",
            chain_id="TAIL_CHAIN",
        )
    ok = verify_audit_chain("TAIL_CHAIN")
    assert ok.valid is True and ok.full_chain_checked is True

    saved = _snapshot_and_drop_sqlite_triggers()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM kernel_audit_log WHERE chain_id = %s AND seq = %s",
                ["TAIL_CHAIN", 3],
            )
    finally:
        _restore_sqlite_triggers(saved)
    tail = verify_audit_chain("TAIL_CHAIN")
    assert tail.valid is False and tail.broken_seq == 3
    assert tail.broken_reason == "audit_chain_truncated"

    saved = _snapshot_and_drop_sqlite_triggers()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "DELETE FROM kernel_audit_log WHERE chain_id = %s",
                ["TAIL_CHAIN"],
            )
    finally:
        _restore_sqlite_triggers(saved)
    gone = verify_audit_chain("TAIL_CHAIN")
    assert gone.valid is False and gone.broken_seq == 1
    assert gone.broken_reason == "audit_chain_truncated_all"


@pytest.mark.django_db
def test_purge_demo_does_not_touch_same_name_independent_admin():
    independent = make_user(
        "sysadmin", "sys_admin", password="Indep#Strong2026!", is_demo_account=False
    )
    independent.token_version = 7
    independent.save(update_fields=["token_version"])
    old_hash = independent.password
    flagged = make_user(
        "flagged_demo", "nurse", password=DEMO_PWD, is_demo_account=True
    )
    sneaky = make_user(
        "sneaky_demo", "technician", password=DEMO_PWD, is_demo_account=False
    )

    with pytest.raises(DomainError) as exc:
        purge_demo_accounts(operator="ops")
    assert exc.value.code == "PURGE_REASON_REQUIRED"

    report = purge_demo_accounts(operator="ops", reason="清理演示账号")
    assert report["reason"] == "清理演示账号"
    independent.refresh_from_db()
    assert independent.is_active is True
    assert independent.password == old_hash
    assert independent.token_version == 7
    flagged.refresh_from_db()
    sneaky.refresh_from_db()
    assert flagged.is_active is False and sneaky.is_active is False
    audit = AuditLog.objects.filter(action="PURGE_DEMO_ACCOUNTS").last()
    assert audit.detail_json["reason"] == "清理演示账号"
    assert audit.detail_json["approver_username"] is None
    assert audit.detail_json["legal_hold_checked"] is True


@pytest.mark.django_db
def test_purge_demo_legal_hold_blocks_cleanup():
    held = make_user(
        "held_demo", "nurse", password=DEMO_PWD,
        is_demo_account=True, legal_hold=True,
    )
    with pytest.raises(DomainError) as exc:
        purge_demo_accounts(operator="ops", reason="清理演示账号")
    assert exc.value.code == "LEGAL_HOLD_ACTIVE" and exc.value.status_code == 409
    held.refresh_from_db()
    assert held.is_active is True


@pytest.mark.django_db
def test_purge_demo_production_requires_dual_approval():
    approver = make_user("prod_approver", "sys_admin", password=STRONG)
    demo = make_user("demo_prod", "nurse", password=DEMO_PWD, is_demo_account=True)
    with override_settings(DAWN_DEMO_MODE=False):
        with pytest.raises(DomainError) as exc:
            purge_demo_accounts(operator="cli", reason="清理演示账号")
        assert exc.value.code == "PURGE_REQUIRES_DUAL_APPROVAL"
        with pytest.raises(DomainError) as exc:
            purge_demo_accounts(
                operator="prod_approver", reason="清理演示账号",
                approver_username="prod_approver",
            )
        assert exc.value.code == "PURGE_REQUIRES_DUAL_APPROVAL"
        token = build_purge_confirm_token("cli", "prod_approver", "清理演示账号")
        report = purge_demo_accounts(
            operator="cli", reason="清理演示账号",
            approver_username="prod_approver", confirm_token=token,
        )
        assert report["approver_username"] == "prod_approver"
    demo.refresh_from_db()
    assert demo.is_active is False
    approver.refresh_from_db()
    assert approver.is_active is True


@pytest.mark.django_db
def test_staff_clinical_license_rejects_empty_string_and_blank():
    make_user("lic_ok", "outpatient_doc", license_no="LIC-2026-0001")
    with pytest.raises(DomainError) as exc:
        make_user("lic_bad", "outpatient_doc", license_no="")
    assert exc.value.code == "LICENSE_REQUIRED"
    with pytest.raises(DomainError):
        make_user("lic_space", "nurse", license_no="   ")
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE kernel_staff_user SET license_no = %s WHERE username = %s",
                    ["", "lic_ok"],
                )


@pytest.mark.django_db
def test_state_bt_range_constraints_and_entity_head_lock():
    now = timezone.now()
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            StateBT.objects.create(
                entity_type="enc", entity_id="BAD-1",
                valid_from=now, valid_to=now, tx_from=now,
            )
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            StateBT.objects.create(
                entity_type="enc", entity_id="BAD-2",
                valid_from=now, tx_from=now, tx_to=now,
            )
    actor = make_user("state_actor")
    result = commit_domain_events(
        actor,
        CommitEventsCmd(
            idempotency_key="state-1", stream_type="enc", stream_id="STATE-1",
            events=[NewEvent("Updated", {"k": 1}, valid_at=now)],
            state_updates=[
                StateUpdate(
                    entity_type="enc_entity", entity_id="E-STATE-1",
                    state_json={"k": 1}, valid_from=now,
                )
            ],
            recorded_at=now,
        ),
    )
    assert result.committed_seq == [1]
    assert StreamHead.objects.filter(
        stream_type="enc_entity", stream_id="E-STATE-1"
    ).exists()
    assert StateBT.objects.filter(entity_id="E-STATE-1").count() == 1


@pytest.mark.django_db
def test_authenticate_token_rejects_revoked_role_changed_and_disabled():
    user = make_user("tok_user", "sys_admin")
    token = facade.authenticate(username=user.username, password=STRONG).access_token
    facade.logout(user)
    with pytest.raises(DomainError) as exc:
        facade.authenticate(token=token)
    assert exc.value.code == "TOKEN_REVOKED" and exc.value.status_code == 401

    role_user = make_user("role_user", "sys_admin")
    role_token = facade.authenticate(
        username=role_user.username, password=STRONG
    ).access_token
    role_user.role = "sec_auditor"
    role_user.save(update_fields=["role"])
    with pytest.raises(DomainError) as exc:
        facade.authenticate(token=role_token)
    assert exc.value.code == "TOKEN_REVOKED"

    disabled = make_user("disabled_tok", "sys_admin")
    disabled_token = facade.authenticate(
        username=disabled.username, password=STRONG
    ).access_token
    disabled.is_active = False
    disabled.save(update_fields=["is_active"])
    with pytest.raises(DomainError) as exc:
        facade.authenticate(token=disabled_token)
    assert exc.value.code == "AUTH_ACCOUNT_DISABLED"


@pytest.mark.django_db(transaction=True)
def test_sec_auditor_cannot_write_events_or_read_clinical_stream():
    admin = make_user("api_admin", "sys_admin")
    auditor = make_user("api_auditor", "sec_auditor")
    client = APIClient()
    audit_token = facade.authenticate(
        username=auditor.username, password=STRONG
    ).access_token
    admin_token = facade.authenticate(
        username=admin.username, password=STRONG
    ).access_token
    payload = {
        "stream_type": "encounter", "stream_id": "API-STREAM-1",
        "events": [{"event_type": "ClinicalEvent", "payload": {"secret": "clinical"}}],
    }
    denied = client.post(
        "/api/v3/kernel/events/commit", payload, format="json",
        HTTP_AUTHORIZATION=f"Bearer {audit_token}",
    )
    assert denied.status_code == 403 and denied.data["code"] == "PERMISSION_DENIED"
    allowed = client.post(
        "/api/v3/kernel/events/commit", payload, format="json",
        HTTP_AUTHORIZATION=f"Bearer {admin_token}",
    )
    assert allowed.status_code == 201
    denied_read = client.get(
        "/api/v3/kernel/events/streams/API-STREAM-1",
        HTTP_AUTHORIZATION=f"Bearer {audit_token}",
    )
    assert denied_read.status_code == 403
    allowed_read = client.get(
        "/api/v3/kernel/events/streams/API-STREAM-1",
        HTTP_AUTHORIZATION=f"Bearer {admin_token}",
    )
    assert allowed_read.status_code == 200
    assert allowed_read.data["events"][0]["payload_json"] == {"secret": "clinical"}
