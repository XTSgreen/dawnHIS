"""病历草稿、签署不可变快照、验签与版本查询服务。"""

from __future__ import annotations

from uuid import uuid4

from apps.kernel import facade as kernel

from ..models import (
    ClinicalNote, ClinicalNoteVersion, NoteSignature, NoteTemplate,
)
from .common import (
    STAFF_PHYSICIANS, assert_note_writable, aware_datetime, db_now, error, expect, is_physician,
    jsonable, lock_one, row, sha256_bytes, utc_iso, uuid_value,
)
from .note_core import (
    ALLOWED_NOTE_TYPES, _active_consult_grant, _authorize_read, _can_read_note, _can_write_note,
    _draft_hash, _prev_hash_hex, _note_dto, _note_expected_ok, _note_version_for, _signed_dto,
    _template_for, _validate_content_strict, _validate_note_type, signature_digest,
    snapshot_payload,
)
from .runtime import command


@command
def save_note_draft(ctx, encounter_id, note_type, content_json=None, template_version=1,
                    expected_version=None, content=None, content_jsonb=None, template_code=None,
                    consult_id=None):
    from .common import encounter_dto

    encounter = encounter_dto(encounter_id)
    ntype = _validate_note_type(note_type)
    if content_json is None and content_jsonb is not None:
        content_json = content_jsonb
    body = content_json if content_json is not None else (content if content is not None else {})
    if not isinstance(body, dict):
        error("INVALID_REQUEST_422", "病历正文必须为结构化对象", 422)
    if not _can_write_note(encounter, ctx.staff):
        error("FORBIDDEN_403", "缺少病历书写权限", 403)
    template = _template_for(ntype, template_code, template_version)
    archive_window = assert_note_writable(encounter_id)
    if archive_window is not None:
        error("NOTE_ARCHIVED_423", "病历已归档冻结", 423)
    existing = (
        ClinicalNote.objects.filter(
            encounter_id=encounter_id, note_type=ntype, status__in=("DRAFT", "SIGNED", "AMENDED"),
        ).order_by("-created_at").first()
    )
    if existing is not None:
        note = lock_one(ClinicalNote, existing.pk)
        if note.status != "DRAFT":
            error("NOTE_NOT_DRAFT_409", "已签病历不可覆盖为草稿", 409)
        expect(note, expected_version, code="NOTE_VERSION_CONFLICT_409")
        ctx.set_before(_note_dto(note, note.versions.filter(version=1).first()))
        draft = note.versions.filter(status="DRAFT").order_by("-version").first()
        if draft is None:
            next_no = (note.versions.order_by("-version").values_list("version", flat=True).first() or 0) + 1
            draft = ClinicalNoteVersion.objects.create(
                note=note, version=next_no, content_json=jsonable(body),
                template_code=template.code, template_version=template.version,
                snapshot_hash=_draft_hash(body), status="DRAFT", is_current=False,
                author_id=ctx.actor_id,
            )
        else:
            draft.content_json = jsonable(body)
            draft.template_code = template.code
            draft.template_version = template.version
            draft.snapshot_hash = _draft_hash(body)
            draft.author_id = draft.author_id or ctx.actor_id
            draft.save(update_fields=[
                "content_jsonb", "template_code", "template_version", "snapshot_hash", "author_id", "updated_at",
            ])
        note.version = int(note.version) + 1
        note.updated_at = db_now()
        note.save(update_fields=["version", "updated_at"])
        created = False
    else:
        if consult_id is not None:
            pass
        note = ClinicalNote.objects.create(
            encounter_id=encounter_id, patient_id=uuid_value(encounter["patient_id"]),
            note_type=ntype, consult_id=uuid_value(consult_id) if consult_id else None,
            status="DRAFT", version=0, created_by=ctx.actor_id,
        )
        note = lock_one(ClinicalNote, note.pk)
        ctx.set_before({"note_id": None, "encounter_id": str(note.encounter_id), "note_type": ntype})
        draft = ClinicalNoteVersion.objects.create(
            note=note, version=1, content_json=jsonable(body),
            template_code=template.code, template_version=template.version,
            snapshot_hash=_draft_hash(body), status="DRAFT", is_current=False,
            author_id=ctx.actor_id,
        )
        created = True
    ctx.set_after(_note_dto(note, draft))
    ctx.emit("emr_note", note.pk, "ClinicalNoteDraftSaved", note_id=note.pk,
             encounter_id=note.encounter_id, note_type=ntype, version_id=draft.pk,
             version=int(draft.version), note_version=int(note.version),
             snapshot_hash=bytes(draft.snapshot_hash).hex())
    ctx.commit("SAVE_NOTE_DRAFT", resource_type="emr_note", resource_id=str(note.pk))
    result = _note_dto(note, draft)
    result.update({"draft_version": int(draft.version), "created": created, "content_json": jsonable(body)})
    return result



@command
def sign_note(ctx, note_id, expected_version=None, password=None, reauth_password=None,
              auth_password=None, signed_at=None, auth_token=None):
    from .common import encounter_dto

    note = lock_one(ClinicalNote, note_id)
    assert_note_writable(note.encounter_id)
    draft = note.versions.filter(status="DRAFT").order_by("-version").first()
    if note.status != "DRAFT" or draft is None:
        error("NOTE_NOT_DRAFT_409", "病历不是可签署草稿", 409)
    if not _note_expected_ok(note, expected_version, (draft.version,)):
        error("NOTE_VERSION_CONFLICT_409", "病历版本已变化", 409)
    if ctx.staff.get("role") not in STAFF_PHYSICIANS or not is_physician(ctx.actor_id):
        error("NOTE_SIGN_AUTH_FAILED_403", "签署人须为执业医师", 403)
    if not _can_write_note(encounter_dto(note.encounter_id), ctx.staff, note):
        error("NOTE_SIGN_AUTH_FAILED_403", "签署人须在就诊诊疗团队内", 403)
    supplied = password if password is not None else (
        reauth_password if reauth_password is not None else auth_password
    )
    if not supplied or not kernel.verify_staff_password(ctx.actor_id, str(supplied)):
        error("NOTE_SIGN_AUTH_FAILED_403", "独立重认证失败", 403)
    template = NoteTemplate.objects.filter(
        code=draft.template_code or note.note_type, version=draft.template_version or 1,
    ).first()
    schema = template.schema_json if template else {"required": []}
    _validate_content_strict(draft.content_json, type("T", (), {"schema_json": schema})())
    now = db_now()
    if signed_at is not None:
        sign_time = aware_datetime(signed_at, "签署时间")
        if sign_time > now:
            error("NOTE_SIGN_TIME_INVALID_422", "签署时间不得晚于当前时间", 422)
    else:
        sign_time = now
    ctx.set_before(_note_dto(note, draft))
    ctx.set_reason("", "SIGN")
    # Mark prior current versions superseded only via whitelisted metadata columns.
    ClinicalNoteVersion.objects.filter(note=note, is_current=True).exclude(pk=draft.pk).update(
        is_current=False, status="AMENDED",
    )
    payload = snapshot_payload(
        note, draft, author_id=draft.author_id, signer_id=ctx.actor_id, signed_at=sign_time,
    )
    snapshot = sha256_bytes(payload)
    draft.status = "SIGNED"
    draft.snapshot_hash = snapshot
    draft.signed_at = sign_time
    draft.is_current = True
    draft.author_id = draft.author_id or ctx.actor_id
    draft.save(update_fields=[
        "status", "snapshot_hash", "signed_at", "is_current", "author_id", "updated_at",
    ])
    sig_hash = signature_digest(snapshot.hex(), ctx.actor_id, sign_time)
    NoteSignature.objects.create(
        version=draft, signer_id=ctx.actor_id, signer_role_snapshot=ctx.role,
        auth_method="PASSWORD", signature_hash=sig_hash, signed_at=sign_time,
    )
    updated = ClinicalNote.objects.filter(
        pk=note.pk, version=int(note.version), status="DRAFT",
    ).update(
        current_version_id=draft.pk, status="SIGNED", version=int(note.version) + 1,
        updated_at=now,
    )
    if updated != 1:
        error("NOTE_VERSION_CONFLICT_409", "病历版本已变化", 409)
    note.refresh_from_db()
    ctx.set_after(_note_dto(note, draft))
    ctx.emit(
        "emr_note", note.pk, "ClinicalNoteSigned", note_id=note.pk,
        encounter_id=note.encounter_id, version_id=draft.pk, signed_version=int(draft.version),
        snapshot_hash=snapshot.hex(), note_version=int(note.version),
    )
    ctx.commit("CLINICAL_NOTE_SIGNED", resource_type="emr_note", resource_id=str(note.pk),
               extra_detail={"snapshot_hash": snapshot.hex(), "signed_version": int(draft.version)})
    result = _note_dto(note, draft)
    result.update({"signed_version": int(draft.version), "signature_hash": sig_hash})
    return result



def get_note_version(note_id=None, version=None, version_id=None, actor=None):
    note = row(ClinicalNote, note_id) if note_id is not None else None
    obj = _note_version_for(note, version=version, version_id=version_id)
    if obj is None:
        error("NOTE_NOT_FOUND_404", "病历版本不存在", 404)
    note = obj.note
    staff = _authorize_read(actor, note)
    result = _signed_dto(obj)
    content_visible = _can_read_note(note, staff, content=True)
    if not content_visible:
        result.pop("content_json", None)
        result["content_redacted"] = True
    try:
        kernel.record_audit(
            actor_id=str(staff["id"]), actor_role=staff.get("role", ""),
            action="CLINICAL_NOTE_VIEW", resource_type="emr_note_version",
            resource_id=str(obj.pk),
            detail={
                "note_id": str(note.pk), "version_id": str(obj.pk), "status": obj.status,
                "content_redacted": not content_visible,
            },
        )
    except Exception:
        pass
    return result


def list_note_versions(encounter_id=None, note_id=None, note_type=None, actor=None):
    from .common import encounter_dto, staff_snapshot

    staff = staff_snapshot(actor)
    query = ClinicalNoteVersion.objects.select_related("note").order_by("note_id", "version")
    if note_id is not None:
        note = row(ClinicalNote, note_id)
        if not _can_read_note(note, staff, content=False):
            error("FORBIDDEN_403", "无权查看该病历", 403)
        query = query.filter(note=note)
    else:
        encounter = encounter_dto(encounter_id)
        if staff.get("role") not in {"sys_admin", "sec_auditor", "ops_director"} and not (
            is_care_team(encounter_id, staff["id"])
        ):
            error("FORBIDDEN_403", "无权查看该就诊病历", 403)
        query = query.filter(note__encounter_id=encounter_id)
        if note_type:
            query = query.filter(note__note_type=str(note_type).upper())
    rows = list(query)
    result = []
    for item in rows:
        dto = _signed_dto(item)
        dto.pop("content_json", None)
        result.append(dto)
    return {"versions": result, "count": len(result)}


def verify_note_snapshot(version_id=None, note_id=None, version=None, content_json=None,
                         snapshot_hash=None, actor=None):
    note = row(ClinicalNote, note_id) if note_id is not None else None
    obj = _note_version_for(note, version=version, version_id=version_id)
    if obj is None:
        error("NOTE_NOT_FOUND_404", "病历版本不存在", 404)
    note = obj.note
    sig = obj.signatures.order_by("created_at").first()
    tampered = False
    if sig is None or not obj.snapshot_hash or sig.signed_at is None:
        tampered = True
    expected_hex = bytes(obj.snapshot_hash).hex() if obj.snapshot_hash else ""
    if content_json is not None and jsonable(content_json) != jsonable(obj.content_json):
        tampered = True
    if snapshot_hash is not None:
        given = snapshot_hash.hex() if isinstance(snapshot_hash, (bytes, bytearray)) else str(snapshot_hash)
        if len(given) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in given):
            if given.lower() != expected_hex:
                tampered = True
        elif given != expected_hex:
            tampered = True
    if not tampered:
        payload = snapshot_payload(
            note, obj, author_id=obj.author_id, signer_id=sig.signer_id, signed_at=obj.signed_at,
        )
        recomputed = sha256_bytes(payload)
        if recomputed != bytes(obj.snapshot_hash):
            tampered = True
    if tampered:
        if actor is not None:
            try:
                staff = _authorize_read(actor, note)
                kernel.record_audit(
                    actor_id=str(staff["id"]), actor_role=staff.get("role", ""),
                    action="CLINICAL_NOTE_VERIFY", resource_type="emr_note_version",
                    resource_id=str(obj.pk), result="FAILURE",
                    detail={"code": "SNAPSHOT_TAMPERED_409", "snapshot_hash": expected_hex},
                )
            except Exception:
                pass
        error("SNAPSHOT_TAMPERED_409", "病历快照哈希不匹配", 409,
              {"version_id": str(obj.pk), "snapshot_hash": expected_hex})
    if actor is not None:
        try:
            staff = _authorize_read(actor, note)
            kernel.record_audit(
                actor_id=str(staff["id"]), actor_role=staff.get("role", ""),
                action="CLINICAL_NOTE_VERIFY", resource_type="emr_note_version",
                resource_id=str(obj.pk), detail={"snapshot_hash": expected_hex, "valid": True},
            )
        except Exception:
            pass
    return {"valid": True, "version_id": str(obj.pk), "note_id": str(note.pk),
            "snapshot_hash": expected_hex, "status": obj.status}
