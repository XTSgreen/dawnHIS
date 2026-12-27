"""受控修订与版本差异服务。"""

from __future__ import annotations

from datetime import timedelta

from django.db.models import F

from apps.kernel import facade as kernel

from ..models import (
    ClinicalNote, ClinicalNoteVersion, ConsultGrant, ConsultInvite, ConsultationRecord,
    EMRQualityDefect, NoteRevisionAuth, NoteSignature, NoteTemplate,
)
from .common import (
    STAFF_PHYSICIANS, assert_note_writable, attending_id_of, db_now, error, is_physician,
    jsonable, lock_many, lock_one, row, same_id, sha256_bytes, staff_snapshot, utc_iso,
    uuid_value,
)
from .note_core import _can_read_note, _note_dto, _note_version_for
from .notes import _validate_content_strict, signature_digest, snapshot_payload
from .runtime import command


CONSULT_NOTE_TYPES = ("CONSULT_NOTE", "CONSULT", "CONSULTATION")
REASON_CODES = frozenset({"CORRECTION", "SUPPLEMENT", "TYPO", "CONSULT_NOTE", "QC_ORDER",
                          "LEGAL", "OTHER", "AMEND", "RECORDED"})


def _validate_reason(reason_code, reason_text):
    code = str(reason_code or "").strip().upper()
    text = str(reason_text or "").strip()
    if not code or not text or len(code) > 64 or len(text) > 2000:
        error("NOTE_AMEND_REASON_REQUIRED_422", "修订必须提供原因码与说明", 422)
    return code, text


def _amend_version_ok(note, base, expected_version):
    if expected_version is None:
        error("IF_MATCH_REQUIRED_428", "既有资源写命令需要 If-Match 强版本", 428)
    if type(expected_version) is not int or expected_version < 0:
        error("INVALID_REQUEST_422", "If-Match 版本格式无效", 422)
    current = note.versions.filter(is_current=True).order_by("-version").first()
    allowed = {int(note.version), int(base.version)}
    if current is not None:
        allowed.add(int(current.version))
    return int(expected_version) in allowed


def _resolve_amendment_auth(ctx, note, base, *, consult_id=None, defect_id=None,
                            auth_type=None, auth_ref_id=None, locked_consult=None,
                            locked_grants=()):
    actor_id = ctx.actor_id
    if ctx.staff.get("role") not in STAFF_PHYSICIANS or not is_physician(actor_id):
        error("NOTE_AMEND_FORBIDDEN_403", "仅执业医师可修订病历", 403)
    requested = str(auth_type or "").strip().upper() or None
    if requested == "CONSULT_GRANT":
        consult_id = consult_id or (locked_consult.pk if locked_consult else note.consult_id)
    if requested == "QC_ORDER" and auth_ref_id is not None:
        defect_id = defect_id or auth_ref_id
    if same_id(base.author_id, actor_id) and requested in (None, "AUTHOR"):
        return "AUTHOR", None
    if same_id(attending_id_of(note.encounter_id), actor_id) and requested in (None, "ATTENDING"):
        return "ATTENDING", None
    if consult_id and requested in (None, "CONSULT_GRANT"):
        target_id = uuid_value(consult_id)
        consult = locked_consult if locked_consult and same_id(locked_consult.pk, target_id) else None
        if consult is not None and consult.status == "ACCEPTED":
            now = db_now()
            for grant in locked_grants:
                if not same_id(grant.invitee_id, actor_id) or grant.status != "ACTIVE":
                    continue
                if grant.expires_at <= now or not same_id(grant.encounter_id, note.encounter_id):
                    continue
                scope = grant.scope if isinstance(grant.scope, list) else []
                if ("CONSULT_NOTE" in scope or "*" in scope) and note.note_type in CONSULT_NOTE_TYPES:
                    return "CONSULT_GRANT", grant.pk
    if defect_id is not None and requested in (None, "QC_ORDER"):
        defect = EMRQualityDefect.objects.filter(pk=uuid_value(defect_id)).first()
        if defect is not None and defect.status in ("OPEN", "RECTIFYING", "APPEALED", "REOPENED"):
            linked = same_id(defect.note_version_id, base.pk) or same_id(defect.note_id, note.pk)
            assigned = defect.assignee_id is None or same_id(defect.assignee_id, actor_id)
            if linked and assigned:
                return "QC_ORDER", defect.pk
    error("NOTE_AMEND_FORBIDDEN_403", "缺少有效修订授权", 403)


@command
def amend_note(ctx, note_id, base_version_id=None, content_json=None, content_jsonb=None,
               content=None, reason_code=None, reason_text=None, reason=None, consult_id=None,
               defect_id=None, quality_defect_id=None, auth_type=None, auth_ref_id=None,
               expected_version=None, password=None, reauth_password=None):
    if password is not None or reauth_password is not None:
        supplied = password if password is not None else reauth_password
        if not kernel.verify_staff_password(ctx.actor_id, str(supplied or "")):
            error("NOTE_AMEND_FORBIDDEN_403", "修订重认证失败", 403)
    note = row(ClinicalNote, note_id)
    note = lock_one(ClinicalNote, note.pk)
    consult_key = consult_id or note.consult_id
    locked_consult = None
    locked_invites = []
    locked_grants = []
    if consult_key:
        try:
            locked_consult = lock_one(ConsultationRecord, uuid_value(consult_key))
            inv_ids = list(ConsultInvite.objects.filter(consult_id=locked_consult.pk).values_list("pk", flat=True))
            locked_invites = lock_many(ConsultInvite, inv_ids)
            gr_ids = list(ConsultGrant.objects.filter(consult_id=locked_consult.pk).values_list("pk", flat=True))
            locked_grants = lock_many(ConsultGrant, gr_ids)
        except kernel.DomainError as exc:
            if exc.code != "NOT_FOUND_404":
                raise
    reason_value = reason_text if reason_text is not None else reason
    reason_text_value = str(reason_value or "")
    code, text = _validate_reason(reason_code, reason_text_value)
    if base_version_id is not None:
        base = _note_version_for(note, version_id=base_version_id)
    else:
        base = note.versions.filter(is_current=True).order_by("-version").first()
        if base is None:
            base = note.versions.order_by("-version").first()
    if base is None:
        error("NOTE_NOT_FOUND_404", "基础病历版本不存在", 404)
    if base.note_id != note.pk:
        error("NOTE_AMEND_FORBIDDEN_403", "基础版本不属于该病历", 403)
    if base.status not in ("SIGNED", "AMENDED") or not base.is_current:
        error("NOTE_VERSION_CONFLICT_409", "基础版本不是当前已签版本", 409)
    if not _amend_version_ok(note, base, expected_version):
        error("NOTE_VERSION_CONFLICT_409", "病历版本已变化", 409)
    window = assert_note_writable(note.encounter_id, note.pk, allow_temp=True)
    defect_id = defect_id if defect_id is not None else quality_defect_id
    resolved_type, auth_ref = _resolve_amendment_auth(
        ctx, note, base, consult_id=consult_id, defect_id=defect_id, auth_type=auth_type,
        auth_ref_id=auth_ref_id, locked_consult=locked_consult, locked_grants=locked_grants,
    )
    if content_json is None and content_jsonb is not None:
        content_json = content_jsonb
    new_body = content_json if content_json is not None else (content if content is not None else base.content_json)
    if not isinstance(new_body, dict):
        error("INVALID_REQUEST_422", "病历正文必须为结构化对象", 422)
    template = NoteTemplate.objects.filter(
        code=base.template_code or note.note_type, version=base.template_version or 1,
    ).first()
    schema = template.schema_json if template else {"required": []}
    _validate_content_strict(new_body, type("T", (), {"schema_json": schema})())
    ctx.set_before({"note_id": str(note.pk), "version_id": str(base.pk),
                    "document_version": int(base.version), "note_version": int(note.version),
                    "status": note.status, "snapshot_hash": bytes(base.snapshot_hash).hex()})
    ctx.set_reason(text, code)
    now = db_now()
    old_current = list(note.versions.filter(is_current=True))
    for item in old_current:
        item.is_current = False
        item.status = "AMENDED"
        item.save(update_fields=["is_current", "status"])
    max_version = note.versions.order_by("-version").values_list("version", flat=True).first() or 0
    new_version_no = int(max_version) + 1
    new_version = ClinicalNoteVersion.objects.create(
        note=note, version=new_version_no, content_json=jsonable(new_body),
        template_code=base.template_code or note.note_type,
        template_version=base.template_version or 1, snapshot_hash=b"",
        status="DRAFT", is_current=True, author_id=ctx.actor_id, signed_at=now,
        amends_version_id=base.pk, reason_code=code, reason_text=text,
        authorized_by=ctx.actor_id,
    )
    payload = snapshot_payload(
        note, new_version, author_id=ctx.actor_id, signer_id=ctx.actor_id, signed_at=now,
    )
    snapshot = sha256_bytes(payload)
    new_version.snapshot_hash = snapshot
    new_version.status = "SIGNED"
    new_version.save(update_fields=["snapshot_hash", "status", "updated_at"])
    NoteSignature.objects.create(
        version=new_version, signer_id=ctx.actor_id, signer_role_snapshot=ctx.role,
        auth_method="CONTROLLED_AMEND",
        signature_hash=signature_digest(snapshot.hex(), ctx.actor_id, now), signed_at=now,
    )
    NoteRevisionAuth.objects.create(
        note=note, base_version=base, auth_type=resolved_type,
        auth_ref_id=auth_ref if resolved_type in ("CONSULT_GRANT", "QC_ORDER") else None,
        granted_by=ctx.actor_id, expires_at=now + timedelta(days=1), status="ACTIVE",
    )
    updated = ClinicalNote.objects.filter(
        pk=note.pk, version=int(note.version),
    ).update(
        current_version_id=new_version.pk, status="AMENDED", version=int(note.version) + 1,
        updated_at=now,
    )
    if updated != 1:
        error("NOTE_VERSION_CONFLICT_409", "病历版本已变化", 409)
    note.refresh_from_db()
    ctx.set_after({"note_id": str(note.pk), "version_id": str(new_version.pk),
                   "document_version": new_version_no, "note_version": int(note.version),
                   "status": note.status, "snapshot_hash": snapshot.hex(),
                   "amends_version_id": str(base.pk), "auth_type": resolved_type})
    ctx.emit("emr_note", note.pk, "ClinicalNoteAmended", note_id=note.pk,
             version_id=new_version.pk, document_version=new_version_no,
             amends_version_id=base.pk, snapshot_hash=snapshot.hex(),
             reason_code=code, auth_type=resolved_type)
    ctx.commit("CLINICAL_NOTE_AMENDED", resource_type="emr_note", resource_id=str(note.pk),
               extra_detail={"snapshot_hash": snapshot.hex(), "auth_type": resolved_type})
    return {
        "note_id": str(note.pk), "patient_id": str(note.patient_id),
        "encounter_id": str(note.encounter_id),
        "version_id": str(new_version.pk), "version": new_version_no,
        "document_version": new_version_no, "note_version": int(note.version),
        "old_version_id": str(base.pk), "amends_version_id": str(base.pk),
        "snapshot_hash": snapshot.hex(), "status": "SIGNED", "note_status": "AMENDED",
        "reason_code": code, "auth_type": resolved_type, "auth_ref_id": str(auth_ref) if auth_ref else None,
        "unfreeze_request_id": str(window.pk) if window else None,
    }



def diff_note_versions(note_id, from_version_id=None, to_version_id=None, from_version=None,
                       to_version=None, actor=None):
    note = row(ClinicalNote, note_id)
    staff = staff_snapshot(actor)
    if not _can_read_note(note, staff):
        error("FORBIDDEN_403", "无权查看病历差异", 403)
    first = _note_version_for(note, version=from_version, version_id=from_version_id)
    second = _note_version_for(note, version=to_version, version_id=to_version_id)
    if first is None or second is None:
        error("VERSION_NOT_FOUND_404", "版本不存在", 404)
    left = jsonable(first.content_json) if isinstance(first.content_json, dict) else {}
    right = jsonable(second.content_json) if isinstance(second.content_json, dict) else {}
    changes = []
    for key in sorted(set(left) | set(right)):
        if left.get(key) != right.get(key):
            changes.append({"field": key, "before": left.get(key), "after": right.get(key)})
    return {
        "note_id": str(note.pk), "from_version_id": str(first.pk),
        "to_version_id": str(second.pk), "from_hash": bytes(first.snapshot_hash).hex(),
        "to_hash": bytes(second.snapshot_hash).hex(), "changes": changes,
        "change_count": len(changes),
    }
