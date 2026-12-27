"""PG 触发器唤醒与 dawn_worker 双环运行时测试。"""

from __future__ import annotations

import threading
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.gateway.services.worker_runtime import (
    drain_outbox,
    get_next_outbox_wait_seconds,
    run_projector_loop,
)
from apps.kernel.models import OutboxEvent


def _outbox(available_at, *, status=OutboxEvent.STATUS_PENDING):
    return OutboxEvent.objects.create(
        topic="WorkerRuntimeTest",
        aggregate_type="test",
        aggregate_id="agg-1",
        payload_json={},
        status=status,
        available_at=available_at,
        created_at=timezone.now(),
    )


@pytest.mark.django_db(transaction=True)
def test_next_outbox_wait_seconds_empty_and_due_and_future_and_cap():
    now = timezone.now()
    assert get_next_outbox_wait_seconds(5.0) == 5.0

    _outbox(now - timedelta(seconds=1))
    assert get_next_outbox_wait_seconds(5.0) == 0.0

    OutboxEvent.objects.all().delete()
    _outbox(now + timedelta(seconds=1.2))
    wait = get_next_outbox_wait_seconds(5.0)
    assert 1.0 <= wait <= 1.4

    OutboxEvent.objects.all().delete()
    _outbox(now + timedelta(seconds=60))
    assert get_next_outbox_wait_seconds(5.0) == 5.0


def test_drain_outbox_continues_full_batches_until_short_batch():
    batches = iter([
        {"processed": 100, "published": 98, "failed": 2, "dead": 0},
        {"processed": 100, "published": 100, "failed": 0, "dead": 0},
        {"processed": 15, "published": 14, "failed": 1, "dead": 1},
    ])
    seen_limits = []

    def processor(*, limit):
        seen_limits.append(limit)
        return next(batches)

    result = drain_outbox(limit=100, processor=processor)
    assert result == {
        "batches": 3,
        "processed": 215,
        "published": 212,
        "failed": 3,
        "dead": 1,
    }
    assert seen_limits == [100, 100, 100]


def test_run_projector_loop_reconnects_and_rescans_after_pg_disconnect():
    stop_event = threading.Event()
    drains = []
    connections = []

    class FakeConnection:
        def __init__(self, *, fail_first):
            self.fail_first = fail_first
            self.closed = False
            self.notifies_calls = 0
            self.consumed = 0

        def notifies(self, *, timeout, stop_after):
            def generator():
                self.consumed += 1
                if self.fail_first:
                    raise ConnectionError("simulated pg disconnect")
                stop_event.set()
                yield {"channel": "dawn_outbox"}
            self.notifies_calls += 1
            assert stop_after == 1
            return generator()

        def close(self):
            self.closed = True

    def connect_fn():
        conn = FakeConnection(fail_first=len(connections) == 0)
        connections.append(conn)
        return conn

    def drain_fn(*, limit):
        drains.append(limit)
        return {"batches": 1, "processed": 0, "published": 0, "failed": 0, "dead": 0}

    run_projector_loop(
        limit=100,
        fallback_interval=0.05,
        stop_event=stop_event,
        connect_fn=connect_fn,
        drain_fn=drain_fn,
        wait_fn=lambda _fallback: 0.05,
    )

    assert len(connections) >= 2
    assert connections[0].closed is True
    assert connections[0].notifies_calls == 1
    assert connections[0].consumed == 1
    assert connections[1].notifies_calls == 1
    assert connections[1].consumed == 1
    assert drains.count(100) >= 2


def test_run_projector_loop_consumes_lazy_notifies_and_closes_generator():
    stop_event = threading.Event()
    generator_closed = []
    state = {"consumed": 0, "drains": 0}
    connection = None

    class LazyConnection:
        closed = False

        def notifies(self, *, timeout, stop_after):
            assert stop_after == 1
            state["consumed"] += 1

            def generator():
                try:
                    yield {"channel": "dawn_outbox"}
                finally:
                    generator_closed.append(True)

            return generator()

        def close(self):
            self.closed = True

    connection = LazyConnection()

    def drain_fn(*, limit):
        state["drains"] += 1
        if state["consumed"]:
            stop_event.set()
        return {"processed": 0, "published": 0, "failed": 0, "dead": 0}

    run_projector_loop(
        limit=100,
        fallback_interval=0.05,
        stop_event=stop_event,
        connect_fn=lambda: connection,
        drain_fn=drain_fn,
        wait_fn=lambda _fallback: 0.05,
    )

    assert state["consumed"] == 1
    assert generator_closed == [True]
    assert connection.closed is True
    assert state["drains"] >= 1


def test_run_projector_loop_keeps_draining_when_listener_always_fails():
    stop_event = threading.Event()
    drains = []

    def connect_fn():
        raise ConnectionError("listener unavailable")

    def drain_fn(*, limit):
        drains.append(limit)
        if len(drains) >= 3:
            stop_event.set()
        return {"processed": 0, "published": 0, "failed": 0, "dead": 0}

    run_projector_loop(
        limit=50,
        fallback_interval=0.01,
        stop_event=stop_event,
        connect_fn=connect_fn,
        drain_fn=drain_fn,
        wait_fn=lambda _fallback: 0.01,
    )

    assert len(drains) >= 3
    assert all(limit == 50 for limit in drains)


def test_run_projector_loop_drains_when_listener_returns_none():
    stop_event = threading.Event()
    drains = []

    def drain_fn(*, limit):
        drains.append(limit)
        stop_event.set()
        return {"processed": 0}

    run_projector_loop(
        limit=25,
        fallback_interval=0.01,
        stop_event=stop_event,
        connect_fn=lambda: None,
        drain_fn=drain_fn,
        wait_fn=lambda _fallback: 0.01,
    )

    assert drains == [25]


@pytest.mark.django_db(transaction=True)
def test_dawn_worker_once_preserves_compatibility(monkeypatch):
    from apps.gateway.management.commands import dawn_worker

    calls = []

    def fake_outbox(*, limit):
        calls.append(("outbox", limit))
        return {"processed": 3, "published": 2, "failed": 1}

    def fake_housekeeping():
        calls.append(("housekeeping", None))
        return {"ok": True}

    monkeypatch.setattr(dawn_worker, "process_outbox_once", fake_outbox)
    monkeypatch.setattr(
        dawn_worker, "run_scheduled_housekeeping", fake_housekeeping,
    )
    output = StringIO()
    call_command("dawn_worker", "--once", stdout=output)

    assert calls == [("outbox", 100), ("housekeeping", None)]
    assert "once processed=3 published=2 failed=1" in output.getvalue()
