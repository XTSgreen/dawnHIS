"""模块 04 测试公共构建器。"""

from __future__ import annotations

from uuid import UUID

from apps.kernel.models import Department, StaffUser
from apps.patient_resource import facade as pr

STRONG = "Prod#Admin2026x"
CLINICAL = {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}


def make_department(code="ED", name=None):
    dept, _ = Department.objects.get_or_create(code=code, defaults={"name": name or code})
    return dept


def make_user(username, role="outpatient_doc", department=None, **extra):
    if role in CLINICAL and "license_no" not in extra:
        extra["license_no"] = "LIC-2026-0001"
    extra.setdefault("display_name", username)
    return StaffUser.objects.create_user(
        username=username, password=STRONG, staff_no=f"EMP-{username}", role=role,
        department=department, **extra,
    )


def register_patient(admin, identifier="EMR000001", name="张三", birth_date="1990-01-01",
                     department_code="ED", key=None):
    return pr.match_or_register_patient(
        [{"id_type": "PASSPORT", "issuer": "CN", "value": identifier}], name, birth_date, "M",
        channel="STAFF", actor=admin, department_code=department_code,
        idempotency_key=key or f"emr-reg-{identifier}",
    )


def make_encounter(admin, patient_id, department="ED", attending_id=None, mode="OUTPATIENT",
                   key="emr-enc-1"):
    return pr.create_encounter(
        patient_id, department, mode=mode, attending_id=attending_id, actor=admin,
        idempotency_key=key,
    )


def setup_clinical(prefix="t"):
    """创建管理、主治医师、患者与就诊，返回常用对象字典。"""
    ed = make_department("ED", "急诊科")
    opd = make_department("OPD", "门诊部")
    admin = make_user(f"{prefix}_admin", "sys_admin", ed)
    director = make_user(f"{prefix}_director", "ops_director", ed)
    doc = make_user(f"{prefix}_doc", "outpatient_doc", ed)
    other_doc = make_user(f"{prefix}_other", "outpatient_doc", opd)
    nurse = make_user(f"{prefix}_nurse", "nurse", ed)
    patient = register_patient(admin, f"{prefix.upper()}P00001", name=f"{prefix}患者姓名")
    encounter = make_encounter(
        admin, patient["patient_id"], "ED", attending_id=doc.pk, key=f"{prefix}-enc",
    )
    return {
        "ed": ed, "opd": opd, "admin": admin, "director": director, "doc": doc,
        "other_doc": other_doc, "nurse": nurse, "patient": patient,
        "encounter_id": encounter["encounter_id"], "patient_id": patient["patient_id"],
        "encounter": encounter,
    }


def sign_sample_note(ctx, *, note_type="PROGRESS", content=None, key="t-note",
                     password=STRONG):
    from apps.emr import facade

    body = content if content is not None else {
        "chief_complaint": "胸痛", "assessment": "心绞痛", "plan": "检查",
    }
    draft = facade.save_note_draft(
        ctx["encounter_id"], note_type, content_json=body, actor=ctx["doc"],
        idempotency_key=f"{key}-draft",
    )
    signed = facade.sign_note(
        draft["note_id"], expected_version=draft["version"], password=password,
        actor=ctx["doc"], idempotency_key=f"{key}-sign",
    )
    return draft, signed


def uid(value):
    return UUID(str(value))
