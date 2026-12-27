"""会诊命令：主管发起、受邀应答与会诊文书授权写入。"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from django.db import transaction

from ..models import (
    ClinicalNote, ClinicalNoteVersion, ConsultGrant, ConsultInvite, ConsultParticipant,
    ConsultationRecord, NoteRevisionAuth, NoteSignature,
)
from .common import (
    CONSULT_SCOPE_DEFAULT, STAFF_PHYSICIANS, assert_encounter_active, assert_note_writable,
    db_now, error, encounter_dto, is_physician, jsonable, lock_many, lock_one, row, same_id,
    sha256_bytes, utc_iso, uuid_value,
)
from .consult_core import (
    CONSULT_NOTE_TYPES, DURATIONS, TERMINAL, _authorize_write_grant, _check_scope, _consult_dto,
    _invite_for, _is_current_attending, _lock_chain, _validate_decision,
)
from .note_core import _draft_hash
from .notes import signature_digest, snapshot_payload
from .runtime import command


@command
def request_consult(ctx, encounter_id, consult_type="GENERAL", reason="", invitee_ids=None,
                    invitee_id=None, invitees=None, due_at=None, due_in_minutes=None,
                    scope=None):
    encounter = assert_encounter_active(encounter_id)
    if ctx.staff.get("role") not in STAFF_PHYSICIANS or not is_physician(ctx.actor_id):
        error("CONSULT_INITIATOR_NOT_ATTENDING_403", "仅当前主治医师可发起会诊", 403)
    if not _is_current_attending(encounter_id, ctx.actor_id):
        error("CONSULT_INITIATOR_NOT_ATTENDING_403", "仅当前主治医师可发起会诊", 403)
    raw_invitees = invitee_ids if invitee_ids is not None else (invitees if invitees is not None else invitee_id)
    if raw_invitees is None:
        raw_invitees = []
    if isinstance(raw_invitees, (str, bytes)) or hasattr(raw_invitees, "hex"):
        raw_invitees = [raw_invitees]
    if not isinstance(raw_invitees, (list, tuple)) or not raw_invitees:
        error("CONSULT_INVITEE_INVALID_422", "必须至少邀请一名合资格医师", 422)
    invitee_values = []
    seen = set()
    for item in raw_invitees:
        try:
            key = uuid_value(item)
        except Exception:
            error("CONSULT_INVITEE_INVALID_422", "受邀医师无效", 422)
        if same_id(key, ctx.actor_id):
            error("CONSULT_INVITEE_SELF_422", "不得邀请发起人本人", 422)
        if str(key) in seen:
            error("CONSULT_INVITEE_DUPLICATE_422", "受邀医师重复", 422)
        seen.add(str(key))
        if not is_physician(key):
            error("CONSULT_INVITEE_INVALID_422", "受邀人必须是活跃执业医师", 422)
        invitee_values.append(key)
    ctype = str(consult_type or "GENERAL").strip().upper() or "GENERAL"
    now = db_now()
    if due_at is not None:
        due = aware_datetime(due_at, "会诊时限")
        if due <= now:
            error("INVALID_REQUEST_422", "会诊时限必须晚于当前时间", 422)
    elif due_in_minutes is not None:
        due = now + timedelta(minutes=int(due_in_minutes))
        if due <= now:
            error("INVALID_REQUEST_422", "会诊时限无效", 422)
    else:
        due = now + timedelta(hours=DURATIONS.get(ctype, 24))
    duplicate = ConsultationRecord.objects.filter(
        encounter_id=encounter_id, consult_type=ctype, status__in=("INVITED", "ACCEPTED"),
    ).exists()
    if duplicate:
        error("CONSULT_DUPLICATE_ACTIVE_409", "同就诊同类型会诊已在进行中", 409)
    ctx.set_before({"consult_id": None, "encounter_id": str(encounter_id),
                    "consult_type": ctype, "status": None})
    ctx.set_reason(str(reason or ""), "CONSULT_REQUEST")
    request_no = f"CONS-{now.strftime('%Y%m%d%H%M%S')}-{uuid4().hex[:8].upper()}"
    consult = ConsultationRecord.objects.create(
        request_no=request_no, encounter_id=uuid_value(encounter_id),
        patient_id=uuid_value(encounter["patient_id"]), requester_id=ctx.actor_id,
        consult_type=ctype, status="INVITED", reason=str(reason or ""), due_at=due,
        version=0, created_at=now, updated_at=now,
    )
    consult = lock_one(ConsultationRecord, consult.pk)
    invites = [
        ConsultInvite.objects.create(consult=consult, invitee_id=invitee, status="PENDING", version=0)
        for invitee in invitee_values
    ]
    if invites:
        lock_many(ConsultInvite, [inv.pk for inv in invites])
    ConsultParticipant.objects.get_or_create(
        consult=consult, staff_id=ctx.actor_id, defaults={"role": "REQUESTER", "added_at": now},
    )
    for invitee in invitee_values:
        ConsultParticipant.objects.get_or_create(
            consult=consult, staff_id=invitee, defaults={"role": "INVITEE", "added_at": now},
        )
    ctx.set_after({"consult_id": str(consult.pk), "encounter_id": str(consult.encounter_id),
                   "consult_type": ctype, "status": "INVITED", "version": 0,
                   "invite_count": len(invites), "due_at": utc_iso(due)})
    ctx.emit("emr_consult", consult.pk, "ConsultRequested", consult_id=consult.pk,
             request_no=request_no, encounter_id=consult.encounter_id,
             consult_type=ctype, status="INVITED", due_at=utc_iso(due))
    ctx.emit("emr_consult", consult.pk, "ConsultInvited", consult_id=consult.pk,
             invite_ids=[inv.pk for inv in invites], invites=len(invites), status="INVITED")
    ctx.commit("CONSULT_REQUESTED", resource_type="emr_consult", resource_id=str(consult.pk))
    result = _consult_dto(consult, invites, [])
    result["invite_count"] = len(invites)
    return result


@command
def respond_consult(ctx, consult_id, decision=None, comment="", accept=None, reason="",
                    expected_version=None):
    _, consult, invites, grants = _lock_chain(consult_id)
    invite = _invite_for(invites, ctx.actor_id)
    if invite is None:
        error("CONSULT_NOT_INVITED_403", "仅受邀医师本人可应答", 403)
    action = _validate_decision(decision, accept)
    now = db_now()
    if consult.status == "EXPIRED" or invite.status == "EXPIRED":
        error("CONSULT_EXPIRED_409", "会诊邀请已过期", 409)
    if consult.status in TERMINAL or invite.status != "PENDING":
        error("CONSULT_ALREADY_RESPONDED_409", "会诊邀请已处理", 409)
    if expected_version is None:
        error("IF_MATCH_REQUIRED_428", "既有资源写命令需要 If-Match 强版本", 428)
    if type(expected_version) is not int or expected_version < 0:
        error("INVALID_REQUEST_422", "If-Match 版本格式无效", 422)
    if int(consult.version) != int(expected_version):
        error("CONSULT_ALREADY_RESPONDED_409", "会诊版本已变化", 409)
    if consult.status in ("INVITED", "ACCEPTED") and consult.due_at <= now:
        error("CONSULT_EXPIRED_409", "会诊邀请已过期", 409)
    if consult.status not in ("INVITED", "ACCEPTED"):
        error("CONSULT_ALREADY_RESPONDED_409", "会诊已终结", 409)
    ctx.set_before({"consult_id": str(consult.pk), "status": consult.status,
                    "version": int(consult.version), "invite_id": str(invite.pk),
                    "invite_status": invite.status})
    ctx.set_reason(str(reason or comment or ""), "CONSULT_RESPONSE")
    comment_text = str(comment or reason or "")
    invite.status = "ACCEPTED" if action == "ACCEPT" else "REJECTED"
    invite.responded_at = now
    invite.response_comment = comment_text
    invite.version = int(invite.version) + 1
    invite.updated_at = now
    invite.save(update_fields=["status", "responded_at", "response_comment", "version", "updated_at"])
    if action == "ACCEPT":
        new_status = "ACCEPTED"
        updated = ConsultationRecord.objects.filter(
            pk=consult.pk, version=int(consult.version),
        ).update(status=new_status, version=int(consult.version) + 1, updated_at=now)
        if updated != 1:
            error("CONSULT_ALREADY_RESPONDED_409", "会诊版本已变化", 409)
        consult.refresh_from_db()
        grant = ConsultGrant.objects.create(
            consult=consult, invitee_id=ctx.actor_id, encounter_id=consult.encounter_id,
            scope=list(CONSULT_SCOPE_DEFAULT), status="ACTIVE", granted_at=now,
            expires_at=consult.due_at, version=0, updated_at=now,
        )
        ctx.set_after({"consult_id": str(consult.pk), "status": "ACCEPTED",
                       "version": int(consult.version), "invite_id": str(invite.pk),
                       "invite_status": "ACCEPTED", "grant_id": str(grant.pk),
                       "grant_status": "ACTIVE", "scope": list(grant.scope),
                       "expires_at": utc_iso(grant.expires_at)})
        ctx.emit("emr_consult", consult.pk, "ConsultAccepted", consult_id=consult.pk,
                 invite_id=invite.pk, invitee_id=ctx.actor_id, status="ACCEPTED",
                 version=int(consult.version))
        ctx.emit("emr_consult", consult.pk, "ConsultGrantGranted", consult_id=consult.pk,
                 grant_id=grant.pk, invitee_id=ctx.actor_id, encounter_id=grant.encounter_id,
                 scope=list(grant.scope), expires_at=utc_iso(grant.expires_at), status="ACTIVE")
        ctx.commit("CONSULT_ACCEPTED", resource_type="emr_consult", resource_id=str(consult.pk))
        return {"consult_id": str(consult.pk), "status": "ACCEPTED", "invite_id": str(invite.pk),
                "invite_status": "ACCEPTED", "grant_id": str(grant.pk), "grant_status": "ACTIVE",
                "grant_expires_at": utc_iso(grant.expires_at), "expires_at": utc_iso(grant.expires_at),
                "version": int(consult.version), "consult_version": int(consult.version)}
    remaining = [inv.status for inv in invites if inv.pk != invite.pk]
    if any(status == "ACCEPTED" for status in remaining):
        new_status = "ACCEPTED"
    elif any(status == "PENDING" for status in remaining):
        new_status = "INVITED"
    else:
        new_status = "REJECTED"
    updated = ConsultationRecord.objects.filter(
        pk=consult.pk, version=int(consult.version),
    ).update(status=new_status, version=int(consult.version) + 1, updated_at=now)
    if updated != 1:
        error("CONSULT_ALREADY_RESPONDED_409", "会诊版本已变化", 409)
    consult.refresh_from_db()
    ctx.set_after({"consult_id": str(consult.pk), "status": consult.status,
                   "version": int(consult.version), "invite_id": str(invite.pk),
                   "invite_status": "REJECTED"})
    ctx.emit("emr_consult", consult.pk, "ConsultRejected", consult_id=consult.pk,
             invite_id=invite.pk, invitee_id=ctx.actor_id, status=consult.status,
             version=int(consult.version))
    ctx.commit("CONSULT_REJECTED", resource_type="emr_consult", resource_id=str(consult.pk))
    return {"consult_id": str(consult.pk), "status": consult.status, "invite_id": str(invite.pk),
            "invite_status": "REJECTED", "grant_id": None,
            "version": int(consult.version), "consult_version": int(consult.version)}



@command
def revise_consult_note(ctx, consult_id, note_id=None, content_json=None,
                        base_version_id=None, expected_version=None, content_jsonb=None,
                        content=None, reason_code="CONSULT_NOTE", reason_text="Consult note"):
    note_obj = lock_one(ClinicalNote, row(ClinicalNote, note_id).pk) if note_id is not None else None
    _, consult, invites, grants = _lock_chain(consult_id, prelocked_note=note_obj)
    invite, grant = _authorize_write_grant(consult, invites, grants, ctx.actor_id, note_obj)
    assert_note_writable(consult.encounter_id, note_obj.pk if note_obj else None, allow_temp=True)
    if content_json is None and content_jsonb is not None:
        content_json = content_jsonb
    body = content_json if content_json is not None else (content if content is not None else {})
    if not isinstance(body, dict):
        error("INVALID_REQUEST_422", "病历正文必须为结构化对象", 422)
    now = db_now()
    if note_obj is None:
        ctx.set_before({"note_id": None, "consult_id": str(consult.pk), "grant_id": str(grant.pk)})
        note_obj = ClinicalNote.objects.create(
            encounter_id=consult.encounter_id, patient_id=consult.patient_id,
            note_type="CONSULT_NOTE", consult_id=consult.pk, status="DRAFT", version=0,
            created_by=ctx.actor_id,
        )
        version_obj = ClinicalNoteVersion.objects.create(
            note=note_obj, version=1, content_json=jsonable(body), template_code="CONSULT_NOTE",
            template_version=1, snapshot_hash=_draft_hash(body), status="DRAFT",
            is_current=False, author_id=ctx.actor_id,
        )
        document_version = 1
        resulting_status = "DRAFT"
        note_version = 0
    else:
        if note_obj.status == "ARCHIVED":
            error("NOTE_ARCHIVED_423", "病历已归档冻结", 423)
        ctx.set_before({"note_id": str(note_obj.pk), "consult_id": str(consult.pk),
                        "grant_id": str(grant.pk), "status": note_obj.status,
                        "version": int(note_obj.version)})
        current = note_obj.versions.filter(is_current=True).order_by("-version").first()
        if expected_version is not None:
            allowed = {int(note_obj.version)}
            if current is not None:
                allowed.add(int(current.version))
            if type(expected_version) is not int or int(expected_version) not in allowed:
                error("NOTE_VERSION_CONFLICT_409", "病历版本已变化", 409)
        if base_version_id is not None and current is not None and not same_id(current.pk, base_version_id):
            error("NOTE_VERSION_CONFLICT_409", "基础版本不是当前版本", 409)
        if note_obj.status == "DRAFT":
            for old_draft in note_obj.versions.filter(status="DRAFT"):
                old_draft.status = "DISCARDED"
                old_draft.save(update_fields=["status", "updated_at"])
            max_no = note_obj.versions.order_by("-version").values_list("version", flat=True).first() or 0
            draft = ClinicalNoteVersion.objects.create(
                note=note_obj, version=int(max_no) + 1, content_json=jsonable(body),
                template_code="CONSULT_NOTE", template_version=1, snapshot_hash=_draft_hash(body),
                status="DRAFT", is_current=False, author_id=ctx.actor_id,
            )
            note_obj.version = int(note_obj.version) + 1
            note_obj.updated_at = now
            note_obj.save(update_fields=["version", "updated_at"])
            version_obj = draft
            document_version = int(draft.version)
            resulting_status = "DRAFT"
            note_version = int(note_obj.version)
        else:
            base = current
            if base is None:
                base = note_obj.versions.order_by("-version").first()
            if base is None or base.status not in ("SIGNED", "AMENDED"):
                error("NOTE_VERSION_CONFLICT_409", "没有可修订的已签版本", 409)
            for old in note_obj.versions.filter(is_current=True):
                old.is_current = False
                old.status = "AMENDED"
                old.save(update_fields=["is_current", "status"])
            max_no = note_obj.versions.order_by("-version").values_list("version", flat=True).first() or 0
            document_version = int(max_no) + 1
            version_obj = ClinicalNoteVersion.objects.create(
                note=note_obj, version=document_version, content_json=jsonable(body),
                template_code=base.template_code or "CONSULT_NOTE", template_version=base.template_version or 1,
                snapshot_hash=b"", status="DRAFT", is_current=True, author_id=ctx.actor_id,
                signed_at=now, amends_version_id=base.pk, reason_code=str(reason_code or "CONSULT_NOTE"),
                reason_text=str(reason_text or "Consult note"), authorized_by=ctx.actor_id,
            )
            payload = snapshot_payload(
                note_obj, version_obj, author_id=ctx.actor_id, signer_id=ctx.actor_id, signed_at=now,
            )
            snapshot = sha256_bytes(payload)
            version_obj.snapshot_hash = snapshot
            version_obj.status = "SIGNED"
            version_obj.save(update_fields=["snapshot_hash", "status", "updated_at"])
            NoteSignature.objects.create(
                version=version_obj, signer_id=ctx.actor_id, signer_role_snapshot=ctx.role,
                auth_method="CONSULT_GRANT",
                signature_hash=signature_digest(snapshot.hex(), ctx.actor_id, now), signed_at=now,
            )
            NoteRevisionAuth.objects.get_or_create(
                auth_type="CONSULT_GRANT", auth_ref_id=grant.pk,
                defaults={"note": note_obj, "base_version": base, "granted_by": ctx.actor_id,
                          "expires_at": now + timedelta(hours=1), "status": "ACTIVE"},
            )
            note_obj.current_version_id = version_obj.pk
            note_obj.status = "AMENDED"
            note_obj.version = int(note_obj.version) + 1
            note_obj.updated_at = now
            note_obj.save(update_fields=["current_version_id", "status", "version", "updated_at"])
            resulting_status = "SIGNED"
            note_version = int(note_obj.version)
    snapshot_hex = bytes(version_obj.snapshot_hash).hex() if version_obj.snapshot_hash else ""
    ctx.set_after({"note_id": str(note_obj.pk), "consult_id": str(consult.pk),
                   "version_id": str(version_obj.pk), "document_version": document_version,
                   "status": resulting_status, "note_version": note_version,
                   "grant_id": str(grant.pk), "snapshot_hash": snapshot_hex})
    ctx.emit("emr_consult", consult.pk, "ConsultNoteRevised", consult_id=consult.pk,
             note_id=note_obj.pk, version_id=version_obj.pk, document_version=document_version,
             grant_id=grant.pk, status=resulting_status, snapshot_hash=snapshot_hex)
    ctx.commit("CONSULT_NOTE_REVISED", resource_type="emr_consult", resource_id=str(consult.pk))
    return {"consult_id": str(consult.pk), "note_id": str(note_obj.pk),
            "version_id": str(version_obj.pk), "version": document_version,
            "document_version": document_version, "draft_version": document_version,
            "note_version": note_version, "status": resulting_status, "grant_id": str(grant.pk),
            "snapshot_hash": snapshot_hex, "content_json": jsonable(body)}
