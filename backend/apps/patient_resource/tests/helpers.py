"""模块 03 测试公共构建器。"""

import hashlib
from datetime import timedelta

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.utils import timezone

from apps.kernel.models import Department, StaffUser
from apps.patient_resource import facade

STRONG = "Prod#Admin2026x"


def make_department(code="ED", name="急诊科"):
    dept, _ = Department.objects.get_or_create(code=code, defaults={"name": name})
    return dept


def make_user(username, role="sys_admin", department=None, **extra):
    if role in {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"} and "license_no" not in extra:
        extra["license_no"] = "LIC-2026-0001"
    return StaffUser.objects.create_user(
        username=username, password=STRONG, staff_no=f"EMP-{username}", role=role,
        display_name=extra.pop("display_name", username), department=department, **extra,
    )


def register_patient(actor, identifier="E12345678", name="张三", birth_date="1990-01-01",
                     department_code="ED", key=None):
    return facade.match_or_register_patient(
        [{"id_type": "PASSPORT", "issuer": "CN", "value": identifier}], name, birth_date, "M",
        channel="STAFF", actor=actor, department_code=department_code,
        idempotency_key=key or f"reg-{identifier}-{name}",
    )


def future(seconds=3600):
    return timezone.now() + timedelta(seconds=seconds)


def make_bed(department_code="ED", code="B01", ward_id=None):
    from uuid import uuid4

    from apps.patient_resource.models import Bed

    return Bed.objects.create(
        ward_id=ward_id or uuid4(), department_code=department_code, code=code, status="AVAILABLE",
    )


def make_schedule(actor, doctor, department="ED", *, capacity=2, room="R1", key="sched-1",
                  offset=3600, duration=3600):
    start = future(offset)
    end = start + timedelta(seconds=duration)
    return facade.publish_schedule(
        doctor_id=doctor.pk, department_code=department, start_at=start, end_at=end,
        slots=[{"start_at": start, "end_at": end, "capacity": capacity}], room_id=room,
        actor=actor, idempotency_key=key,
    )


def make_encounter(actor, patient_id, department="ED", mode="OUTPATIENT", key="enc-1", attending_id=None):
    return facade.create_encounter(
        patient_id, department, mode=mode, attending_id=attending_id, actor=actor,
        idempotency_key=key,
    )


def make_identity_context(monkeypatch, *, identifier="E99990001", name="李四", birth_date="1988-02-03",
                          sex="F", passport_issuer="CN", patient_id=None, fingerprint="device-fp-1"):
    """构造已验证身份令牌（RS256）及用于回调的私钥。"""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    monkeypatch.setattr(settings, "PATIENT_IDENTITY_PUBLIC_KEY", public_pem, raising=False)
    kind, issuer, normalized = facade.normalize_identifier("PASSPORT", identifier, passport_issuer)
    digest_value = facade.identifier_hash(kind, issuer, normalized).hex()
    profile_hash = facade.digest([name, facade.date.fromisoformat(birth_date) if hasattr(facade, "date") else birth_date,
                                  sex], purpose="identity-profile")
    now_ts = int(timezone.now().timestamp())
    claims = {
        "iss": "dawn-his.identity-verifier", "aud": "dawn-his.patient-resource",
        "sub": "subject:" + identifier, "iat": now_ts, "exp": now_ts + 300,
        "device_hash": hashlib.sha256(fingerprint.encode()).hexdigest(),
        "identifier_hashes": [digest_value], "profile_hash": profile_hash,
    }
    if patient_id is not None:
        claims["patient_id"] = str(patient_id)

    def profile_hash_for(profile_name, profile_birth, profile_sex):
        return facade.digest([profile_name, profile_birth, profile_sex], purpose="identity-profile")

    return {
        "private_key": private_key, "claims": claims, "fingerprint": fingerprint,
        "identifier": identifier, "name": name, "birth_date": birth_date, "sex": sex,
        "identifier_hashes": [digest_value],
        "profile_hash_for": profile_hash_for,
        "token": jwt.encode(claims, private_key, algorithm="RS256"),
    }
