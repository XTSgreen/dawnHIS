"""回放、实时唤醒、队列恢复与数据库并发测试。"""

import asyncio
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import connections
from django.utils import timezone
from rest_framework.test import APIClient

from apps.kernel import facade as kernel_facade
from apps.kernel.models import Department, StaffUser
from apps.realtime.asgi_views import handle_stream
from apps.realtime.models import RealtimeEvent, WorkstationSession
from apps.realtime.services import hub, notifications, publisher, sessions
from apps.realtime.tests.async_support import run_stream_test
from apps.realtime.tests.test_realtime_module import auth_header, make_event, make_user

pytestmark = pytest.mark.django_db(transaction=True)


def nurse_session():
    nurse = make_user("stream_nurse", "nurse", department_code="CARDIO")
    return nurse, sessions.create_workstation_session(nurse, "NURSE-01")


def frame_data(frame):
    return json.loads(frame.split("data: ", 1)[1])


@pytest.mark.parametrize("invalidation", ["revoked_at", "expires_at", "transfer", "disabled"])
def test_replay_stops_between_critical_frames(invalidation):
    nurse, session = nurse_session()
    first = make_event(priority="STAT")
    make_event(priority="STAT")

    async def verify():
        stream = hub.sse_stream_generator(session, max_cycles=0)
        assert "event: connected" in await anext(stream)
        assert frame_data(await anext(stream))["seq"] == first.seq
        if invalidation == "transfer":
            department = await Department.objects.acreate(code="SURG", name="外科")
            await StaffUser.objects.filter(pk=nurse.pk).aupdate(department=department)
        elif invalidation == "disabled":
            await StaffUser.objects.filter(pk=nurse.pk).aupdate(is_active=False)
        else:
            await WorkstationSession.objects.filter(pk=session.session_id).aupdate(
                **{invalidation: timezone.now()}
            )
        assert [frame async for frame in stream] == []

    run_stream_test(verify())


def test_wsgi_fallback_stops_between_frames():
    _, session = nurse_session()
    first = make_event(priority="STAT")
    make_event(priority="STAT")
    response = APIClient().get("/api/v3/realtime/stream", HTTP_X_SSE_TICKET=session.sse_ticket)
    try:
        frames = iter(response.streaming_content)
        assert b"event: connected" in next(frames)
        assert frame_data(next(frames).decode())["seq"] == first.seq
        sessions.revoke_session(session_id=session.session_id)
        assert list(frames) == []
    finally:
        response.close()


@pytest.fixture
def listen_wakeup(monkeypatch):
    @asynccontextmanager
    async def subscribe():
        yield SimpleNamespace(ready=True), signal

    async def wait_for_wakeup(listener, wakeup, poll, fallback):
        assert wakeup is signal and listener.ready
        waiting.set()
        await real_wait(listener, wakeup, poll, fallback)

    signal, waiting = asyncio.Event(), asyncio.Event()
    real_wait = hub._wait_for_wakeup
    monkeypatch.setattr(notifications, "subscribe", subscribe)
    monkeypatch.setattr(hub, "_wait_for_wakeup", wait_for_wakeup)
    return signal, waiting


async def publish_burst(count):
    return await RealtimeEvent.objects.abulk_create([
        RealtimeEvent(event_type="CRITICAL_VALUE_CREATED", target_roles=["nurse"],
                      department_code="CARDIO", priority="STAT")
        for _ in range(count)
    ])


def test_live_listener_wakes_and_checks_revocation_before_each_frame(listen_wakeup):
    _, session = nurse_session()
    signal, waiting = listen_wakeup

    async def verify():
        stream = hub.sse_stream_generator(session, poll_interval=60, max_cycles=2)
        assert "event: connected" in await anext(stream)
        pending = asyncio.create_task(anext(stream))
        await asyncio.wait_for(waiting.wait(), timeout=3)
        assert not pending.done()
        first, _ = await publish_burst(2)
        signal.set()
        assert frame_data(await asyncio.wait_for(pending, timeout=3))["seq"] == first.seq
        await WorkstationSession.objects.filter(pk=session.session_id).aupdate(revoked_at=timezone.now())
        assert [frame async for frame in stream] == []

    run_stream_test(verify())


@pytest.mark.parametrize("change", ["transfer", "role", "logout", "disabled"])
def test_staff_identity_changes_reject_old_asgi_ticket(change):
    nurse, session = nurse_session()
    if change == "transfer":
        nurse.department = Department.objects.create(code="SURG", name="外科")
        nurse.save(update_fields=["department"])
    elif change == "role":
        nurse.role = "sys_admin"
        nurse.save(update_fields=["role"])
    elif change == "disabled":
        nurse.is_active = False
        nurse.save(update_fields=["is_active"])
    else:
        kernel_facade.logout(nurse)
    make_event(priority="STAT")

    async def verify():
        messages = []

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)

        await handle_stream({"headers": [(b"x-sse-ticket", session.sse_ticket.encode())]}, receive, send)
        assert messages[0]["status"] == 401
        assert json.loads(messages[1]["body"])["code"] == "SESSION_REVOKED"

    run_stream_test(verify())
    assert WorkstationSession.objects.get(pk=session.session_id).revoked_reason == "STAFF_IDENTITY_CHANGED"


def test_connected_asgi_stream_stops_sending_after_logout(listen_wakeup):
    nurse, session = nurse_session()
    signal, waiting = listen_wakeup

    async def verify():
        messages = []

        async def receive():
            await asyncio.Future()

        async def send(message):
            messages.append(message)

        scope = {"headers": [(b"x-sse-ticket", session.sse_ticket.encode())]}
        stream = asyncio.create_task(handle_stream(scope, receive, send))
        try:
            await asyncio.wait_for(waiting.wait(), timeout=3)
            assert messages[0]["status"] == 200
            assert b"event: connected" in messages[1]["body"]
            await sync_to_async(kernel_facade.logout)(nurse)
            await publish_burst(2)
            signal.set()
            await asyncio.wait_for(stream, timeout=3)
            assert messages[2:] == [{"type": "http.response.body", "body": b"", "more_body": False}]
        finally:
            stream.cancel()
            await asyncio.gather(stream, return_exceptions=True)

    run_stream_test(verify())
    assert WorkstationSession.objects.get(pk=session.session_id).revoked_reason == "STAFF_IDENTITY_CHANGED"


def test_public_stream_checks_department_dictionary_in_async_replay():
    Department.objects.create(code="CARDIO", name="心内科")
    session = sessions.create_workstation_session(None, "QUEUE-01")
    publisher.project_outbox_event(uuid4(), "QUEUE_CALLED", {
        "ticket_no": "A001", "department_code": "CARDIO", "display_seq": 23,
    })

    async def verify():
        stream = hub.sse_stream_generator(session, max_cycles=0)
        assert "event: connected" in await anext(stream)
        payload = frame_data(await anext(stream))["payload"]
        assert (payload["department_code"], payload["display_seq"]) == ("CARDIO", 23)
        assert [frame async for frame in stream] == []

    run_stream_test(verify())


def test_overflow_resync_replays_every_event_from_last_sent_id(listen_wakeup, caplog):
    nurse, session = nurse_session()
    initial = make_event(priority="STAT")
    signal, waiting = listen_wakeup

    async def verify():
        stream = hub.sse_stream_generator(session, poll_interval=60, max_cycles=2)
        assert "event: connected" in await anext(stream)
        assert frame_data(await anext(stream))["seq"] == initial.seq
        pending = asyncio.create_task(anext(stream))
        await asyncio.wait_for(waiting.wait(), timeout=3)
        new_events = await publish_burst(130)
        signal.set()
        frame = await asyncio.wait_for(pending, timeout=3)
        assert frame.startswith("event: resync\n")
        assert frame_data(frame) == {"reason": "QUEUE_GAP", "after_seq": initial.seq}
        assert [frame async for frame in stream] == []
        return [event.seq for event in new_events]

    expected = run_stream_test(verify())
    assert "PUSH_QUEUE_OVERFLOW" in caplog.text
    response = APIClient().get("/api/v3/realtime/events/recent", {
        "session_id": session.session_id, "limit": 200,
    }, HTTP_LAST_EVENT_ID=str(initial.seq), **auth_header(nurse))
    assert response.status_code == 200
    assert [item["seq"] for item in response.data["events"]] == expected


def test_asgi_disconnect_releases_stream():
    _, session = nurse_session()

    async def verify():
        connected = asyncio.Event()
        responses = []

        async def receive():
            await connected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            responses.append(message)
            if b"event: connected" in message.get("body", b""):
                connected.set()

        scope = {
            "type": "http", "query_string": b"",
            "headers": [(b"x-sse-ticket", session.sse_ticket.encode())],
        }
        await asyncio.wait_for(handle_stream(scope, receive, send), timeout=3)
        assert responses[0]["status"] == 200
        assert connected.is_set()
        assert asyncio.all_tasks() == {asyncio.current_task()}

    run_stream_test(verify())


def test_postgres_wakeups_share_a_listener_and_close_it_for_last_subscriber(monkeypatch):
    async def verify():
        notices = asyncio.Queue()
        commands = []

        class FakeConnection:
            @classmethod
            async def connect(cls, **kwargs):
                assert kwargs["autocommit"] is True
                return cls()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                commands.append("CLOSE")

            async def execute(self, statement):
                commands.append(statement)

            async def notifies(self):
                while True:
                    yield await notices.get()

        monkeypatch.setattr(notifications, "connection", SimpleNamespace(
            vendor="postgresql", get_connection_params=lambda: {},
        ))
        monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(
            AsyncConnection=FakeConnection, Error=RuntimeError,
            sql=SimpleNamespace(SQL=lambda template: template, Identifier=lambda name: name),
        ))
        async with notifications.subscribe() as (first, signal_one):
            async with notifications.subscribe() as (second, signal_two):
                assert first is second
                await asyncio.wait_for(signal_one.wait(), timeout=3)
                assert first.ready and signal_two.is_set()
                signal_one.clear()
                signal_two.clear()
                notices.put_nowait("42")
                await asyncio.wait_for(signal_one.wait(), timeout=3)
                assert signal_two.is_set()
            assert commands == ["LISTEN dawn_his_realtime"]
        assert commands == ["LISTEN dawn_his_realtime", "CLOSE"]

    run_stream_test(verify())


def test_two_requests_cannot_create_two_active_sessions_for_same_terminal():
    sessions.ensure_default_terminals()
    barrier = Barrier(2, timeout=5)

    def create(_request_number):
        try:
            barrier.wait()
            return sessions.create_workstation_session(None, "QUEUE-01")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        issued = list(pool.map(create, range(2)))
    active = WorkstationSession.objects.get(terminal__terminal_code="QUEUE-01", revoked_at=None)
    assert str(active.id) in {dto.session_id for dto in issued}
    assert WorkstationSession.objects.filter(terminal=active.terminal).count() == len(issued)


@pytest.mark.skipif(
    not settings.DATABASES["default"]["ENGINE"].endswith("postgresql"),
    reason="需要真实 PostgreSQL LISTEN/NOTIFY",
)
def test_postgres_listen_delivers_commit_and_replay_resumes_from_id(monkeypatch):
    _, session = nurse_session()
    first = make_event(priority="STAT")
    waiting = asyncio.Event()
    real_wait = hub._wait_for_wakeup

    async def observe_listen(listener, wakeup, poll, fallback):
        if listener.ready:
            waiting.set()
        await real_wait(listener, wakeup, poll, fallback)

    monkeypatch.setattr(hub, "_wait_for_wakeup", observe_listen)

    async def verify():
        stream = hub.sse_stream_generator(session, poll_interval=60)
        assert "event: connected" in await anext(stream)
        assert frame_data(await anext(stream))["seq"] == first.seq
        pending = asyncio.create_task(anext(stream))
        await asyncio.wait_for(waiting.wait(), timeout=4)
        projected = await sync_to_async(publisher.project_outbox_event)(
            uuid4(), "CRITICAL_VALUE_CREATED", {"message": "committed"},
            {"target_roles": ["nurse"], "target_departments": ["CARDIO"], "priority": "STAT"},
        )
        assert frame_data(await asyncio.wait_for(pending, timeout=3))["seq"] == projected.seq
        await stream.aclose()
        resumed = hub.sse_stream_generator(session, first.seq, max_cycles=0)
        assert "event: connected" in await anext(resumed)
        assert [frame_data(frame)["seq"] async for frame in resumed] == [projected.seq]

    run_stream_test(verify())
