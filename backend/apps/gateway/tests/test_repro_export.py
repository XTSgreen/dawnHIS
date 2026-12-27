"""零 PII 合成复现包导出器隐私安全与负例测试。"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from io import StringIO
from pathlib import Path
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from apps.gateway.services.repro_export import (
    LocalEntityMapper,
    assert_zero_pii_leakage,
    export_repro_bundle,
    scan_for_pii_leakage,
    validate_repro_whitelist,
)
from apps.kernel.models import AuditLog, OutboxEvent
from dawn_his.exceptions import DomainError

UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")


def _make_case(prefix: str, *, detail_status: str = "ACTIVE") -> dict:
    from uuid import uuid4

    rid = str(uuid4())
    patient_id, encounter_id = str(uuid4()), str(uuid4())
    order_id, staff_id, terminal_id = str(uuid4()), str(uuid4()), str(uuid4())
    base = timezone.now().replace(microsecond=0)
    name, id_card, phone = f"{prefix}张三测试", "110101199001011234", "13800138000"
    mrn, complaint = "MRN-20261234", "胸痛三天"
    AuditLog.objects.create(
        chain_id=f"chain-{prefix}", seq=1, prev_hash="GENESIS", entry_hash="a" * 64,
        actor_id=staff_id, actor_name=name, actor_role="outpatient_doc",
        action="ORDER_ACTIVATED", resource_type="clinical_order", resource_id=order_id,
        result="SUCCESS", detail_json={
            "request_id": rid, "correlation_id": rid,
            "patient_id": patient_id, "patient_name": name,
            "encounter_id": encounter_id, "order_id": order_id,
            "staff_id": staff_id, "terminal_id": terminal_id,
            "department_code": "ED",
            "chief_complaint": complaint, "id_card": id_card, "phone": phone,
            "mrn": mrn, "birth_date": "1990-01-01",
            "break_glass_reason": "紧急抢救授权说明原文",
            "raw_body": "原始请求体自由文本内容",
            "status": detail_status, "order_type": "MED", "priority": "ROUTINE",
        },
        created_at=base,
    )
    OutboxEvent.objects.create(
        topic="OrderActivated", aggregate_type="clinical_order", aggregate_id=order_id,
        payload_json={
            "request_id": rid, "patient_id": patient_id, "encounter_id": encounter_id,
            "order_id": order_id, "patient_name": name, "chief_complaint": complaint,
            "id_card": id_card, "phone": phone, "mrn": mrn,
            "status": "PUBLISHED", "order_type": "MED", "priority": "STAT",
            "retry_count": 99, "unknown_raw_body": "不应导出的原始载荷",
        },
        status=OutboxEvent.STATUS_PUBLISHED, retry_count=2,
        available_at=base, created_at=base + timedelta(milliseconds=125),
    )
    return {
        "request_id": rid, "base": base,
        "secrets": [rid, patient_id, encounter_id, order_id, staff_id, terminal_id,
                    name, id_card, phone, mrn, complaint, "1990-01-01",
                    "紧急抢救授权说明原文", "原始请求体自由文本内容", "不应导出的原始载荷"],
    }


@pytest.mark.django_db(transaction=True)
def test_export_repro_bundle_strips_all_pii_and_renumbers_entities():
    case = _make_case("p1")
    bundle = export_repro_bundle(request_id=case["request_id"])
    assert bundle["schema_version"] == "repro_bundle_v1"
    assert bundle["code_version"] == "3.1.0"
    assert bundle["request_ref"] == "REQ-1"
    assert set(bundle) == {"schema_version", "code_version", "request_ref", "timeline"}
    timeline = bundle["timeline"]
    assert len(timeline) == 2
    assert timeline[0]["seq"] == 1 and timeline[0]["rel_offset_sec"] == "+0.000s"
    assert timeline[1]["seq"] == 2 and timeline[1]["rel_offset_sec"] == "+0.125s"
    assert timeline[0]["source"] == "audit" and timeline[1]["source"] == "outbox"
    assert set(timeline[0]) == {
        "seq", "rel_offset_sec", "source", "module", "event_type", "action",
        "http_status", "error_code", "result", "entity_refs", "safe_attributes",
    }
    assert timeline[0]["entity_refs"]["patient"] == ["P1"]
    assert timeline[0]["entity_refs"]["encounter"] == ["E1"]
    assert timeline[0]["entity_refs"]["order"] == ["O1"]
    assert timeline[0]["entity_refs"]["staff"] == ["U1"]
    assert timeline[0]["entity_refs"]["terminal"] == ["T1"]
    assert timeline[0]["entity_refs"]["department"] == ["D1"]
    assert "ACTIVE" in json.dumps(bundle, ensure_ascii=False)
    raw = json.dumps(bundle, ensure_ascii=False)
    for secret in case["secrets"]:
        assert secret not in raw
    assert UUID_RE.search(raw) is None
    assert DATE_RE.search(raw) is None
    assert PHONE_RE.search(raw) is None
    assert "想" not in raw and "胸痛" not in raw and "张三" not in raw
    assert scan_for_pii_leakage(raw) == []


@pytest.mark.django_db(transaction=True)
def test_unknown_fields_are_hard_rejected_in_extra_event_and_nested_context():
    case = _make_case("unk")
    for bad in (
        {"chief_complaint": "胸痛"},
        {"unknown_raw_body": "xxx"},
        {"safe_attributes": {"patient_name": "张三"}},
        {"status": "胸痛三天"},
    ):
        with pytest.raises(DomainError) as exc:
            export_repro_bundle(request_id=case["request_id"], extra_context=bad)
        assert exc.value.code == "REPRO_UNKNOWN_FIELD_REJECTED"
        assert exc.value.status_code == 400
    assert validate_repro_whitelist({"status": "ACTIVE", "retry_count": 2}) is True
    assert validate_repro_whitelist(case_bundle_shape(), strict=False) is False
    event = {
        "seq": 1, "rel_offset_sec": "+0.000s", "source": "audit", "module": "emr",
        "event_type": "NOTE_SAVED", "action": "NOTE_SAVED", "http_status": 200,
        "error_code": None, "result": "SUCCESS", "entity_refs": {"patient": ["P1"]},
        "safe_attributes": {"status": "ACTIVE"},
    }
    with pytest.raises(DomainError) as exc:
        validate_repro_whitelist({"schema_version": "repro_bundle_v1", "code_version": "3.1.0",
                                  "request_ref": "REQ-1", "timeline": [{**event, "raw_body": "x"}]})
    assert exc.value.code == "REPRO_UNKNOWN_FIELD_REJECTED"
    valid = export_repro_bundle(request_id=case["request_id"],
                                extra_context={"safe_attributes": {"status": "ACTIVE"}})
    assert valid["timeline"][0]["safe_attributes"]["status"] == "ACTIVE"


@pytest.mark.django_db(transaction=True)
def test_status_whitelist_blocks_arbitrary_literals_and_scan_blocks_variants():
    injected = (
        "Alice",
        "2026-12-27T10:11:12Z",
        "prefix_12345678-1234-4234-8234-123456789abc",
    )
    for index, bad in enumerate(injected):
        case = _make_case(f"inj{index}", detail_status=bad)
        bundle = export_repro_bundle(request_id=case["request_id"])
        raw = json.dumps(bundle, ensure_ascii=False)
        assert bad not in raw
        assert "status" not in raw or bad not in bundle["timeline"][0]["safe_attributes"].values()
    assert "ISO_DATE" in scan_for_pii_leakage(
        json.dumps({"x": "2026-12-27T10:11:12Z"}))
    assert "UUID" in scan_for_pii_leakage(
        json.dumps({"x": "prefix_12345678-1234-4234-8234-123456789abc"}))


@pytest.mark.django_db(transaction=True)
def test_recursive_unknown_nested_containers_and_invalid_code_version_rejected():
    case = _make_case("deep")
    event = {
        "seq": 1, "rel_offset_sec": "+0.000s", "source": "audit", "module": "emr",
        "event_type": "NOTE_SAVED", "action": "NOTE_SAVED", "http_status": 200,
        "error_code": None, "result": "SUCCESS", "entity_refs": {"patient": ["P1"]},
        "safe_attributes": {"status": "ACTIVE"},
    }
    bad_events = [
        {**event, "action": {"unknown": "x"}},
        {**event, "module": ["emr"]},
        {**event, "safe_attributes": {"status": {"x": 1}}},
        {**event, "entity_refs": {"patient": [{"nested": "P1"}]}},
    ]
    for bad in bad_events:
        with pytest.raises(DomainError) as exc:
            validate_repro_whitelist({
                "schema_version": "repro_bundle_v1", "code_version": "3.1.0",
                "request_ref": "REQ-1", "timeline": [bad],
            })
        assert exc.value.code == "REPRO_UNKNOWN_FIELD_REJECTED"
        assert exc.value.status_code == 400
    for nested in (
        {"safe_attributes": {"status": {"nested": "ACTIVE"}}},
        {"nested": {"unknown": 1}},
    ):
        with pytest.raises(DomainError) as exc:
            export_repro_bundle(request_id=case["request_id"], extra_context=nested)
        assert exc.value.code == "REPRO_UNKNOWN_FIELD_REJECTED"
        assert exc.value.status_code == 400
    for bad_version in ("3.1.0-bad value", "v1.2", {"x": 1}):
        with pytest.raises(DomainError) as exc:
            export_repro_bundle(request_id=case["request_id"], code_version=bad_version)
        assert exc.value.code == "REPRO_UNKNOWN_FIELD_REJECTED"
        assert exc.value.status_code == 400


def case_bundle_shape() -> dict:
    return {"schema_version": "repro_bundle_v1", "code_version": "3.1.0",
            "request_ref": "REQ-1", "timeline": [
                {"seq": 1, "rel_offset_sec": "+0.000s", "source": "audit",
                 "module": "emr", "event_type": "NOTE_SAVED", "action": "NOTE_SAVED",
                 "http_status": 200, "error_code": None, "result": "SUCCESS",
                 "entity_refs": {"patient": ["P1"]}, "safe_attributes": {},
                 "unknown": "x"}]}


def test_scan_and_assert_block_all_pii_patterns_and_forbidden_literals():
    cases = [
        (json.dumps({"x": "6c1f8e0a-5b2d-4a5c-9d9a-0f0e1d2c3b4a"}), "UUID"),
        (json.dumps({"x": "110101199001011234"}), "ID_CARD"),
        (json.dumps({"x": "110101199001011"}), "ID_CARD"),
        (json.dumps({"x": "13800138000"}), "PHONE"),
        (json.dumps({"x": "patient@example.com"}), "EMAIL"),
        (json.dumps({"x": "MRN-20261234"}), "MRN"),
        (json.dumps({"x": "P123456"}), "MRN"),
        (json.dumps({"x": "2026-12-27"}), "ISO_DATE"),
    ]
    for payload, rule in cases:
        leaks = scan_for_pii_leakage(payload)
        assert rule in leaks
        with pytest.raises(DomainError) as exc:
            assert_zero_pii_leakage(payload)
        assert exc.value.code == "REPRO_PII_LEAK_BLOCKED"
        assert exc.value.status_code == 422
    leaked = scan_for_pii_leakage('{"note":"张三测试"}', forbidden_literals=("张三测试",))
    assert "FORBIDDEN_LITERAL" in leaked
    with pytest.raises(DomainError) as exc:
        assert_zero_pii_leakage('{"note":"张三测试"}', forbidden_literals=("张三测试",))
    assert exc.value.code == "REPRO_PII_LEAK_BLOCKED"
    assert scan_for_pii_leakage('{"schema":"repro_bundle_v1","t":"+0.125s"}') == []


@pytest.mark.django_db(transaction=True)
def test_local_renumbering_is_bundle_scoped_and_not_cross_linkable():
    first = _make_case("iso1")
    second = _make_case("iso2")
    b1 = export_repro_bundle(request_id=first["request_id"])
    b2 = export_repro_bundle(request_id=second["request_id"])
    for bundle, other in ((b1, second), (b2, first)):
        refs = bundle["timeline"][0]["entity_refs"]
        assert refs["patient"] == ["P1"] and refs["encounter"] == ["E1"]
        assert refs["order"] == ["O1"] and refs["staff"] == ["U1"]
        raw = json.dumps(bundle, ensure_ascii=False)
        assert other["request_id"] not in raw
        assert first["secrets"][1] not in b2 and second["secrets"][1] not in b1
    m1, m2 = LocalEntityMapper(), LocalEntityMapper()
    assert m1.map_patient("raw-a") == "P1" and m1.map_patient("raw-b") == "P2"
    assert m1.map("encounter", "raw-e1") == "E1"
    assert m2.map_patient("raw-b") == "P1"
    assert m2.map_department("ED") == "D1"


@pytest.mark.django_db(transaction=True)
def test_management_command_writes_valid_json_and_failure_writes_nothing(tmp_path: Path):
    case = _make_case("cli")
    output = tmp_path / "repro.json"
    call_command("dawn_repro_export", "--request-id", case["request_id"],
                 "-o", str(output), verbosity=0)
    raw = output.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert data["schema_version"] == "repro_bundle_v1"
    assert data["timeline"][0]["entity_refs"]["patient"] == ["P1"]
    assert UUID_RE.search(raw) is None and PHONE_RE.search(raw) is None
    assert DATE_RE.search(raw) is None
    for secret in case["secrets"]:
        assert secret not in raw
    stdout = StringIO()
    call_command("dawn_repro_export", "--request-id", case["request_id"],
                 stdout=stdout, verbosity=0)
    assert json.loads(stdout.getvalue())["request_ref"] == "REQ-1"
    bad = tmp_path / "partial.json"
    with pytest.raises(CommandError):
        call_command("dawn_repro_export", "--request-id", "not-found-rid",
                     "-o", str(bad), verbosity=0)
    assert not bad.exists()


@pytest.mark.django_db(transaction=True)
def test_module_action_event_type_whitelists_and_strict_code_version():
    case = _make_case("closed")
    rid = case["request_id"]
    AuditLog.objects.create(
        chain_id="chain-closed-extra", seq=1, prev_hash="GENESIS", entry_hash="b" * 64,
        actor_id=str(uuid4()), actor_name="测试", actor_role="outpatient_doc",
        action="ORDER_ACTIVATED", resource_type="emr", resource_id=str(uuid4()),
        result="SUCCESS", detail_json={
            "request_id": rid, "module": "alice", "action": "Alice",
            "event_type": "Alice",
        }, created_at=case["base"] + timedelta(seconds=1),
    )
    bundle = export_repro_bundle(request_id=rid, code_version="3.1.0")
    raw = json.dumps(bundle, ensure_ascii=False)
    assert "alice" not in raw and "Alice" not in raw
    assert any(
        event["module"] == "unknown" and event["action"] == "REDACTED_ACTION"
        and event["event_type"] == "unknown.event"
        for event in bundle["timeline"]
    )
    for bad in ("3.1.0-Alice", "3.1.0+build", "3.1.0-bad value"):
        with pytest.raises(DomainError) as exc:
            export_repro_bundle(request_id=case["request_id"], code_version=bad)
        assert exc.value.code == "REPRO_UNKNOWN_FIELD_REJECTED"
        assert exc.value.status_code == 400
    valid = {
        "seq": 1, "rel_offset_sec": "+0.000s", "source": "audit", "module": "emr",
        "event_type": "NOTE_SAVED", "action": "NOTE_SAVED", "http_status": 200,
        "error_code": None, "result": "SUCCESS", "entity_refs": {"patient": ["P1"]},
        "safe_attributes": {"status": "ACTIVE"},
    }
    for field, bad in (("module", "alice"), ("action", "Alice"),
                       ("event_type", "Alice"), ("event_type", "evil.event")):
        with pytest.raises(DomainError) as exc:
            validate_repro_whitelist({
                "schema_version": "repro_bundle_v1", "code_version": "3.1.0",
                "request_ref": "REQ-1", "timeline": [{**valid, field: bad}],
            })
        assert exc.value.code == "REPRO_UNKNOWN_FIELD_REJECTED"


@pytest.mark.django_db(transaction=True)
def test_unknown_action_and_event_type_are_never_passed_through():
    case = _make_case("closed_set")
    rid, base = case["request_id"], case["base"]
    AuditLog.objects.create(
        chain_id="chain-closed-set-audit", seq=1, prev_hash="GENESIS", entry_hash="c" * 64,
        actor_id=str(uuid4()), actor_name="测试", actor_role="outpatient_doc",
        action="PATIENT_ALICE", resource_type="emr", resource_id=str(uuid4()),
        result="SUCCESS", detail_json={
            "request_id": rid, "action": "PATIENT_ALICE", "event_type": "kernel.Alice",
        }, created_at=base + timedelta(seconds=1),
    )
    OutboxEvent.objects.create(
        topic="kernel.Alice", aggregate_type="kernel", aggregate_id=str(uuid4()),
        payload_json={
            "request_id": rid, "action": "PATIENT_ALICE", "event_type": "kernel.Alice",
        }, status=OutboxEvent.STATUS_PUBLISHED, created_at=base + timedelta(seconds=2),
    )
    bundle = export_repro_bundle(request_id=rid)
    raw = json.dumps(bundle, ensure_ascii=False)
    assert "Alice" not in raw and "ALICE" not in raw and "alice" not in raw
    redacted = [
        event for event in bundle["timeline"]
        if event["action"] == "REDACTED_ACTION" and event["event_type"] == "unknown.event"
    ]
    assert len(redacted) == 2
