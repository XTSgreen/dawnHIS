"""HL7 JSON 全别名入站不触发 RawPostDataException 500 回归测试。"""

from __future__ import annotations

import pytest
from rest_framework.test import APIClient

from apps.interop_research.tests.helpers import make_sender, setup_interop

RAW_MSG = "MSH|^~\\&|LIS|LAB|DAWN|HIS|20260101120000||ADT^A08|CTRL-REG-1|P|2.5.1\r"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "field", ["raw_payload", "raw", "raw_message", "message", "payload", "body"]
)
def test_anonymous_json_ingest_all_aliases_returns_401_not_500(field):
    client = APIClient()
    response = client.post(
        "/api/v3/hl7/ingest", {field: RAW_MSG}, format="json",
    )
    assert response.status_code == 401, response.content
    assert response.json()["error_code"] == "HL7_AUTH_REQUIRED"


@pytest.mark.django_db(transaction=True)
def test_trusted_proxy_cert_failure_json_ingest_returns_403_not_500():
    client = APIClient()
    response = client.post(
        "/api/v3/hl7/ingest",
        {"raw_payload": RAW_MSG},
        format="json",
        HTTP_X_CLIENT_CERT_VERIFIED="FAILED",
        HTTP_X_CLIENT_CERT_FINGERPRINT="fp-reg-unknown",
        REMOTE_ADDR="127.0.0.1",
    )
    assert response.status_code == 403, response.content
    assert response.json()["error_code"] == "HL7_SENDER_UNTRUSTED"


@pytest.mark.django_db(transaction=True)
def test_trusted_json_raw_payload_ingest_succeeds():
    ctx = setup_interop("hl7reg")
    sender = make_sender(ctx, code="HL7REG", fingerprint="fp-hl7reg")
    client = APIClient()
    response = client.post(
        "/api/v3/hl7/ingest",
        {"raw_payload": RAW_MSG, "sender_code": "HL7REG"},
        format="json",
        HTTP_X_CLIENT_CERT_VERIFIED="SUCCESS",
        HTTP_X_CLIENT_CERT_FINGERPRINT=sender.cert_fingerprint,
        REMOTE_ADDR="127.0.0.1",
    )
    assert response.status_code in (200, 422), response.content
    assert response.json().get("error_code") != "HL7_AUTH_REQUIRED"
