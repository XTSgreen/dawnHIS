"""公共投影、终端会话与历史记录读端清洗。"""

import asyncio
import json
from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from apps.kernel import facade as kernel_facade
from apps.kernel.models import Department, StaffUser
from apps.realtime import facade
from apps.realtime.asgi_views import handle_stream
from apps.realtime.models import (
    PublicBoardProjection,
    RealtimeEvent,
    WorkstationSession,
    WorkstationTerminal,
)
from apps.realtime.sanitizer import sanitize_public_payload
from apps.realtime.services import sessions
from apps.realtime.tests.async_support import run_stream_test
from apps.realtime.tests.test_realtime_module import auth_header, make_user
from dawn_his.exceptions import DomainError

pytestmark = pytest.mark.django_db


def test_staff_snapshot_and_repeated_logout_invalidate_latest_ticket():
    nurse = make_user("repeat_logout", "nurse", department_code="CARDIO", token_version=4)
    stale = StaffUser.objects.get(pk=nurse.pk)
    assert kernel_facade.get_staff_identity_snapshot(nurse.pk) == {
        "id": nurse.pk, "is_active": True, "role": "nurse",
        "department_id": nurse.department_id, "token_version": 4,
    }
    assert kernel_facade.get_staff_identity_snapshot(uuid4()) is None

    kernel_facade.logout(nurse)
    reissued = sessions.create_workstation_session(nurse, "NURSE-01")
    assert sessions.resolve_active_session(ticket=reissued.sse_ticket).token_version == 5
    kernel_facade.logout(stale)
    assert kernel_facade.get_staff_identity_snapshot(nurse.pk)["token_version"] == 6
    with pytest.raises(DomainError) as exc:
        sessions.resolve_active_session(ticket=reissued.sse_ticket)
    assert (exc.value.code, exc.value.status_code) == ("SESSION_REVOKED", 401)


@pytest.mark.parametrize("event_type,board,ticket_key,terminal", [
    ("QUEUE_CALLED", "queue-board", "ticket_no", "QUEUE-01"),
    ("PHARMACY_CALLED", "pharmacy-board", "pickup_no", "PHARM-DISP-01"),
])
def test_public_department_dictionary_and_display_sequence_bounds(event_type, board, ticket_key, terminal):
    department = Department.objects.create(code="CARDIO", name="心内科")
    Department.objects.create(code="CLOSED", name="停用科室", is_active=False)
    assert kernel_facade.is_valid_department_code("CARDIO")
    assert kernel_facade.list_active_department_codes() == {"CARDIO"}

    def publish(ticket, *, payload=None, routing=None):
        return facade.publish_event({
            "source_event_id": uuid4(), "event_type": event_type,
            "payload": {ticket_key: ticket, **(payload or {})}, "routing": routing,
        })

    def assert_rejected(code, **kwargs):
        with pytest.raises(DomainError) as exc:
            publish("A999", **kwargs)
        assert (exc.value.code, exc.value.status_code) == (code, 422)

    for code in ("ALICE_SMITH", "HIV_POSITIVE", "CLOSED"):
        assert_rejected("PUBLIC_DEPARTMENT_INVALID", payload={"department_code": code})
        assert_rejected("PUBLIC_DEPARTMENT_INVALID", payload={"department_code": "CARDIO"},
                        routing={"department_code": code})
    for display_seq in (-1, 100000, 13800000000, True, "13800000000"):
        assert_rejected("PUBLIC_DISPLAY_SEQ_INVALID", payload={"display_seq": display_seq})
    assert not RealtimeEvent.objects.exists()
    assert not PublicBoardProjection.objects.exists()

    for number, code in enumerate(("ALICE_SMITH", "HIV_POSITIVE", "CLOSED"), start=1):
        ticket = f"A00{number}"
        event = publish(ticket)
        # 模拟修复前已写入的事件和投影。
        bad_payload = {ticket_key: ticket, "department_code": code, "display_seq": 13800000000}
        RealtimeEvent.objects.filter(pk=event.pk).update(safe_payload=bad_payload)
        PublicBoardProjection.objects.filter(source_event_id=event.source_event_id).update(
            department_code=code, display_seq=13800000000,
        )
        safe = sanitize_public_payload(event_type, bad_payload)
        assert (safe["department_code"], safe["display_seq"]) == ("", 0)

    publish("A004", payload={"display_seq": 0}, routing={"department_code": "CARDIO"})
    publish("A005", payload={"department_code": "CARDIO", "display_seq": 99999})
    session = sessions.create_workstation_session(None, terminal)
    client = APIClient()

    def assert_public_reads(valid_code):
        board_response = client.get(f"/api/v3/realtime/public/{board}")
        recent_response = client.get("/api/v3/realtime/events/recent", {"ticket": session.sse_ticket})
        for response in (board_response, recent_response):
            assert response.status_code == 200
            for secret in ("ALICE_SMITH", "HIV_POSITIVE", "CLOSED", "13800000000"):
                assert secret not in response.content.decode()
        for items in (board_response.data["items"], [row["payload"] for row in recent_response.data["events"]]):
            assert {item[ticket_key]: (item["department_code"], item["display_seq"]) for item in items} == {
                "A001": ("", 0), "A002": ("", 0), "A003": ("", 0),
                "A004": (valid_code, 0), "A005": (valid_code, 99999),
            }

    assert_public_reads("CARDIO")
    department.is_active = False
    department.save(update_fields=["is_active"])
    assert_public_reads("")


@pytest.mark.parametrize("code", ["ALICE_SMITH", "HIV_POSITIVE", "CLOSED"])
def test_public_terminal_and_anonymous_session_reject_invalid_department(code):
    Department.objects.create(code="CLOSED", name="停用科室", is_active=False)
    admin = make_user("public_terminal_admin")
    client = APIClient()

    enroll = client.post(
        "/api/v3/realtime/terminals/enroll",
        {"terminal_code": "QUEUE-CUSTOM", "terminal_type": "QUEUE_SCREEN", "department_code": code},
        format="json",
        **auth_header(admin),
    )
    create = client.post(
        "/api/v3/realtime/sessions",
        {"terminal_code": "QUEUE-01", "department_code": code},
        format="json",
    )
    for response in (enroll, create):
        assert response.status_code == 422
        assert response.data["code"] == "PUBLIC_DEPARTMENT_INVALID"
        assert response.data["message"] == "公共终端科室代码未登记或已停用"
    assert not WorkstationTerminal.objects.filter(terminal_code="QUEUE-CUSTOM").exists()
    assert not WorkstationSession.objects.exists()


@pytest.mark.parametrize("code, expected", [
    ("HIV_POSITIVE", ""), ("CLOSED", ""), ("CARDIO", "CARDIO"),
])
@pytest.mark.django_db(transaction=True)
def test_historical_public_department_in_session_response_and_connected_frames(code, expected):
    Department.objects.create(code="CARDIO", name="心内科")
    Department.objects.create(code="CLOSED", name="停用科室", is_active=False)
    terminal = WorkstationTerminal.objects.create(
        terminal_code="QUEUE-LEGACY", name="候诊大屏", terminal_type="QUEUE_SCREEN",
        is_public=True, department_code=code,
    )
    client = APIClient()
    created = client.post("/api/v3/realtime/sessions", {"terminal_code": terminal.terminal_code})
    assert created.status_code == 201
    assert created.data["department_code"] == created.data["terminal"]["department_code"] == expected
    ticket = created.data["sse_ticket"]
    session = WorkstationSession.objects.get(pk=created.data["session_id"])
    assert session.department_code == expected

    # 模拟修复前已签发票据的会话，终端和会话均保留历史科室值。
    WorkstationSession.objects.filter(pk=session.pk).update(department_code=code)
    session.refresh_from_db()
    assert sessions.session_to_dict(session)["department_code"] == expected

    def assert_connected(frame):
        event, data = frame.decode().splitlines()[:2]
        assert event == "event: connected"
        assert json.loads(data.removeprefix("data: "))["department_code"] == expected
        if code != expected:
            assert code.encode() not in frame

    response = client.get("/api/v3/realtime/stream", HTTP_X_SSE_TICKET=ticket)
    try:
        assert response.status_code == 200
        assert_connected(next(iter(response.streaming_content)))
    finally:
        response.close()

    async def verify_asgi():
        first_frame = asyncio.Event()
        messages = []

        async def receive():
            await first_frame.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body":
                first_frame.set()

        scope = {"type": "http", "headers": [(b"x-sse-ticket", ticket.encode())]}
        await asyncio.wait_for(handle_stream(scope, receive, send), timeout=3)
        assert messages[0]["status"] == 200
        assert_connected(messages[1]["body"])

    run_stream_test(verify_asgi())


def test_public_session_ticket_serialization_rechecks_department_activity():
    department = Department.objects.create(code="CARDIO", name="心内科")
    terminal = sessions.enroll_terminal(
        terminal_code="QUEUE-CARDIO", terminal_type="QUEUE_SCREEN", department_code=department.code,
    )
    ticket = sessions.create_workstation_session(
        terminal_code=terminal.terminal_code, department_code=department.code,
    )
    initial = ticket.to_dict()
    assert initial["department_code"] == initial["terminal"]["department_code"] == department.code

    Department.objects.filter(pk=department.pk).update(is_active=False)
    sanitized = ticket.to_dict()
    assert sanitized["department_code"] == sanitized["terminal"]["department_code"] == ""


def test_public_board_projection_key_isolates_same_ticket_no_across_departments():
    Department.objects.create(code="CARDIO", name="心内科")
    Department.objects.create(code="SURG", name="外科")
    ticket_a, ticket_b = str(uuid4()), str(uuid4())
    first = facade.publish_event({
        "source_event_id": uuid4(), "event_type": "QUEUE_CALLED",
        "payload": {"ticket_no": "1", "department_code": "CARDIO", "ticket_id": ticket_a,
                    "status": "CALLED"},
    })
    second = facade.publish_event({
        "source_event_id": uuid4(), "event_type": "QUEUE_CALLED",
        "payload": {"ticket_no": "1", "department_code": "SURG", "ticket_id": ticket_b,
                    "status": "CALLED"},
    })
    rows = list(PublicBoardProjection.objects.filter(board_type="QUEUE"))
    assert len(rows) == 2
    assert {row.department_code for row in rows} == {"CARDIO", "SURG"}
    facade.publish_event({
        "source_event_id": uuid4(), "event_type": "CONSULT_STARTED",
        "payload": {"ticket_no": "1", "department_code": "CARDIO", "ticket_id": ticket_a,
                    "status": "CONSULTING"},
    })
    assert PublicBoardProjection.objects.filter(board_type="QUEUE").count() == 2
    updated = PublicBoardProjection.objects.get(board_type="QUEUE", department_code="CARDIO")
    assert updated.status == "CONSULTING"
    assert PublicBoardProjection.objects.get(board_type="QUEUE", department_code="SURG").status == "CALLED"
