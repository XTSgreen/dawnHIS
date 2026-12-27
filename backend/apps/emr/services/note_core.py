"""病历文书核心规则：模板校验、快照构造、权限与 DTO。"""

from __future__ import annotations

from apps.kernel import facade as kernel

from ..models import ClinicalNote, ClinicalNoteVersion, ConsultGrant, NoteTemplate
from .common import (
    CONSULT_SCOPE_DEFAULT, STAFF_CLINICAL, db_now, digest, error, is_care_team, jsonable,
    same_id, sanitize_payload, sha256_bytes, utc_iso, uuid_value,
)


ALLOWED_NOTE_TYPES = frozenset({
    "OUTPATIENT", "INPATIENT", "EMERGENCY", "ADMISSION", "ADMISSION_RECORD", "PROGRESS",
    "PROGRESS_NOTE", "FIRST_PROGRESS", "DISCHARGE", "DISCHARGE_SUMMARY", "CONSULT",
    "CONSULT_NOTE", "CONSULTATION", "OPERATION", "SURGERY", "NURSING", "DAILY", "ROUNDS",
    "FOLLOWUP", "OTHER",
})


def _validate_note_type(note_type):
    value = str(note_type or "").strip().upper()
    if value not in ALLOWED_NOTE_TYPES:
        error("NOTE_TYPE_INVALID_422", "病历类型无效", 422)
    return value


def _required_paths(schema) -> list[str]:
    if not isinstance(schema, dict):
        return []
    required: list[str] = []
    for key in ("required", "required_fields"):
        value = schema.get(key)
        if isinstance(value, list):
            required.extend(str(item) for item in value)
    fields = schema.get("fields")
    if isinstance(fields, dict):
        for name, spec in fields.items():
            if isinstance(spec, dict) and spec.get("required"):
                required.append(str(name))
    return sorted(set(required))


def _lookup(content: dict, path: str):
    current = content
    for part in str(path).split("."):
        if not isinstance(current, dict) or part not in current:
            return None, False
        current = current[part]
    return current, True


def _missing_fields(content: dict, schema) -> list[str]:
    missing = []
    for path in _required_paths(schema):
        value, present = _lookup(content, path)
        if not present or value is None or value == "" or value == [] or value == {}:
            missing.append(path)
    return missing


def _validate_content_strict(content, template):
    if not isinstance(content, dict):
        error("NOTE_TEMPLATE_INCOMPLETE_422", "病历正文必须为结构化对象", 422)
    missing = _missing_fields(content, template.schema_json)
    if missing:
        error("NOTE_TEMPLATE_INCOMPLETE_422", "模板必填字段缺失", 422,
              {"missing_fields": missing[:20]})
    if not _required_paths(template.schema_json) and not any(
        value not in (None, "", [], {}) for value in content.values()
    ):
        error("NOTE_TEMPLATE_INCOMPLETE_422", "病历正文不能为空", 422, {"missing_fields": ["content"]})


def _template_for(note_type, template_code, template_version):
    code = str(template_code or note_type).strip().upper()
    try:
        version = int(template_version or 1)
    except (TypeError, ValueError):
        error("INVALID_REQUEST_422", "模板版本无效", 422)
    if version < 1:
        error("INVALID_REQUEST_422", "模板版本无效", 422)
    template, _ = NoteTemplate.objects.get_or_create(
        code=code, version=version, defaults={"schema_json": {"required": []}, "status": "PUBLISHED"},
    )
    return template


def _can_write_note(encounter, staff, note=None) -> bool:
    role = staff.get("role")
    if role not in STAFF_CLINICAL:
        return False
    if note is not None and same_id(note.created_by, staff["id"]):
        return True
    att = encounter.get("attending_id")
    if att:
        if same_id(att, staff["id"]):
            return True
        return role == "nurse" and same_id(staff.get("department_code"), encounter.get("department_code"))
    return same_id(staff.get("department_code"), encounter.get("department_code"))


def _draft_hash(content) -> bytes:
    return sha256_bytes({"content_json": jsonable(content)})


def _prev_hash_hex(note_id, before_version: int) -> str:
    previous = (
        ClinicalNoteVersion.objects.filter(note_id=note_id, version__lt=before_version)
        .order_by("-version").first()
    )
    if previous is None or not previous.snapshot_hash:
        return ""
    return bytes(previous.snapshot_hash).hex()


def snapshot_payload(note, version_obj, *, author_id, signer_id, signed_at) -> dict:
    return {
        "note_id": str(note.pk),
        "encounter_id": str(note.encounter_id),
        "note_type": note.note_type,
        "version": int(version_obj.version),
        "template_code": version_obj.template_code or note.note_type,
        "template_version": int(version_obj.template_version or 1),
        "content_json": version_obj.content_json,
        "author_id": str(author_id),
        "signer_id": str(signer_id),
        "signed_at": utc_iso(signed_at),
        "amends_version_id": str(version_obj.amends_version_id) if version_obj.amends_version_id else None,
        "reason_code": version_obj.reason_code or "",
        "previous_hash": _prev_hash_hex(note.pk, int(version_obj.version)),
    }


def signature_digest(snapshot_hash_hex: str, signer_id, signed_at) -> str:
    return digest(
        {"snapshot_hash": snapshot_hash_hex, "signer_id": str(signer_id),
         "signed_at": utc_iso(signed_at)},
        purpose="emr-signature",
    )


def _note_version_for(note, version=None, version_id=None):
    if version_id is not None:
        obj = ClinicalNoteVersion.objects.filter(pk=uuid_value(version_id)).first()
        if obj is None:
            error("NOTE_NOT_FOUND_404", "病历版本不存在", 404)
        if note is not None and obj.note_id != note.pk:
            error("NOTE_NOT_FOUND_404", "病历版本不存在", 404)
        return obj
    if version is None:
        current = ClinicalNoteVersion.objects.filter(note=note, is_current=True).order_by("-version").first()
        return current or ClinicalNoteVersion.objects.filter(note=note).order_by("-version").first()
    try:
        number = int(version)
    except (TypeError, ValueError):
        try:
            obj = ClinicalNoteVersion.objects.filter(pk=uuid_value(version)).first()
        except Exception:
            error("INVALID_REQUEST_422", "版本号无效", 422)
        if obj is not None and note is not None and obj.note_id != note.pk:
            return None
        return obj
    return ClinicalNoteVersion.objects.filter(note=note, version=number).first()


def _note_dto(note, version_obj):
    return {
        "note_id": str(note.pk),
        "encounter_id": str(note.encounter_id),
        "patient_id": str(note.patient_id),
        "note_type": note.note_type,
        "consult_id": str(note.consult_id) if note.consult_id else None,
        "status": note.status,
        "version": int(note.version),
        "note_version": int(note.version),
        "current_version_id": str(note.current_version_id) if note.current_version_id else None,
        "version_id": str(version_obj.pk) if version_obj else None,
        "document_version": int(version_obj.version) if version_obj else None,
        "is_current": bool(version_obj.is_current) if version_obj else False,
        "version_status": version_obj.status if version_obj else None,
        "snapshot_hash": bytes(version_obj.snapshot_hash).hex() if version_obj and version_obj.snapshot_hash else "",
        "author_id": str(version_obj.author_id) if version_obj else None,
        "signed_at": utc_iso(version_obj.signed_at) if version_obj and version_obj.signed_at else None,
        "frozen_at": utc_iso(version_obj.frozen_at) if version_obj and version_obj.frozen_at else None,
        "amends_version_id": str(version_obj.amends_version_id)
        if version_obj and version_obj.amends_version_id else None,
        "reason_code": version_obj.reason_code if version_obj else "",
    }


def _active_consult_grant(consult_id, actor_id, encounter_id):
    grant = (
        ConsultGrant.objects.filter(
            consult_id=consult_id, invitee_id=actor_id, status="ACTIVE",
        ).order_by("-created_at").first()
    )
    if grant is None or grant.expires_at <= db_now():
        return None
    if not same_id(grant.encounter_id, encounter_id):
        return None
    scope = grant.scope if isinstance(grant.scope, list) else []
    if "CONSULT_NOTE" not in scope and "READ_NOTE" not in scope and "*" not in scope:
        return None
    return grant


def _can_read_note(note, staff, *, content: bool = True) -> bool:
    if same_id(note.created_by, staff["id"]):
        return True
    if is_care_team(note.encounter_id, staff["id"]):
        return True
    if note.consult_id and _active_consult_grant(note.consult_id, staff["id"], note.encounter_id):
        return True
    if staff.get("role") in {"sys_admin", "sec_auditor", "ops_director"}:
        if not content:
            return True
        refs = {str(note.patient_id), str(note.encounter_id)}
        try:
            from apps.patient_resource import facade as pr
            patient = pr.get_patient_min(str(note.patient_id))
            if patient.get("mrn"):
                refs.add(str(patient["mrn"]))
        except Exception:
            pass
        return any(kernel.has_active_break_glass(staff, ref) for ref in refs)
    return False



def _note_expected_ok(note, expected_version, extra=()) -> bool:
    if expected_version is None:
        error("IF_MATCH_REQUIRED_428", "既有资源写命令需要 If-Match 强版本", 428)
    if type(expected_version) is not int or expected_version < 0:
        error("INVALID_REQUEST_422", "If-Match 版本格式无效", 422)
    allowed = {int(note.version)} | {int(item) for item in extra if item is not None}
    return int(expected_version) in allowed



def _authorize_read(actor, note):
    from .common import staff_snapshot

    staff = staff_snapshot(actor)
    if not _can_read_note(note, staff, content=False):
        try:
            kernel.record_audit(
                actor_id=str(staff["id"]), actor_role=staff.get("role", ""),
                action="CLINICAL_NOTE_READ", resource_type="emr_note", resource_id=str(note.pk),
                result="DENIED", detail={"code": "FORBIDDEN_403"},
            )
        except Exception:
            pass
        error("FORBIDDEN_403", "无权查看该病历", 403)
    return staff


def _signed_dto(version_obj):
    signatures = [
        {
            "signature_id": str(sig.pk), "signer_id": str(sig.signer_id),
            "signer_role_snapshot": sig.signer_role_snapshot, "auth_method": sig.auth_method,
            "signature_hash": sig.signature_hash, "signed_at": utc_iso(sig.signed_at),
        }
        for sig in version_obj.signatures.order_by("created_at")
    ]
    note = version_obj.note
    return {
        "note_id": str(note.pk), "encounter_id": str(note.encounter_id),
        "patient_id": str(note.patient_id),
        "note_type": note.note_type, "consult_id": str(note.consult_id) if note.consult_id else None,
        "version_id": str(version_obj.pk), "version": int(version_obj.version),
        "document_version": int(version_obj.version), "status": version_obj.status,
        "is_current": bool(version_obj.is_current), "content_json": version_obj.content_json,
        "template_code": version_obj.template_code, "template_version": version_obj.template_version,
        "snapshot_hash": bytes(version_obj.snapshot_hash).hex() if version_obj.snapshot_hash else "",
        "author_id": str(version_obj.author_id),
        "signed_at": utc_iso(version_obj.signed_at) if version_obj.signed_at else None,
        "frozen_at": utc_iso(version_obj.frozen_at) if version_obj.frozen_at else None,
        "amends_version_id": str(version_obj.amends_version_id) if version_obj.amends_version_id else None,
        "reason_code": version_obj.reason_code, "signatures": signatures,
        "note_version": int(note.version),
    }
