"""模块 08 测试夹具：科室、员工、患者、就诊、插槽命令与模型适配器。"""

from __future__ import annotations

from contextlib import contextmanager
from uuid import uuid4

from apps.kernel.models import Department, StaffUser
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

STRONG = "Prod#Admin2026x"
CLINICAL = {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}


def key(prefix="k"):
    return f"{prefix}-{uuid4().hex[:14]}"


def make_department(code="ED", name=None):
    dept, _ = Department.objects.get_or_create(code=code, defaults={"name": name or code})
    return dept


def make_user(username, role="outpatient_doc", department=None, **extra):
    if role in CLINICAL and "license_no" not in extra:
        extra["license_no"] = "LIC-2026-0001"
    extra.setdefault("display_name", username)
    return StaffUser.objects.create_user(
        username=username, password=STRONG, staff_no=f"EMP-{username}-{uuid4().hex[:6]}",
        role=role, department=department, **extra,
    )


def register_patient(admin, identifier, name, department_code="ED"):
    return pr.match_or_register_patient(
        [{"id_type": "PASSPORT", "issuer": "CN", "value": identifier}], name,
        "1990-01-01", "M", channel="STAFF", actor=admin,
        department_code=department_code, idempotency_key=key("reg"),
    )


def setup_ai(prefix="ai"):
    ed = make_department("ED", "急诊科")
    opd = make_department("OPD", "门诊部")
    admin = make_user(f"{prefix}_admin", "sys_admin", ed)
    director = make_user(f"{prefix}_director", "ops_director", ed)
    other_director = make_user(f"{prefix}_odir", "ops_director", opd)
    doc = make_user(f"{prefix}_doc", "outpatient_doc", ed)
    doc2 = make_user(f"{prefix}_doc2", "outpatient_doc", ed)
    nurse = make_user(f"{prefix}_nurse", "nurse", ed)
    pharmacist = make_user(f"{prefix}_pharm", "pharmacist", ed)
    researcher = make_user(f"{prefix}_research", "researcher", opd)
    patient = register_patient(admin, f"{uuid4().hex[:12].upper()}", f"{prefix}患者")
    encounter = pr.create_encounter(
        patient["patient_id"], "ED", mode="OUTPATIENT", attending_id=doc.pk,
        actor=admin, idempotency_key=key(f"{prefix}-enc"),
    )
    return {
        "prefix": prefix, "ed": ed, "opd": opd, "admin": admin, "director": director,
        "other_director": other_director, "doc": doc, "doc2": doc2, "nurse": nurse,
        "pharmacist": pharmacist, "researcher": researcher,
        "patient": patient, "patient_id": patient["patient_id"],
        "encounter_id": encounter["encounter_id"], "encounter": encounter,
    }


def slot_cmd(slot_key, mode="AI_SHADOW", **extra):
    data = {
        "slot_key": slot_key, "mode": mode, "fallback_mode": "RULE_ONLY",
        "input_schema": {"type": "object"},
        "output_schema": {"type": "object"},
        "data_scope": {}, "owner": "ai-team",
        "model_version": "dawn-med-14b-ft", "prompt_version": "p1",
        "timeout_ms": 3000, "cost_budget": "1.0000",
        "min_confidence": "0.0000", "whitelist_tags": [],
    }
    data.update(extra)
    return data


def register(ctx, slot_key, mode="AI_SHADOW", actor_key="admin", **extra):
    from apps.ai_twin import facade
    return facade.register_slot(ctx[actor_key], slot_cmd(slot_key, mode, **extra))


def ok_adapter(output=None, evidence=None, confidence="0.95", cost="0"):
    def adapter(slot, payload):
        return {
            "output": output if output is not None else {"suggestion": "ok"},
            "evidence": evidence if evidence is not None else [{"ref": "ev-1"}],
            "confidence": confidence,
            "cost": cost,
        }
    return adapter


def fail_adapter(message="gateway down"):
    def adapter(slot, payload):
        raise RuntimeError(message)
    return adapter


def invoke(ctx, slot_key, payload=None, *, actor_key="doc", adapter=None,
           idempotency_key=None, **extra):
    from apps.ai_twin import facade
    command = {
        "slot_key": slot_key,
        "payload": payload if payload is not None else {"task": "check"},
        "idempotency_key": idempotency_key or key("inv"),
    }
    if adapter is not None:
        command["adapter"] = adapter
    command.update(extra)
    return facade.invoke_slot(ctx[actor_key], command)


class _ErrorCapture:
    value = None


@contextmanager
def expect_error(code, status=None):
    capture = _ErrorCapture()
    try:
        yield capture
    except DomainError as exc:
        capture.value = exc
        assert exc.code == code, (exc.code, exc.message)
        if status is not None:
            assert exc.status_code == status, (exc.status_code, exc.code)
    else:
        raise AssertionError(f"expected DomainError {code}")


__all__ = [
    "STRONG", "expect_error", "fail_adapter", "invoke", "key", "make_department",
    "make_user", "ok_adapter", "register", "register_patient", "setup_ai", "slot_cmd",
]
