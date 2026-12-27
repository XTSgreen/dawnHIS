"""仅演示模式开放的模拟身份证读卡器：签发短期、绑定设备指纹的身份令牌。"""

from __future__ import annotations

import hashlib
import time
from datetime import date, datetime, timezone as dt_timezone

import jwt
from django.conf import settings

from .common import digest, error, text_value, token_hash

ISSUER = "dawn-his.identity-verifier"
AUDIENCE = "dawn-his.patient-resource"
DEMO_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA2eCbyLVxXAbfxbf0zTHL
c+8z5bjo/TyIJNiPBlugQUxDyenfKI8UTBigjmxgp3Ft955c3cnxNLqaZl4kVtMJ
WirPQfGu91oKrl+Oi86j29Te7f2IcfJSl5urFX16OTRybPegOz2D7/NzeSTR6DIm
sKCtawVV7jD2gotBEYAujdvfxQiR88aLutTdmJjLf2N4QawcXgp2Z2YwPqAlaBws
fASa8nliF3duwvR9BkOG7Jzy43fnoVwYkMl853c5bs9AxVIGTSeo8O2J7YfvR03L
CRFR1SoBhbSja/F7hOW8EmQufFxTPCGQ6Aac+wmL7uJTNWNR+qUbxZhY9/Se5Q3W
3QIDAQAB
-----END PUBLIC KEY-----
"""
DEMO_PRIVATE_KEY = """-----BEGIN PRIVATE KEY-----
MIIEvwIBADANBgkqhkiG9w0BAQEFAASCBKkwggSlAgEAAoIBAQDZ4JvItXFcBt/F
t/TNMctz7zPluOj9PIgk2I8GW6BBTEPJ6d8ojxRMGKCObGCncW33nlzdyfE0uppm
XiRW0wlaKs9B8a73WgquX46LzqPb1N7t/Yhx8lKXm6sVfXo5NHJs96A7PYPv83N5
JNHoMiawoK1rBVXuMPaCi0ERgC6N29/FCJHzxou61N2YmMt/Y3hBrBxeCnZnZjA+
oCVoHCx8BJryeWIXd27C9H0GQ4bsnPLjd+ehXBiQyXzndzluz0DFUgZNJ6jw7Ynt
h+9HTcsJEVHVKgGFtKNr8XuE5bwSZC58XFM8IZDoBpz7CYvu4lM1Y1H6pRvFmFj3
9J7lDdbdAgMBAAECggEAYYmO1CR+Mh+Vr/Lxcab4GNeeGRpVm4Csxin4pXUBYhod
QtgjIgojoQlpXzkfb/Z0r2TC2DtecyeSlX9Rr1jcl/QQQspKdMtneramnuoMKw66
GjrlCXXdCagTyBQbUl6rVyLoJX0dgp8vM62LFvLUpT/ZQs7psC9VPA3RPF9w9+oB
1HlZpSD/RYrjMxW9XTEPrqkOy2WBuX3NynA7AVZY2kFmIFJOG5lz5/Wn2UZqkg2w
glFuWKHQcP32rsM3RV6WhXoQxfnS8Y3V5mZ1Xx7MwZnOyB9dEpUWp/tIh0xtGJSU
CyQDQBbtKZddMq5Wywbs3dFPucgtM1PZejI7OVt2lQKBgQD+N9Qs6PTJaiEFULOd
3i8Fyqs8+Z/Tx0930YphcfSCXvQrKtyEDTDfhpjmyN2gozpOArRzPylPu5Gacozv
ZawUVSiuDeg60gL1ow2KgopXMuX4MX7UmPUu26TCpaX3k9ugvFkEPDNy6jXKPZxo
ilxKPkNqI4x8itc5iwNMWPoNcwKBgQDbZ5HTxkY3SSdLm289QgFICOXCHStkIfkl
nbHw3f/bUhHobk14L+vwnBcKU13kDH70JCJf3oKqpxvX6Ow52nTssDyyJXwQoavS
JQHefEmKJzUpwQC4LUolfeXgwGwHbZ4KFVlCzOs30stCE/q93gVnQZrM/98nyg3k
ZYUNPBV2bwKBgQDB12gd5nPgsOAE4YhUM/q++86ea+kG3s8lmc1eiDncvvKHh+Ml
fblqd4NXVopH1q66lS1rQxoJBgj8L6RvVqNjzZt7PHd7gm9nRbEpkGhUHSdlnLgM
+6TY2fpDwXNP2Jp7caKerBi+4v+o+lmtDPNaWSemYvzYajW6Vtlo+d+RKQKBgQCf
5cEfR7bQf93Fekf9quboKqPXbg67cQ70XRLbac8XdZ5beFe5KaOXvQoFmnAozPqQ
zuzGVZGA8TyXg8b0+sKP5Hi3lB3wuQJRqmrMTGQD7UMPZPszPr50yGYJ//I7D6ZH
zvs4dcNO8a70Pz9TtETX1bYNhMSLaPPq6hmnZYx2vQKBgQCqV3UFlHAD/0JUI9Oi
vFpLwVIeNDGV19/RlGfqP7jXlccVC95Bb3kFWGbHI/i8F2GaqKbIPWleyQTX4m5X
Srlc6zcJizUS67GxhHsOnAduCOmrn2UJQ352GhBjyVIANwAnT5TQKPZufYMipP32
X938untfJxzDD+hjLBbDehrD0Q==
-----END PRIVATE KEY-----
"""


def issue_demo_card_token(device_fingerprint=None, name=None, id_no=None, *, id_type="NATIONAL_ID",
                          issuer="CN", birth_date="1990-01-01", sex="M", ttl_seconds=300):
    if not bool(getattr(settings, "DAWN_DEMO_MODE", False)):
        error("DEMO_MODE_ONLY_403", "仅演示模式开放模拟读卡器令牌签发", 403)
    fp = text_value(str(device_fingerprint or ""), max_length=256)
    name_text = " ".join(text_value(str(name or ""), max_length=120).split())
    id_text = text_value(str(id_no or ""), max_length=128)
    id_type_text = str(id_type or "NATIONAL_ID").strip().upper()
    issuer_text = str(issuer or "").strip().upper()
    if id_type_text in ("NATIONAL_ID", "CN_ID") and not issuer_text:
        issuer_text = "CN"
    from .empi import identifier_hash, normalize_identifier
    try:
        kind, country, normalized = normalize_identifier(id_type_text, id_text, issuer_text)
    except Exception:
        kind, country = id_type_text, issuer_text
        normalized = "".join(ch for ch in id_text.upper() if ch.isalnum())
        if len(normalized) < 2:
            error("INVALID_REQUEST_422", "证件号无效", 422)
    birth_text = str(birth_date or "1990-01-01").strip()[:10]
    sex_text = str(sex or "M").strip() or "M"
    try:
        birth_value = date.fromisoformat(birth_text)
    except ValueError:
        error("INVALID_REQUEST_422", "出生日期格式无效", 422)
    profile_hash = digest([name_text, birth_value, sex_text], purpose="identity-profile")
    now = int(time.time())
    ttl = max(60, min(int(ttl_seconds or 300), 900))
    claims = {
        "iss": ISSUER, "aud": AUDIENCE,
        "sub": "demo-card:" + hashlib.sha256(id_text.encode("utf-8")).hexdigest()[:24],
        "iat": now, "exp": now + ttl,
        "device_hash": token_hash(fp),
        "identifier_hashes": [identifier_hash(kind, country, normalized).hex()],
        "profile_hash": profile_hash,
    }
    token = jwt.encode(claims, DEMO_PRIVATE_KEY, algorithm="RS256")
    expires_at = datetime.fromtimestamp(now + ttl, tz=dt_timezone.utc).isoformat()
    return {
        "identity_token": token, "token": token, "token_type": "Bearer",
        "expires_in": ttl, "expires_at": expires_at,
        "device_fingerprint": fp, "name": name_text, "birth_date": birth_text,
        "sex": sex_text, "id_type": kind, "issuer": country, "demo_mode": True,
    }
