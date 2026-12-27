"""真实 HTTP 渠道适配器 HMAC 请求、验签推进退费与无渠道终态保持待确认回归测试。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import pytest
from django.test import override_settings

from apps.billing import facade
from apps.billing.models import RefundTransaction
from apps.billing.services.channel_adapter import (
    StaticChannelAdapter, clear_channel_adapters, register_channel_adapter,
    sign_channel_payload, verify_channel_signature,
)
from .helpers import key, make_catalog, setup_billing

SECRET = "http-channel-hmac-secret-for-test"


class _ChannelHandler(BaseHTTPRequestHandler):
    secret = SECRET
    seen: list[tuple[str, dict]] = []

    def log_message(self, *args):  # noqa: D401 - silence test server
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        assert verify_channel_signature(body, secret=self.secret, consume_nonce=False)
        type(self).seen.append((self.path, body))
        if self.path.endswith("/refund/submit"):
            payload = {
                "status": "ACCEPTED", "channel_refund_no": "CH-HTTP-0001",
                "original_txn_no": body["original_txn_no"], "amount": body["amount"],
            }
        else:
            payload = {
                "status": "REFUNDED", "channel_refund_no": "CH-HTTP-0001",
                "original_txn_no": body["original_txn_no"], "amount": body["amount"],
            }
        payload = {**payload, **sign_channel_payload(self.secret, payload)}
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.mark.django_db(transaction=True)
def test_http_channel_adapter_submits_and_queries_to_success():
    ctx = setup_billing("chhttp")
    make_catalog("DRUG-HTTP", "50.00", "DRUG")
    charge = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=str(uuid4()),
        charge_kind="DRUG", catalog_code="DRUG-HTTP", qty="1",
        idempotency_key=key("chhttp-charge"), actor=ctx["admin"],
    )
    refund = facade.request_refund(
        charge_item_id=charge["charge_item_id"], amount="50.00",
        breakdown={"self_pay": "50.00"}, refund_idempotency_key=key("chhttp-refund"),
        actor=ctx["admin"],
    )
    _ChannelHandler.seen = []
    _ChannelHandler.secret = SECRET
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ChannelHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        with override_settings(BILLING_CHANNEL_HMAC_SECRET=SECRET, BILLING_CHANNEL_BASE_URL=base_url):
            submitted = facade.submit_refund(refund_id=refund["refund_id"], actor=ctx["admin"])
            assert submitted["status"] == "SUBMITTED"
            assert submitted["channel_refund_no"] == "CH-HTTP-0001"
            done = facade.query_refund(refund_id=refund["refund_id"], actor=ctx["admin"])
            assert done["status"] == "SUCCESS"
            assert done["freeze_state"] == "CAPTURED"
            assert [path for path, _body in _ChannelHandler.seen] == [
                "/refund/submit", "/refund/query",
            ]
            assert _ChannelHandler.seen[0][1]["original_txn_no"] == charge["charge_item_id"]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.django_db(transaction=True)
def test_registered_adapter_works_and_unconfigured_or_pending_never_fakes_success():
    ctx = setup_billing("chpend")
    make_catalog("DRUG-PEND", "20.00", "DRUG")
    charge = facade.post_charge(
        encounter_id=ctx["encounter_id"], source_type="ORDER", source_id=str(uuid4()),
        charge_kind="DRUG", catalog_code="DRUG-PEND", qty="1",
        idempotency_key=key("chpend-charge"), actor=ctx["admin"],
    )
    refund = facade.request_refund(
        charge_item_id=charge["charge_item_id"], amount="20.00",
        breakdown={"self_pay": "20.00"}, refund_idempotency_key=key("chpend-refund"),
        actor=ctx["admin"],
    )
    clear_channel_adapters()
    with override_settings(BILLING_CHANNEL_HMAC_SECRET="", BILLING_CHANNEL_BASE_URL=""):
        pending = facade.submit_refund(refund_id=refund["refund_id"], actor=ctx["admin"])
        assert pending["status"] == "REQUESTED" and pending.get("pending") is True
        assert facade.query_refund(
            refund_id=refund["refund_id"], actor=ctx["admin"],
        )["status"] == "REQUESTED"
    register_channel_adapter(StaticChannelAdapter(refund_submit=lambda row, payload: {
        "status": "ACCEPTED", "channel_refund_no": "CH-REG-0001",
    }))
    try:
        with override_settings(BILLING_CHANNEL_HMAC_SECRET=SECRET, BILLING_CHANNEL_BASE_URL=""):
            accepted = facade.submit_refund(refund_id=refund["refund_id"], actor=ctx["admin"])
            assert accepted["status"] == "SUBMITTED"
            with pytest.raises(facade.DomainError) as exc:
                facade.query_refund(
                    refund_id=refund["refund_id"], actor=ctx["admin"],
                    adapter=StaticChannelAdapter(refund_query=lambda row, payload: {
                        "status": "PENDING",
                    }),
                )
            assert exc.value.code == "BILL_EXTERNAL_UNKNOWN" and exc.value.status_code == 202
            row = RefundTransaction.objects.get(pk=refund["refund_id"])
            assert row.status == "RECONCILING" and row.status != "SUCCESS"
    finally:
        clear_channel_adapters()
