"""实时票据、科室、公共屏及物理约束回归测试。"""

from datetime import datetime, time, timedelta
from uuid import UUID, uuid4

import pytest
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.utils import timezone
from rest_framework.test import APIClient

from apps.kernel import facade as kernel_facade
from apps.kernel.models import AuditLog, Department
from apps.realtime.models import EventDeliveryReceipt, PublicBoardProjection, WorkstationSession
from apps.realtime.sanitizer import sanitize_public_payload
from apps.realtime.services import hub, publisher, receipts, sessions
from apps.realtime.tests.test_realtime_module import auth_header, make_event, make_user
from dawn_his.exceptions import DomainError

pytestmark = pytest.mark.django_db
RECENT = "/api/v3/realtime/events/recent"
RECEIPTS = "/api/v3/realtime/receipts"
SESSIONS = "/api/v3/realtime/sessions"
HEARTBEAT = "/api/v3/realtime/heartbeat"


def test_recent_requires_staff_jwt_ownership_or_the_public_ticket():
    nurse = make_user("replay_owner", "nurse", department_code="CARDIO")
    other = make_user("replay_other", "nurse", department_code="CARDIO")
    staff = sessions.create_workstation_session(nurse, "NURSE-01")
    public = sessions.create_workstation_session(None, "QUEUE-01")
    clinical = make_event()
    board = publisher.project_outbox_event(uuid4(), "QUEUE_CALLED", {"ticket_no": "A301"})
    client = APIClient()
    for headers in ({}, {"HTTP_X_SSE_TICKET": staff.sse_ticket}, auth_header(other)):
        response = client.get(RECENT, {"session_id": staff.session_id}, **headers)
        assert response.status_code in {401, 403}

    assert client.get(RECENT, {"sse_ticket": staff.sse_ticket}).status_code == 401
    assert client.get(RECENT, {"session_id": public.session_id}).status_code == 401
    response = client.get(RECENT, {
        "session_id": staff.session_id, "sse_ticket": public.sse_ticket,
    }, **auth_header(nurse))
    assert response.status_code in {401, 403}

    response = client.get(RECENT, {"session_id": staff.session_id}, **auth_header(nurse))
    assert response.status_code == 200
    assert [event["seq"] for event in response.data["events"]] == [clinical.seq]
    response = client.get(RECENT, {"session_id": public.session_id, "ticket": public.sse_ticket})
    assert response.status_code == 200
    assert [event["seq"] for event in response.data["events"]] == [board.seq]
    assert response.data["events"][0]["is_public_safe"] is True

    WorkstationSession.objects.filter(pk=staff.session_id).update(expires_at=timezone.now())
    assert client.get(RECENT, {"session_id": staff.session_id}, **auth_header(nurse)).status_code == 401
    sessions.revoke_session(session_id=public.session_id)
    assert client.get(RECENT, {"ticket": public.sse_ticket}).status_code == 401


def test_receipt_requires_jwt_ticket_and_owner_and_ignores_client_identity():
    nurse = make_user("receipt_owner", "nurse", department_code="CARDIO")
    other = make_user("receipt_other", "nurse", department_code="CARDIO")
    sessions.enroll_terminal(terminal_code="NURSE-02", terminal_type="NURSE_STATION")
    staff = sessions.create_workstation_session(nurse, "NURSE-01")
    other_staff = sessions.create_workstation_session(other, "NURSE-02")
    event = make_event(priority="STAT")
    pair = {"session_id": staff.session_id, "sse_ticket": staff.sse_ticket}
    client = APIClient()
    owner_headers = auth_header(nurse)
    other_headers = auth_header(other)
    for auth, credentials in (
        ({}, pair),
        (owner_headers, {"staff_id": str(nurse.id), "staff_role": "nurse"}),
        (owner_headers, {"session_id": staff.session_id}),
        (owner_headers, {**pair, "sse_ticket": "invalid"}),
        (owner_headers, {**pair, "sse_ticket": other_staff.sse_ticket}),
        (other_headers, {**pair, "staff_id": str(nurse.id), "staff_role": "nurse"}),
    ):
        response = client.post(RECEIPTS, {"event_seq": event.seq, **credentials}, format="json", **auth)
        assert response.status_code in {401, 403}

    client.cookies["dawn_sse_ticket"] = staff.sse_ticket
    response = client.post(RECEIPTS, {"event_seq": event.seq, **pair, "sse_ticket": "invalid"},
                           format="json", **owner_headers)
    assert response.status_code in {401, 403}
    assert not EventDeliveryReceipt.objects.exists()

    response = client.post(RECEIPTS, {
        "event_seq": event.seq, **pair, "staff_id": str(other.id), "staff_role": "sys_admin",
    }, format="json", **owner_headers)
    assert response.status_code == 201
    assert response.data["staff_id"] == str(nurse.id)
    assert EventDeliveryReceipt.objects.get().staff_id == nurse.id
    assert AuditLog.objects.get(action="RECEIPT_DELIVERED").actor_role == "nurse"

    response = client.post(RECEIPTS, {
        "event_seq": event.seq, **pair, "receipt_type": "ACKED", "ticket": "invalid",
    }, format="json", **owner_headers)
    assert response.status_code in {401, 403}
    assert EventDeliveryReceipt.objects.count() == 1


def test_staff_department_from_identity_and_sys_admin_has_only_system_routes():
    nurse = make_user("dept_nurse", "nurse", department_code="CARDIO")
    surgeon = make_user("dept_surgeon", "outpatient_doc", department_code="SURG")
    admin = make_user("dept_admin", department_code="SURG")
    client = APIClient()
    response = client.post(SESSIONS, {
        "terminal_code": "NURSE-01", "department_code": "SURG",
    }, format="json", **auth_header(nurse))
    assert response.status_code == 201
    bound = sessions.resolve_active_session(session_id=response.data["session_id"])
    assert bound.department_code == "CARDIO"
    assert response.data["department_code"] == "CARDIO"

    surgeon_session = sessions.create_workstation_session(surgeon, "OPD-01", department_code="CARDIO")
    admin_session = sessions.create_workstation_session(admin, "ADMIN-01")
    unassigned = make_user("dept_unassigned", "inpatient_doc")
    assert sessions.create_workstation_session(unassigned, "IPD-01", department_code="SURG").department_code == ""
    assert surgeon_session.department_code == admin_session.department_code == "SURG"
    critical = publisher.project_outbox_event(uuid4(), "CRITICAL_VALUE_CREATED", {}, {
        "target_departments": ["SURG", "ICU"], "target_roles": ["nurse", "outpatient_doc", "sys_admin"],
        "priority": "STAT",
    })
    critical.refresh_from_db()
    assert critical.target_departments == ["SURG", "ICU"]
    assert critical.department_code == ""
    assert not hub.event_matches_session(critical, bound)
    assert not hub.event_matches_session(critical, admin_session)
    assert hub.event_matches_session(critical, surgeon_session)
    assert hub.recent_events_for_session(bound)["count"] == 0
    assert hub.recent_events_for_session(admin_session)["count"] == 0

    mixed = publisher.project_outbox_event(uuid4(), "CRITICAL_VALUE_CREATED", {}, {
        "department_code": "SURG", "target_departments": ["CARDIO"],
        "target_staff_ids": [surgeon.id, nurse.id],
    })
    assert mixed.target_departments == ["CARDIO"]
    assert not hub.event_matches_session(mixed, surgeon_session)
    assert not hub.event_matches_session(mixed, bound)
    system = publisher.project_outbox_event(uuid4(), "SYSTEM_HEALTH_UPDATED", {}, {
        "target_roles": ["sys_admin"], "target_departments": ["SURG"],
    })
    assert hub.event_matches_session(system, admin_session)


@pytest.mark.parametrize("event_type,path,ticket_key,room_key", [
    ("QUEUE_CALLED", "queue-board", "ticket_no", "room_code"),
    ("PHARMACY_CALLED", "pharmacy-board", "pickup_no", "window_code"),
])
def test_public_payload_and_board_reject_free_text(event_type, path, ticket_key, room_key):
    for room, status in (
        ("张三", "肺炎"), ("李四2诊室", "张三"), ("诊断高血压", "张三 正在候诊"),
        ("13812345678", "患者13812345678"), ("110101199101011234", "DIAGNOSIS"),
        ("Room-123456789", "WAITING\n肺炎"), ("Alice", "Alice"),
    ):
        safe = sanitize_public_payload(event_type, {
            ticket_key: "A001", "room_or_window": room, room_key: room, "status": status,
            "department_code": "肺炎科", "called_at": "张三今年来院", "phone": "13812345678",
        })
        assert safe[ticket_key] == "A001"
        assert safe[room_key] == safe["room_or_window"] == safe["department_code"] == ""
        assert safe["status"] == "WAITING" and safe["called_at"] is None
    for ticket in ("AB<00>1", "A123456789012345678", "13812345678", "ALICE", "张三A01"):
        assert sanitize_public_payload(event_type, {ticket_key: ticket})[ticket_key] == ""

    event = publisher.project_outbox_event(uuid4(), event_type, {
        ticket_key: "A001", "room_or_window": "张三", "status": "高血压", "patient_name": "张三",
    })
    assert event.safe_payload["department_code"] == event.safe_payload[room_key] == ""
    row = PublicBoardProjection.objects.get(source_event_id=event.source_event_id)
    assert row.room_or_window == row.department_code == ""
    assert row.status == "WAITING" and row.masked_name == "张*"
    row.room_or_window, row.status, row.ticket_no = "高血压诊室", "胸闷", "13812345678"
    row.save()
    row.refresh_from_db()
    assert row.room_or_window == row.ticket_no == ""
    assert row.status == "WAITING"

    # 模拟仍存在旧写入方式留下的自由文本，公共读端也必须清洗。
    PublicBoardProjection.objects.filter(pk=row.pk).update(
        room_or_window="肺炎诊室", ticket_no="A001", department_code="PHONE13812345678"
    )
    response = APIClient().get(f"/api/v3/realtime/public/{path}")
    assert response.status_code == 200
    assert response.data["items"][0][room_key] == ""
    for secret in ("张三", "肺炎", "高血压", "胸闷", "13812345678"):
        assert secret not in response.content.decode()


@pytest.mark.parametrize("event_type,path,ticket_key", [
    ("QUEUE_CALLED", "queue-board", "ticket_no"), ("PHARMACY_CALLED", "pharmacy-board", "pickup_no"),
])
def test_boards_filter_by_hospital_business_date(event_type, path, ticket_key):
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)
    midnight = timezone.make_aware(datetime.combine(today, time.min))

    def project(called_at, status):
        return publisher.project_outbox_event(uuid4(), event_type, {
            ticket_key: "A001", "called_at": called_at, "status": status,
        })

    project(midnight - timedelta(seconds=1), "CALLED")
    first_today = project(midnight, "CALLING")
    project(midnight + timedelta(seconds=1), "READY")
    publisher.project_outbox_event(first_today.source_event_id, event_type, {ticket_key: "A001"})
    assert PublicBoardProjection.objects.count() == 2
    client = APIClient()
    url = f"/api/v3/realtime/public/{path}"
    response = client.get(url)
    assert response.data["date"] == today.isoformat()
    assert [item["status"] for item in response.data["items"]] == ["READY"]
    response = client.get(url, {"date": yesterday.isoformat()})
    assert response.data["date"] == yesterday.isoformat()
    assert [item["status"] for item in response.data["items"]] == ["CALLED"]
    assert client.get(url, {"date": today.strftime("%Y%m%d")}).status_code == 422


def test_receipt_is_append_only_in_model_queryset_and_database():
    nurse = make_user("immutable_nurse", "nurse", department_code="CARDIO")
    session = sessions.create_workstation_session(nurse, "NURSE-01")
    event = make_event()
    created = receipts.record_delivery_receipt(nurse, event.seq, session.session_id)
    row = EventDeliveryReceipt.objects.get(pk=created.id)
    row.delivered_at += timedelta(hours=1)
    rows = EventDeliveryReceipt.objects.filter(pk=row.pk)
    for mutate in (
        row.save, row.delete, rows.delete, lambda: rows.update(delivered_at=row.delivered_at),
        lambda: rows.bulk_update([row], ["delivered_at"]),
        lambda: rows.bulk_create([row], update_conflicts=True, update_fields=["delivered_at"],
                                 unique_fields=["id"]),
    ):
        with pytest.raises(DomainError, match="只追加"):
            mutate()

    raw_mutations = [
        "UPDATE realtime_event_delivery_receipt SET delivered_at = NULL WHERE event_id = %s",
        "DELETE FROM realtime_event_delivery_receipt WHERE event_id = %s",
    ]
    if connection.vendor == "sqlite":
        raw_mutations.append(
            "INSERT OR REPLACE INTO realtime_event_delivery_receipt "
            "SELECT * FROM realtime_event_delivery_receipt WHERE event_id = %s"
        )
    for sql in raw_mutations:
        with pytest.raises(DatabaseError, match="realtime_receipt_mutation_forbidden"):
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(sql, [event.seq])
    row.refresh_from_db()
    assert row.delivered_at == created.delivered_at


def test_active_session_unique_index_and_service_replacement():
    before = sessions.create_workstation_session(None, "QUEUE-01")
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            WorkstationSession.objects.create(
                terminal=before.terminal, session_token="placeholder", expires_at=before.expires_at,
                last_heartbeat_at=timezone.now(),
            )
    after = sessions.create_workstation_session(None, "QUEUE-01")
    stored = WorkstationSession.objects.get(pk=before.session_id)
    assert stored.revoked_at is not None and stored.revoked_reason == "REPLACED"
    assert WorkstationSession.objects.get(terminal=before.terminal, revoked_at=None).pk == UUID(after.session_id)


def test_heartbeat_requires_public_ticket_or_own_staff_jwt():
    nurse = make_user("heartbeat_owner", "nurse", department_code="CARDIO")
    other = make_user("heartbeat_other", "nurse", department_code="CARDIO")
    staff = sessions.create_workstation_session(nurse, "NURSE-01")
    public = sessions.create_workstation_session(None, "QUEUE-01")
    make_event(priority="STAT")
    staff_id = {"session_id": staff.session_id}
    public_id = {"session_id": public.session_id}
    staff_ticket = {"ticket": staff.sse_ticket}
    public_ticket = {"ticket": public.sse_ticket}
    client = APIClient()
    own_headers = auth_header(nurse)
    other_headers = auth_header(other)

    for credentials, auth, expected in (
        (staff_id, {}, 401), (public_id, {}, 401), (public_id, own_headers, 401),
        (staff_id | staff_ticket, {}, 401), (staff_id | staff_ticket, other_headers, 403),
        (staff_id | public_ticket, own_headers, 401), (public_id | staff_ticket, {}, 401),
        (public_id | {"ticket": "invalid"}, {}, 401),
        (public_ticket | {"session_id": ""}, {}, 401),
    ):
        response = client.post(HEARTBEAT, credentials, format="json", **auth)
        assert response.status_code == expected

    client.force_login(nurse)
    assert client.post(HEARTBEAT, staff_id, format="json").status_code == 401
    client.logout()
    for credentials, auth, count in (
        (public_ticket, {}, 0), (public_id | public_ticket, {}, 0),
        (staff_id, own_headers, 1), (staff_ticket, own_headers, 1),
        (staff_id | staff_ticket, own_headers, 1),
    ):
        response = client.post(HEARTBEAT, credentials, format="json", **auth)
        assert response.status_code == 200
        assert response.data["unacked_critical_count"] == count


def test_heartbeat_counts_only_visible_unacked_critical_events_in_staff_department():
    nurse = make_user("heartbeat_scope", "nurse", department_code="CARDIO")
    staff = sessions.create_workstation_session(nurse, "NURSE-01")
    unacked = make_event(priority="STAT")
    department_routed = make_event(priority="URGENT", department_code="", target_departments=["CARDIO"])
    acked = make_event(priority="STAT")
    make_event(priority="STAT", department_code="SURG")
    make_event(priority="STAT", department_code="", target_departments=["SURG"])
    make_event(priority="STAT", department_code="")
    make_event(priority="STAT", target_roles=["outpatient_doc"])
    make_event(priority="STAT", target_roles=[], target_staff_ids=[str(uuid4())])
    make_event(priority="STAT", target_terminal_types=["OPD_DOC"])
    for kind in ("DELIVERED", "ACKED"):
        receipts.record_delivery_receipt(nurse, acked.seq, staff.session_id, kind, ticket=staff.sse_ticket)

    client = APIClient()
    response = client.post(HEARTBEAT, {"session_id": staff.session_id}, format="json", **auth_header(nurse))
    assert response.status_code == 200
    assert response.data["unacked_critical_count"] == 2
    bound = sessions.resolve_active_session(session_id=staff.session_id)
    assert [item["event_seq"] for item in receipts.list_unacked_critical(bound)] == [unacked.seq, department_routed.seq]

    for role, terminal in (("sys_admin", "ADMIN-01"), ("ops_director", "OPS-01"), ("pharmacist", "PHARM-01")):
        actor = make_user(f"heartbeat_{role}", role, department_code="CARDIO")
        own_session = sessions.create_workstation_session(actor, terminal)
        make_event(priority="STAT", target_roles=[role])
        response = client.post(
            HEARTBEAT, {"session_id": own_session.session_id}, format="json", **auth_header(actor),
        )
        assert response.status_code == 200
        assert response.data["unacked_critical_count"] == 0


@pytest.mark.parametrize("change", ["transfer", "role", "logout"])
def test_staff_identity_changes_revoke_old_sessions_on_each_http_path(change):
    nurse = make_user("identity_nurse", "nurse", department_code="CARDIO", token_version=4)
    terminal_codes = ["NURSE-01", "NURSE-02", "NURSE-03", "NURSE-04"]
    for terminal_code in terminal_codes[1:]:
        sessions.enroll_terminal(terminal_code=terminal_code, terminal_type="NURSE_STATION")
    recent, heartbeat, delivery, ack = [
        sessions.create_workstation_session(nurse, terminal_code) for terminal_code in terminal_codes
    ]
    before = WorkstationSession.objects.get(pk=recent.session_id)
    assert (before.staff_role, before.department_id, before.token_version) == ("nurse", nurse.department_id, 4)
    old_headers = auth_header(nurse)
    delivered = make_event(priority="STAT")
    receipts.record_delivery_receipt(nurse, delivered.seq, ack.session_id, ticket=ack.sse_ticket)

    if change == "transfer":
        nurse.department = Department.objects.create(code="SURG", name="外科")
        nurse.save(update_fields=["department"])
    elif change == "role":
        nurse.role = "sys_admin"
        nurse.save(update_fields=["role"])
    else:
        kernel_facade.logout(nurse)
    new_event = make_event(priority="STAT")
    current_headers = auth_header(nurse)

    client = APIClient()
    assert client.get(RECENT, {"session_id": recent.session_id}, **current_headers).status_code == 401
    credentials = {"session_id": heartbeat.session_id, "ticket": heartbeat.sse_ticket}
    if change == "logout":
        assert client.post(HEARTBEAT, credentials, format="json", **old_headers).status_code == 401
    assert client.post(HEARTBEAT, credentials, format="json", **current_headers).status_code == 401
    for session, event, kind in ((delivery, new_event, "DELIVERED"), (ack, delivered, "ACKED")):
        response = client.post(RECEIPTS, {
            "session_id": session.session_id, "ticket": session.sse_ticket,
            "event_seq": event.seq, "receipt_type": kind,
        }, format="json", **current_headers)
        assert response.status_code in {401, 403}
    assert EventDeliveryReceipt.objects.count() == 1
    assert WorkstationSession.objects.filter(revoked_reason="STAFF_IDENTITY_CHANGED").count() == 4


def test_independent_workstation_instances_do_not_revoke_each_other():
    from apps.realtime.models import WorkstationTerminal

    doc_a = make_user("ws_doc_a", "outpatient_doc", department_code="OPD")
    doc_b = make_user("ws_doc_b", "outpatient_doc", department_code="OPD")
    code_a = "OPD-01-WS-aaaaaaaaaaaaaaaa"
    code_b = "OPD-01-WS-bbbbbbbbbbbbbbbb"
    first = sessions.create_workstation_session(doc_a, code_a)
    second = sessions.create_workstation_session(doc_b, code_b)
    assert first.terminal.pk != second.terminal.pk
    assert WorkstationTerminal.objects.get(terminal_code=code_b).terminal_type == "OPD_DOC"
    # 两位同岗位医生均保持在线，互不踢下线
    assert sessions.resolve_active_session(first.sse_ticket).pk == UUID(first.session_id)
    assert sessions.resolve_active_session(second.sse_ticket).pk == UUID(second.session_id)
    # 同一台终端（同 terminal_code）重复登录仅替换本终端旧会话
    replaced = sessions.create_workstation_session(doc_a, code_a)
    with pytest.raises(DomainError) as exc:
        sessions.resolve_active_session(first.sse_ticket)
    assert exc.value.code == "SESSION_REVOKED"
    assert sessions.resolve_active_session(replaced.sse_ticket).pk == UUID(replaced.session_id)
    assert sessions.resolve_active_session(second.sse_ticket).pk == UUID(second.session_id)
