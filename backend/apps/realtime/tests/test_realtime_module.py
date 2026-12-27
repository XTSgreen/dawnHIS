"""实时服务单元测试：终端、会话、脱敏、投影、真实回执与 SSE。"""

from __future__ import annotations

import hashlib, json, uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.kernel import facade as kernel_facade
from apps.kernel.models import AuditLog, Department, StaffUser
from apps.realtime import facade as realtime_facade
from apps.realtime.asgi_views import handle_stream
from apps.realtime.models import (
    EventDeliveryReceipt, PublicBoardProjection, RealtimeEvent,
    WorkstationSession, WorkstationTerminal,
)
from apps.realtime.sanitizer import (
    PHARMACY_PUBLIC_FIELDS, PUBLIC_ALLOWED_EVENTS, PUBLIC_FORBIDDEN_FIELDS,
    QUEUE_PUBLIC_FIELDS, assert_public_payload_clean, mask_patient_name,
    sanitize_public_payload,
)
from apps.realtime.services import hub, publisher, receipts, sessions
from apps.realtime.tests.async_support import run_stream_test
from dawn_his.exceptions import DomainError

pytestmark = pytest.mark.django_db(transaction=True)
STRONG = "Prod#Admin2026x"


def make_user(username, role="sys_admin", *, department_code=None, **extra):
    if role in {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}:
        extra.setdefault("license_no", "LIC-2026-0001")
    if department_code:
        extra["department"], _ = Department.objects.get_or_create(
            code=department_code, defaults={"name": department_code}
        )
    return StaffUser.objects.create_user(
        username=username, password=STRONG, staff_no=f"EMP-{username}",
        role=role, display_name=username, **extra,
    )


def auth_header(user):
    dto = kernel_facade.authenticate(username=user.username, password=STRONG)
    return {"HTTP_AUTHORIZATION": f"Bearer {dto.access_token}"}


def make_event(**kwargs):
    defaults = {
        "event_type": "CRITICAL_VALUE_CREATED", "source_event_id": uuid.uuid4(),
        "target_roles": ["nurse"], "department_code": "CARDIO",
        "safe_payload": {"message": "ok"},
    }
    defaults.update(kwargs)
    return RealtimeEvent.objects.create(**defaults)


def test_default_terminals_idempotent_and_enroll_guards():
    first = sessions.ensure_default_terminals()
    assert len(first) == 15 and len({t.terminal_code for t in first}) == 15
    assert {"ADMIN-01", "ADMIN-02", "RES-01", "AUDIT-01"} <= {t.terminal_code for t in first}
    assert {t.terminal_type for t in first} == {
        "KIOSK", "QUEUE_SCREEN", "PHARMACY_SCREEN", "OPD_DOC", "IPD_DOC",
        "NURSE_STATION", "PHARMACY", "LIS_TECH", "PACS_TECH", "CASHIER",
        "OPS_DIRECTOR", "ADMIN",
    }
    second = sessions.ensure_default_terminals()
    assert {t.id for t in first} == {t.id for t in second}
    assert WorkstationTerminal.objects.count() == 15

    admin = make_user("enroll_admin")
    nurse = make_user("enroll_nurse", "nurse")
    custom = sessions.enroll_terminal(
        admin, "opd-custom-1", terminal_type="OPD_DOC", department_code="CARDIO"
    )
    assert custom.terminal_code == "opd-custom-1"
    with pytest.raises(DomainError) as exc:
        sessions.enroll_terminal(admin, "OPD-CUSTOM-1", terminal_type="OPD_DOC")
    assert exc.value.code == "TERMINAL_EXISTS" and exc.value.status_code == 409
    with pytest.raises(DomainError) as exc:
        sessions.enroll_terminal(admin, "BAD-1", terminal_type="UNKNOWN")
    assert exc.value.code == "INVALID_TERMINAL_TYPE"
    with pytest.raises(DomainError) as exc:
        sessions.enroll_terminal(nurse, "NURSE-X", terminal_type="NURSE_STATION")
    assert exc.value.status_code == 403


def test_role_terminal_isolation_and_ticket_hash_only():
    nurse = make_user("iso_nurse", "nurse")
    with pytest.raises(DomainError) as exc:
        sessions.create_workstation_session(nurse, "KIOSK-01")
    assert exc.value.code == "WORKSTATION_ISOLATION_VIOLATION"
    with pytest.raises(DomainError) as exc:
        sessions.create_workstation_session(None, "OPD-01")
    assert exc.value.code == "TERMINAL_FORBIDDEN"
    with pytest.raises(DomainError) as exc:
        sessions.create_workstation_session(nurse, "OPD-01")
    assert exc.value.code == "TERMINAL_FORBIDDEN"

    dto = sessions.create_workstation_session(nurse, "NURSE-01", department_code="CARDIO")
    assert dto.sse_ticket and len(dto.sse_ticket) >= 32
    assert dto.ttl_seconds <= 28800 and dto.ttl_seconds >= 300
    session = WorkstationSession.objects.get(pk=dto.session_id)
    assert session.session_token == hashlib.sha256(dto.sse_ticket.encode()).hexdigest()
    assert dto.sse_ticket not in session.session_token
    assert sessions.resolve_active_session(dto.sse_ticket).id == session.id
    assert sessions.heartbeat_session(dto.session_id, dto.sse_ticket, staff_user=nurse).ok is True

    replaced = sessions.create_workstation_session(nurse, "NURSE-01", department_code="CARDIO")
    assert replaced.session_id != dto.session_id
    with pytest.raises(DomainError) as exc:
        sessions.resolve_active_session(dto.sse_ticket)
    assert exc.value.code == "SESSION_REVOKED"

    public = sessions.create_workstation_session(None, "QUEUE-01")
    assert public.staff_id is None and public.active_role == ""
    revoked = sessions.revoke_session(nurse, replaced.session_id, "shift_end")
    assert revoked.revoked_at is not None
    with pytest.raises(DomainError) as exc:
        sessions.resolve_active_session(replaced.sse_ticket)
    assert exc.value.code == "SESSION_REVOKED"


def test_public_sanitizer_whitelist_masking_and_zero_pii():
    assert mask_patient_name("") == ""
    assert mask_patient_name("张") == "*"
    assert mask_patient_name("张三") == "张*"
    assert mask_patient_name("张建国") == "张*国"
    assert mask_patient_name("欧阳娜娜") == "欧**娜"
    assert mask_patient_name("张*国") == "张*国"
    assert mask_patient_name("张*") == "张*"
    assert {"phone", "id_card", "diagnosis", "allergies", "chief_complaint", "item_name"} <= set(
        PUBLIC_FORBIDDEN_FIELDS
    )

    raw = {
        "patient_name": "张建国",
        "phone": "13800009999",
        "id_card": "110101199001011234",
        "patient_no": "P-0001",
        "encounter_no": "E-0001",
        "diagnosis": "高血压",
        "allergies": "青霉素",
        "chief_complaint": "头晕",
        "item_name": "阿莫西林",
        "ticket_no": "A012",
        "department_code": "CARDIO",
        "room_code": "3诊室<svg>",
        "status": "called",
        "nested": {"deep": {"phone": "13900009999"}},
    }
    out = sanitize_public_payload("QUEUE_CALLED", raw)
    assert out is not None
    assert set(out) <= set(QUEUE_PUBLIC_FIELDS)
    assert out["ticket_no"] == "A012" and out["masked_name"] == "张*国"
    assert out["room_or_window"] == ""
    serialized = json.dumps(out, ensure_ascii=False)
    for secret in ("张建国", "13800009999", "110101199001011234", "高血压", "阿莫西林"):
        assert secret not in serialized
    assert sanitize_public_payload("UNKNOWN_EVENT", raw) is None

    pharmacy = sanitize_public_payload(
        "PHARMACY_CALLED",
        {"patient_name": "李四", "pickup_no": "Y009", "window_code": "2号窗", "phone": "137"},
    )
    assert set(pharmacy) <= set(PHARMACY_PUBLIC_FIELDS)
    assert pharmacy["pickup_no"] == "Y009" and pharmacy["masked_name"] == "李*"
    assert "137" not in json.dumps(pharmacy, ensure_ascii=False)
    assert PUBLIC_ALLOWED_EVENTS >= {"QUEUE_CALLED", "PHARMACY_CALLED"}

    with pytest.raises(DomainError) as exc:
        assert_public_payload_clean("QUEUE_CALLED", {"ticket_no": "A1", "phone": "1"})
    assert exc.value.code == "PUBLIC_PII_POLICY_VIOLATION"
    with pytest.raises(DomainError):
        assert_public_payload_clean("QUEUE_CALLED", {"ticket_no": "A1", "masked_name": "张三"})
    # 深层/大小写变体模糊输入均不泄露
    for key in ("Patient_Name", "PHONE", "Id_Card", "diagnosis", "__proto__"):
        payload = {"ticket_no": "B001", "patient_name": "王小明", key: "SECRET-VALUE"}
        result = sanitize_public_payload("QUEUE_CALLED", payload)
        assert "SECRET-VALUE" not in json.dumps(result, ensure_ascii=False)
        assert "王小明" not in json.dumps(result, ensure_ascii=False)


def test_public_board_projection_idempotent_and_anonymous_read():
    Department.objects.create(code="CARDIO", name="心内科")
    source_id = uuid.uuid4()
    payload = {
        "patient_name": "张建国", "ticket_no": "A012", "department_code": "CARDIO",
        "room_code": "3诊室", "status": "CALLED", "phone": "13800009999",
        "diagnosis": "高血压",
    }
    routing = {"target_terminal_types": ["QUEUE_SCREEN", "KIOSK"], "department_code": "CARDIO"}
    event = publisher.project_outbox_event(source_id, "QUEUE_CALLED", payload, routing)
    assert event.is_public_safe is True
    assert set(event.safe_payload) <= set(QUEUE_PUBLIC_FIELDS)
    assert event.safe_payload["masked_name"] == "张*国"
    again = publisher.project_outbox_event(source_id, "QUEUE_CALLED", payload, routing)
    assert again.seq == event.seq
    assert RealtimeEvent.objects.filter(source_event_id=source_id).count() == 1
    projection = PublicBoardProjection.objects.get(board_type="QUEUE")
    assert projection.masked_name == "张*国" and projection.ticket_no == "A012"
    assert projection.source_event_id == source_id
    names = {f.name for f in PublicBoardProjection._meta.get_fields()}
    assert not (names & {"phone", "id_card", "patient_no", "diagnosis", "allergies"})

    publisher.project_outbox_event(
        uuid.uuid4(), "PHARMACY_CALLED",
        {"patient_name": "李四", "pickup_no": "Y009", "window_code": "2号窗"},
        {"target_terminal_types": ["PHARMACY_SCREEN"]},
    )
    assert PublicBoardProjection.objects.filter(board_type="PHARMACY").count() == 1

    client = APIClient()
    resp = client.get("/api/v3/realtime/public/queue-board")
    assert resp.status_code == 200
    assert resp["Cache-Control"] == "no-store"
    assert resp["X-Content-Type-Options"] == "nosniff"
    item = resp.data["items"][0]
    assert set(item) <= set(QUEUE_PUBLIC_FIELDS)
    assert item["masked_name"] == "张*国" and item["ticket_no"] == "A012"
    assert "13800009999" not in json.dumps(resp.data, ensure_ascii=False)
    assert client.get("/api/v3/realtime/public/queue-board?limit=101").status_code == 422
    assert client.get("/api/v3/realtime/public/queue-board?date=bad").status_code == 422
    pharmacy_resp = client.get("/api/v3/realtime/public/pharmacy-board")
    assert pharmacy_resp.status_code == 200
    assert set(pharmacy_resp.data["items"][0]) <= set(PHARMACY_PUBLIC_FIELDS)
    assert pharmacy_resp.data["items"][0]["pickup_no"] == "Y009"


@pytest.mark.django_db(transaction=False)
def test_receipts_require_real_session_then_delivered_then_acked():
    nurse = make_user("rcpt_nurse", "nurse", department_code="CARDIO")
    admin = make_user("rcpt_admin", "sys_admin")
    doc = make_user("rcpt_doc", "outpatient_doc")
    nurse_session = sessions.create_workstation_session(
        nurse, "NURSE-01", department_code="CARDIO"
    )
    admin_session = sessions.create_workstation_session(admin, "ADMIN-01", department_code="OPS")
    doc_session = sessions.create_workstation_session(doc, "OPD-01", department_code="CARDIO")
    event = make_event(target_roles=["nurse"], department_code="CARDIO", priority="STAT")
    other_dept_event = make_event(target_roles=["nurse"], department_code="SURG", priority="STAT")

    bad_cases = [
        (nurse, event.seq, None),
        (nurse, event.seq, str(doc_session.session_id)),
        (admin, event.seq, nurse_session.session_id),
        (admin, event.seq, admin_session.session_id),
        (nurse, other_dept_event.seq, nurse_session.session_id),
        (admin, event.seq, doc_session.session_id),
    ]
    for actor, seq, sid in bad_cases:
        with pytest.raises(DomainError) as exc:
            receipts.record_delivery_receipt(actor, seq, sid, "DELIVERED")
        assert exc.value.status_code == 403 and exc.value.code != "OK"

    public = sessions.create_workstation_session(None, "QUEUE-01")
    with pytest.raises(DomainError) as exc:
        receipts.record_delivery_receipt(nurse, event.seq, public.session_id, "DELIVERED")
    assert exc.value.code == "PUBLIC_TERMINAL_RECEIPT_FORBIDDEN"

    with pytest.raises(DomainError) as exc:
        receipts.record_delivery_receipt(nurse, event.seq, nurse_session.session_id, "ACKED")
    assert exc.value.status_code == 409

    # 过期会话 403
    WorkstationSession.objects.filter(pk=nurse_session.session_id).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    with pytest.raises(DomainError) as exc:
        receipts.record_delivery_receipt(nurse, event.seq, nurse_session.session_id, "DELIVERED")
    assert exc.value.status_code == 403
    WorkstationSession.objects.filter(pk=nurse_session.session_id).update(
        expires_at=timezone.now() + timedelta(hours=1)
    )

    delivered = receipts.record_delivery_receipt(
        nurse, event.seq, nurse_session.session_id, "DELIVERED"
    )
    assert delivered.created is True and delivered.receipt_type == "DELIVERED"
    assert realtime_facade.verify_event_delivered(event.seq, nurse.id) is True
    repeat = receipts.record_delivery_receipt(
        nurse, event.seq, nurse_session.session_id, "DELIVERED"
    )
    assert repeat.created is False and repeat.id == delivered.id
    acked = receipts.record_delivery_receipt(
        nurse, event.seq, nurse_session.session_id, "ACKED"
    )
    assert acked.created is True and acked.acked is True and acked.acked_at is not None
    assert realtime_facade.verify_event_acked(event.seq, nurse.id) is True
    assert EventDeliveryReceipt.objects.filter(event=event, session_id=nurse_session.session_id).count() == 2
    assert AuditLog.objects.filter(action__in=["RECEIPT_DELIVERED", "CRITICAL_RECEIPT_ACKED"]).count() >= 2

    api_client = APIClient()
    resp = api_client.post(
        "/api/v3/realtime/receipts",
        {"event_seq": event.seq},
        format="json",
        **auth_header(nurse),
    )
    assert resp.status_code == 403 and resp.data["code"] == "RECEIPT_SESSION_REQUIRED"


def test_event_routing_replay_sse_frames_and_asgi_errors():
    nurse = make_user("sse_nurse", "nurse", department_code="CARDIO")
    doc = make_user("sse_doc", "outpatient_doc", department_code="CARDIO")
    nurse_session = sessions.create_workstation_session(
        nurse, "NURSE-01", department_code="CARDIO"
    )
    doc_session = sessions.create_workstation_session(doc, "OPD-01", department_code="CARDIO")
    pub_session = sessions.create_workstation_session(None, "QUEUE-01")
    pharm_session = sessions.create_workstation_session(None, "PHARM-DISP-01")

    ev1 = make_event(target_roles=["nurse"], department_code="CARDIO")
    ev2 = make_event(target_roles=["outpatient_doc"], department_code="CARDIO")
    ev3 = make_event(target_roles=["nurse"], department_code="SURG")
    pub_event = publisher.project_outbox_event(
        uuid.uuid4(), "QUEUE_CALLED",
        {"patient_name": "张建国", "ticket_no": "A100", "phone": "13800001111"},
        {"target_terminal_types": ["QUEUE_SCREEN", "KIOSK"]},
    )
    pharmacy_event = publisher.project_outbox_event(
        uuid.uuid4(), "PHARMACY_CALLED",
        {"patient_name": "李四", "pickup_no": "Y100", "window_code": "1号窗"},
        {"target_terminal_types": ["PHARMACY_SCREEN"]},
    )
    assert hub.event_matches_session(ev1, nurse_session) is True
    assert hub.event_matches_session(ev1, doc_session) is False
    assert hub.event_matches_session(ev3, nurse_session) is False
    assert hub.event_matches_session(ev2, doc_session) is True
    assert hub.event_matches_session(pub_event, pub_session) is True
    assert hub.event_matches_session(pub_event, pharm_session) is False
    assert hub.event_matches_session(pub_event, nurse_session) is False
    assert hub.event_matches_session(pharmacy_event, pharm_session) is True
    assert hub.event_matches_session(ev1, pub_session) is False

    public_payload = hub.serialize_event_for_session(pub_event, pub_session)
    assert public_payload is not None
    assert set(public_payload["safe_payload"]) <= set(QUEUE_PUBLIC_FIELDS)
    assert "13800001111" not in json.dumps(public_payload, ensure_ascii=False)
    assert "张建国" not in json.dumps(public_payload, ensure_ascii=False)
    assert "aggregate_id" not in public_payload and "target_roles" not in public_payload

    assert hub.parse_last_event_id(None) == 0
    assert hub.parse_last_event_id("7") == 7
    for bad in ("-1", "abc", "1.5"):
        with pytest.raises(DomainError) as exc:
            hub.parse_last_event_id(bad)
        assert exc.value.code == "INVALID_LAST_EVENT_ID" and exc.value.status_code == 400

    frame = hub.format_sse_event(hub.serialize_event_for_session(ev1, nurse_session))
    assert frame.startswith(f"id: {ev1.seq}\nevent: CRITICAL_VALUE_CREATED\ndata: ")
    assert frame.endswith("\n\n")
    data = json.loads(frame.split("data: ", 1)[1].strip())
    assert data["seq"] == ev1.seq

    replayed = hub.recent_events_for_session(nurse_session, after_seq=ev1.seq, limit=50)
    assert all(item["seq"] > ev1.seq for item in replayed["events"])
    assert all(item["seq"] not in {ev2.seq, ev3.seq, pub_event.seq} for item in replayed["events"])
    before = hub.recent_events_for_session(nurse_session, after_seq=0, limit=50)
    seqs = [item["seq"] for item in before["events"]]
    assert ev1.seq in seqs and pub_event.seq not in seqs and ev3.seq not in seqs

    async def collect_and_keepalive():
        gen = hub.sse_stream_generator(
            nurse_session, ev1.seq, keepalive_seconds=0, poll_interval=0, max_cycles=1
        )
        frames = await anext(gen)
        assert "event: connected" in frames
        assert json.loads(frames.split("data: ", 1)[1].strip())["terminal_code"] == "NURSE-01"
        assert [chunk async for chunk in gen] == [": keepalive\n\n"]

    run_stream_test(collect_and_keepalive())

    sent: list[dict] = []

    async def fake_send(message):
        sent.append(message)

    async def call_without_ticket():
        scope = {"type": "http", "path": "/api/v3/realtime/stream", "query_string": b"", "headers": []}
        await handle_stream(scope, None, fake_send)

    run_stream_test(call_without_ticket())
    assert sent[0]["status"] == 401
    body = json.loads(sent[1]["body"].decode())
    assert body["code"] == "SSE_TICKET_INVALID"


def test_http_api_session_cookie_heartbeat_terminals_and_board():
    admin = make_user("api_admin")
    nurse = make_user("api_nurse", "nurse", department_code="IPD")
    client = APIClient()
    headers = auth_header(admin)
    enrolled = client.post(
        "/api/v3/realtime/terminals/enroll",
        {"terminal_code": "API-KIOSK-1", "name": "API自助机", "terminal_type": "KIOSK"},
        format="json",
        **headers,
    )
    assert enrolled.status_code == 201
    assert client.get("/api/v3/realtime/terminals", **headers).status_code == 200
    assert client.get("/api/v3/realtime/terminals", **auth_header(nurse)).status_code == 403

    nurse_headers = auth_header(nurse)
    resp = client.post(
        "/api/v3/realtime/sessions",
        {"terminal_code": "NURSE-01", "department_code": "IPD"},
        format="json",
        **nurse_headers,
    )
    assert resp.status_code == 201
    assert resp.data["terminal_code"] == "NURSE-01"
    assert resp.cookies["dawn_sse_ticket"].value == resp.data["sse_ticket"]
    morsel = resp.cookies["dawn_sse_ticket"]
    assert morsel["httponly"] and morsel["samesite"] == "Lax"
    assert resp.data["sse_ticket"] != nurse_headers["HTTP_AUTHORIZATION"].split()[1]

    anon = APIClient()
    pub_resp = anon.post(
        "/api/v3/realtime/sessions", {"terminal_code": "KIOSK-01"}, format="json"
    )
    assert pub_resp.status_code == 201 and pub_resp.data["staff_id"] is None
    bad_pub = anon.post(
        "/api/v3/realtime/sessions",
        {"terminal_code": "KIOSK-01"},
        format="json",
        **nurse_headers,
    )
    assert bad_pub.status_code == 403
    assert bad_pub.data["code"] == "WORKSTATION_ISOLATION_VIOLATION"

    hb = client.post(
        "/api/v3/realtime/heartbeat",
        {"session_id": resp.data["session_id"]},
        format="json", **nurse_headers,
    )
    assert hb.status_code == 200 and hb.data["ok"] is True

    event = make_event(target_roles=["nurse"], department_code="IPD")
    recent = client.get(
        f"/api/v3/realtime/events/recent?after_seq=0&limit=20",
        HTTP_X_SSE_TICKET=resp.data["sse_ticket"],
        **nurse_headers,
    )
    assert recent.status_code == 200
    seqs = [item["seq"] for item in recent.data["events"]]
    assert event.seq in seqs
