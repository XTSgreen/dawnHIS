"""本地外设桥 hw_bridge_v1 安全负例与幂等单元测试。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
SIM_DIR = ROOT / "simulator"
if str(SIM_DIR) not in sys.path:
    sys.path.insert(0, str(SIM_DIR))

from hw_bridge_sim import ALL_ACTIONS, HwBridgeEngine  # noqa: E402

HOST = "127.0.0.1:18432"
ORIGIN = "http://localhost:5173"
PAIR_CODE = "DAWN-DEMO-PAIR"


def _engine(**kwargs) -> HwBridgeEngine:
    kwargs.setdefault("port", 18432)
    kwargs.setdefault("pairing_code", PAIR_CODE)
    return HwBridgeEngine(**kwargs)


def _req(engine, method, path, body=None, headers=None):
    h = {"Host": HOST, "Origin": ORIGIN}
    raw = b""
    if body is not None:
        h["Content-Type"] = "application/json"
        if isinstance(body, bytes):
            raw = body
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if headers:
        h.update(headers)
    return engine.handle(method, path, h, raw)


def _pair(engine, actions=("card.read_id",)):
    status, _, payload = _req(
        engine, "POST", "/bridge/v1/pair",
        {"pairing_code": PAIR_CODE, "actions": list(actions)},
    )
    assert status == 200, payload
    token = payload.get("pair_token")
    assert isinstance(token, str) and len(token) >= 32
    return token


def _invoke(engine, token, action, params=None, request_id=None, headers=None):
    body = {"bridge_version": "hw_bridge_v1", "action": action, "params": params or {}}
    if request_id is not None:
        body["request_id"] = request_id
    h = {"Authorization": f"Bearer {token}"}
    if headers:
        h.update(headers)
    return _req(engine, "POST", "/bridge/v1/invoke", body, h)


def _assert_no_wildcard_cors(headers):
    assert headers.get("Access-Control-Allow-Origin") != "*"
    assert all(value != "*" for value in headers.values())


def test_health_pair_and_single_use_token():
    engine = _engine()
    status, headers, health = _req(engine, "GET", "/bridge/v1/health")
    assert status == 200
    assert health["bridge_version"] == "hw_bridge_v1"
    assert health["bound_host"] == "127.0.0.1"
    assert set(ALL_ACTIONS).issubset(set(health["actions"]))
    assert headers.get("Access-Control-Allow-Origin") == ORIGIN
    _assert_no_wildcard_cors(headers)

    token = _pair(engine, ["card.read_id"])
    status, headers, payload = _invoke(engine, token, "card.read_id")
    assert status == 200
    result = payload["result"]
    assert result["masked"] is True and "*" in result["id_no"]
    assert "*" in result["name"]
    assert headers.get("Access-Control-Allow-Origin") == ORIGIN
    _assert_no_wildcard_cors(headers)

    # 一次性令牌已被消费，重放必须 401/403
    replay_status, replay_headers, replay = _invoke(engine, token, "card.read_id")
    assert replay_status in (401, 403)
    assert replay["code"] in ("HW_TOKEN_USED", "HW_TOKEN_INVALID")
    _assert_no_wildcard_cors(replay_headers)


def test_malicious_host_header_rejected():
    engine = _engine()
    status, headers, payload = _req(
        engine, "GET", "/bridge/v1/health", headers={"Host": "evil.com:18432"},
    )
    assert status == 403
    assert payload["code"] == "HW_HOST_REJECTED"
    _assert_no_wildcard_cors(headers)


def test_malicious_origin_rejected_without_wildcard_cors():
    engine = _engine()
    for method, path, body in [
        ("GET", "/bridge/v1/health", None),
        ("POST", "/bridge/v1/pair", {"pairing_code": PAIR_CODE, "actions": ["card.read_id"]}),
        ("OPTIONS", "/bridge/v1/pair", None),
    ]:
        status, headers, payload = _req(
            engine, method, path, body, headers={"Origin": "https://evil.example"},
        )
        assert status == 403
        assert payload["code"] == "HW_ORIGIN_REJECTED"
        assert "Access-Control-Allow-Origin" not in headers
        _assert_no_wildcard_cors(headers)

    status, headers, _ = _req(engine, "OPTIONS", "/bridge/v1/pair", headers={
        "Origin": ORIGIN,
        "Access-Control-Request-Method": "POST",
    })
    assert status == 204
    assert headers.get("Access-Control-Allow-Origin") == ORIGIN
    _assert_no_wildcard_cors(headers)


def test_simple_form_content_types_rejected():
    engine = _engine()
    for content_type in (
        "text/plain",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=demo",
    ):
        raw = f"pairing_code={PAIR_CODE}&actions=card.read_id".encode()
        status, _, payload = _req(
            engine, "POST", "/bridge/v1/pair", raw,
            headers={"Content-Type": content_type},
        )
        assert status == 415, (content_type, payload)
        assert payload["code"] == "HW_CONTENT_TYPE_REJECTED"


def test_action_out_of_scope_rejected():
    engine = _engine()
    token = _pair(engine, ["card.read_id"])
    status, headers, payload = _invoke(
        engine, token, "printer.print_receipt",
        params={"job_type": "RECEIPT", "data": {"ticket": "A001"}},
        request_id="req-scope-001",
    )
    assert status == 403
    assert payload["code"] == "HW_ACTION_NOT_ALLOWED"
    _assert_no_wildcard_cors(headers)


def test_expired_token_rejected():
    now = [1000.0]
    engine = _engine(clock=lambda: now[0], token_ttl=60)
    token = _pair(engine, ["card.read_id"])
    now[0] += 61.0
    status, _, payload = _invoke(engine, token, "card.read_id")
    assert status == 401
    assert payload["code"] == "HW_TOKEN_EXPIRED"


def test_print_receipt_idempotent_by_request_id():
    engine = _engine()
    params = {"job_type": "RECEIPT", "data": {"ticket": "A001", "dept": "内科"}}
    first_token = _pair(engine, ["printer.print_receipt"])
    status, _, first = _invoke(
        engine, first_token, "printer.print_receipt", params, request_id="req-idem-001",
    )
    assert status == 200
    assert first["idempotent_replay"] is False
    assert engine.print_count == 1

    second_token = _pair(engine, ["printer.print_receipt"])
    status2, _, second = _invoke(
        engine, second_token, "printer.print_receipt", params, request_id="req-idem-001",
    )
    assert status2 == 200
    assert second["idempotent_replay"] is True
    assert second["result"] == first["result"]
    assert engine.print_count == 1
    assert engine.action_counts["printer.print_receipt"] == 1

    conflict_token = _pair(engine, ["printer.print_receipt"])
    conflict_status, _, conflict = _invoke(
        engine, conflict_token, "printer.print_receipt",
        {"job_type": "RECEIPT", "data": {"ticket": "A999"}},
        request_id="req-idem-001",
    )
    assert conflict_status == 409
    assert conflict["code"] == "HW_REQUEST_ID_CONFLICT"
    assert engine.print_count == 1


def test_invoke_envelope_contains_standard_fields():
    engine = _engine()
    token = _pair(engine, ["card.read_id"])
    status, _, payload = _invoke(
        engine, token, "card.read_id", request_id="req-envelope-001",
    )
    assert status == 200
    assert payload["ok"] is True
    assert payload["bridge_version"] == "hw_bridge_v1"
    assert payload["action"] == "card.read_id"
    assert payload["request_id"] == "req-envelope-001"
    assert payload["simulated"] is True
    assert isinstance(payload["result"], dict)


def test_expired_entries_pruned_and_cache_bounded(monkeypatch):
    import hw_bridge_sim as sim

    now = [1000.0]
    engine = _engine(clock=lambda: now[0], token_ttl=30, idem_ttl=30)
    token = _pair(engine, ["printer.print_receipt"])
    status, _, _ = _invoke(
        engine, token, "printer.print_receipt",
        {"job_type": "RECEIPT", "data": {"ticket": "A001"}}, request_id="req-exp-1",
    )
    assert status == 200
    assert len(engine._tokens) == 1
    assert len(engine._idempotency_cache) == 1
    now[0] += 31
    engine._prune_expired()
    assert engine._tokens == {}
    assert engine._idempotency_cache == {}

    monkeypatch.setattr(sim, "MAX_TOKENS", 3)
    monkeypatch.setattr(sim, "MAX_IDEMPOTENCY_ENTRIES", 3)
    bounded = _engine()
    for index in range(8):
        pair_token = _pair(bounded, ["printer.print_receipt"])
        status, _, payload = _invoke(
            bounded, pair_token, "printer.print_receipt",
            {"job_type": "RECEIPT", "data": {"ticket": f"T{index}"}},
            request_id=f"req-bound-{index}",
        )
        assert status == 200 and payload["ok"] is True
        assert len(bounded._tokens) <= 3
        assert len(bounded._idempotency_cache) <= 3
    assert bounded._idempotency is bounded._idempotency_cache
