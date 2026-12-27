"""会诊核心：DTO、L5 锁链、受邀授权校验。"""

from __future__ import annotations

from apps.kernel import facade as kernel

from ..models import (
    ClinicalNote, ConsultGrant, ConsultInvite, ConsultationRecord,
)
from .common import (
    CONSULT_SCOPE_DEFAULT, STAFF_ADMIN, attending_id_of, db_now, error, is_care_team,
    is_physician, lock_many, lock_one, row, same_id, utc_iso,
)


CONSULT_NOTE_TYPES = ("CONSULT_NOTE", "CONSULT", "CONSULTATION")
TERMINAL = ("COMPLETED", "REJECTED", "EXPIRED", "CANCELLED")
DURATIONS = {"URGENT": 2, "EMERGENCY": 2, "MDT": 72, "MULTI": 72, "MULTIDISCIPLINARY": 72}


def _consult_dto(consult, invites=(), grants=()):
    return {
        "consult_id": str(consult.pk), "request_no": consult.request_no,
        "encounter_id": str(consult.encounter_id), "patient_id": str(consult.patient_id),
        "requester_id": str(consult.requester_id), "consult_type": consult.consult_type,
        "status": consult.status, "due_at": utc_iso(consult.due_at),
        "completed_at": utc_iso(consult.completed_at) if consult.completed_at else None,
        "version": int(consult.version), "invites": [
            {"invite_id": str(inv.pk), "invitee_id": str(inv.invitee_id),
             "status": inv.status, "responded_at": utc_iso(inv.responded_at) if inv.responded_at else None,
             "version": int(inv.version)}
            for inv in invites
        ],
        "grants": [
            {"grant_id": str(g.pk), "invitee_id": str(g.invitee_id),
             "encounter_id": str(g.encounter_id), "scope": g.scope, "status": g.status,
             "granted_at": utc_iso(g.granted_at), "expires_at": utc_iso(g.expires_at),
             "revoked_at": utc_iso(g.revoked_at) if g.revoked_at else None}
            for g in grants
        ],
    }


def _lock_chain(consult_id, note_id=None, prelocked_note=None):
    note = prelocked_note
    if note is None and note_id is not None:
        note = lock_one(ClinicalNote, row(ClinicalNote, note_id).pk)
    elif note is None:
        note_ids = list(ClinicalNote.objects.filter(consult_id=consult_id).values_list("pk", flat=True))
        if note_ids:
            lock_many(ClinicalNote, note_ids)
    consult = lock_one(ConsultationRecord, consult_id)
    inv_ids = list(ConsultInvite.objects.filter(consult_id=consult.pk).values_list("pk", flat=True))
    invites = lock_many(ConsultInvite, inv_ids)
    gr_ids = list(ConsultGrant.objects.filter(consult_id=consult.pk).values_list("pk", flat=True))
    grants = lock_many(ConsultGrant, gr_ids)
    return note, consult, invites, grants


def _invite_for(invites, actor_id):
    for invite in invites:
        if same_id(invite.invitee_id, actor_id):
            return invite
    return None


def _is_current_attending(encounter_id, staff_id) -> bool:
    return same_id(attending_id_of(encounter_id), staff_id) and is_physician(staff_id)


def _active_grant(grants, actor_id, consult, encounter_id=None):
    now = db_now()
    for grant in grants:
        if not same_id(grant.invitee_id, actor_id):
            continue
        if grant.status != "ACTIVE":
            continue
        if grant.expires_at <= now:
            continue
        target_enc = encounter_id or consult.encounter_id
        if not same_id(grant.encounter_id, target_enc):
            continue
        return grant
    return None


def _check_scope(grant):
    scope = grant.scope if isinstance(grant.scope, list) else []
    if "CONSULT_NOTE" not in scope and "*" not in scope:
        error("CONSULT_GRANT_SCOPE_VIOLATION_403", "会诊授权范围不包含会诊文书", 403)
    return scope


def _validate_decision(decision, accept):
    value = kernel.registry.vocabularies.normalize_consult_decision(decision, accept)
    if value in ("ACCEPT", "REJECT"):
        return value
    error("INVALID_REQUEST_422", "应答决定无效", 422)



def _authorize_write_grant(consult, invites, grants, actor_id, note=None):
    invite = _invite_for(invites, actor_id)
    if invite is None:
        error("CONSULT_GRANT_REQUIRED_403", "缺少会诊协作授权", 403)
    any_grant = next((g for g in grants if same_id(g.invitee_id, actor_id)), None)
    if consult.status in TERMINAL:
        if any_grant is not None and (any_grant.status != "ACTIVE" or any_grant.expires_at <= db_now()):
            error("CONSULT_GRANT_REVOKED_403", "会诊授权已回收", 403)
        error("CONSULT_GRANT_REQUIRED_403", "会诊授权未签发", 403)
    if consult.status != "ACCEPTED" or invite.status != "ACCEPTED":
        error("CONSULT_GRANT_REQUIRED_403", "会诊尚未被接受", 403)
    grant = _active_grant(grants, actor_id, consult)
    if grant is None:
        if any_grant is not None and any_grant.status != "ACTIVE":
            error("CONSULT_GRANT_REVOKED_403", "会诊授权已回收", 403)
        if any_grant is not None and any_grant.expires_at <= db_now():
            error("CONSULT_GRANT_REVOKED_403", "会诊授权已过期", 403)
        error("CONSULT_GRANT_REQUIRED_403", "缺少会诊协作授权", 403)
    _check_scope(grant)
    if note is not None:
        if not same_id(note.encounter_id, consult.encounter_id):
            error("CONSULT_GRANT_SCOPE_VIOLATION_403", "会诊文书超出就诊范围", 403)
        if note.consult_id and not same_id(note.consult_id, consult.pk):
            error("CONSULT_GRANT_SCOPE_VIOLATION_403", "病历不属于该会诊", 403)
        if note.note_type not in CONSULT_NOTE_TYPES:
            error("CONSULT_GRANT_SCOPE_VIOLATION_403", "授权仅限会诊文书", 403)
    return invite, grant



def _allowed_terminal_actor(ctx, consult, invites, actor_id) -> bool:
    if _is_current_attending(consult.encounter_id, actor_id):
        return True
    invite = _invite_for(invites, actor_id)
    return invite is not None and invite.status == "ACCEPTED"
