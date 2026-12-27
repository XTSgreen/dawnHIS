"""会诊生命周期：完成、取消、过期回收与授权即时撤销。"""

from __future__ import annotations

from django.db import transaction

from ..models import (
    ClinicalNote, ConsultGrant, ConsultInvite, ConsultationRecord,
)
from .common import aware_datetime, db_now, error, lock_many, lock_one, same_id, utc_iso
from .consult_core import (
    TERMINAL, _allowed_terminal_actor, _invite_for, _is_current_attending, _lock_chain,
)
from .runtime import command, record_system_event


def _revoke_grants(ctx, consult, grants, now):
    revoked = []
    for grant in grants:
        if grant.status != "ACTIVE":
            continue
        grant.status = "REVOKED"
        grant.revoked_at = now
        grant.version = int(grant.version) + 1
        grant.updated_at = now
        grant.save(update_fields=["status", "revoked_at", "version", "updated_at"])
        revoked.append(grant)
        ctx.emit("emr_consult", consult.pk, "ConsultGrantRevoked", consult_id=consult.pk,
                 grant_id=grant.pk, invitee_id=grant.invitee_id, status="REVOKED")
    return revoked


def _allowed_terminal_actor(ctx, consult, invites, actor_id) -> bool:
    if _is_current_attending(consult.encounter_id, actor_id):
        return True
    invite = _invite_for(invites, actor_id)
    return invite is not None and invite.status == "ACCEPTED"


@command
def complete_consult(ctx, consult_id, conclusion="", expected_version=None):
    _, consult, invites, grants = _lock_chain(consult_id)
    if not _allowed_terminal_actor(ctx, consult, invites, ctx.actor_id):
        error("FORBIDDEN_403", "无权完成会诊", 403)
    if consult.status in TERMINAL:
        error("CONSULT_TERMINAL_409", "会诊已终结", 409)
    if consult.status != "ACCEPTED":
        error("CONSULT_NOT_ACCEPTED_409", "会诊尚未被接受", 409)
    if expected_version is None:
        error("IF_MATCH_REQUIRED_428", "既有资源写命令需要 If-Match 强版本", 428)
    if type(expected_version) is not int or int(consult.version) != int(expected_version):
        error("CONSULT_VERSION_STALE_409", "会诊版本已变化", 409)
    now = db_now()
    ctx.set_before({"consult_id": str(consult.pk), "status": consult.status,
                    "version": int(consult.version), "active_grants": sum(
                        1 for g in grants if g.status == "ACTIVE")})
    ctx.set_reason(str(conclusion or ""), "CONSULT_COMPLETE")
    updated = ConsultationRecord.objects.filter(
        pk=consult.pk, version=int(consult.version), status="ACCEPTED",
    ).update(status="COMPLETED", conclusion=str(conclusion or ""), completed_at=now,
             version=int(consult.version) + 1, updated_at=now)
    if updated != 1:
        error("CONSULT_VERSION_STALE_409", "会诊版本已变化", 409)
    consult.status = "COMPLETED"
    consult.completed_at = now
    consult.conclusion = str(conclusion or "")
    consult.version = int(consult.version) + 1
    consult.updated_at = now
    revoked = _revoke_grants(ctx, consult, grants, now)
    ctx.set_after({"consult_id": str(consult.pk), "status": "COMPLETED",
                   "version": int(consult.version), "revoked_grants": len(revoked),
                   "grant_ids": [str(g.pk) for g in revoked]})
    ctx.emit("emr_consult", consult.pk, "ConsultCompleted", consult_id=consult.pk,
             status="COMPLETED", version=int(consult.version), revoked_grants=len(revoked))
    ctx.commit("CONSULT_COMPLETED", resource_type="emr_consult", resource_id=str(consult.pk))
    return {"consult_id": str(consult.pk), "status": "COMPLETED", "version": int(consult.version),
            "revoked_grants": len(revoked), "grant_ids": [str(g.pk) for g in revoked],
            "completed_at": utc_iso(now)}


@command
def cancel_consult(ctx, consult_id, reason="", expected_version=None):
    _, consult, invites, grants = _lock_chain(consult_id)
    if not _allowed_terminal_actor(ctx, consult, invites, ctx.actor_id):
        error("FORBIDDEN_403", "无权取消会诊", 403)
    if consult.status in TERMINAL:
        error("CONSULT_TERMINAL_409", "会诊已终结", 409)
    if consult.status not in ("INVITED", "ACCEPTED"):
        error("CONSULT_TERMINAL_409", "会诊状态不可取消", 409)
    if expected_version is None:
        error("IF_MATCH_REQUIRED_428", "既有资源写命令需要 If-Match 强版本", 428)
    if type(expected_version) is not int or int(consult.version) != int(expected_version):
        error("CONSULT_VERSION_STALE_409", "会诊版本已变化", 409)
    now = db_now()
    ctx.set_before({"consult_id": str(consult.pk), "status": consult.status,
                    "version": int(consult.version)})
    ctx.set_reason(str(reason or ""), "CONSULT_CANCEL")
    updated = ConsultationRecord.objects.filter(
        pk=consult.pk, version=int(consult.version),
    ).update(status="CANCELLED", version=int(consult.version) + 1, updated_at=now)
    if updated != 1:
        error("CONSULT_VERSION_STALE_409", "会诊版本已变化", 409)
    consult.status = "CANCELLED"
    consult.version = int(consult.version) + 1
    consult.updated_at = now
    for invite in invites:
        if invite.status == "PENDING":
            invite.status = "CANCELLED"
            invite.version = int(invite.version) + 1
            invite.updated_at = now
            invite.save(update_fields=["status", "version", "updated_at"])
    revoked = _revoke_grants(ctx, consult, grants, now)
    ctx.set_after({"consult_id": str(consult.pk), "status": "CANCELLED",
                   "version": int(consult.version), "revoked_grants": len(revoked),
                   "grant_ids": [str(g.pk) for g in revoked]})
    ctx.emit("emr_consult", consult.pk, "ConsultCancelled", consult_id=consult.pk,
             status="CANCELLED", version=int(consult.version), revoked_grants=len(revoked))
    ctx.commit("CONSULT_CANCELLED", resource_type="emr_consult", resource_id=str(consult.pk))
    return {"consult_id": str(consult.pk), "status": "CANCELLED", "version": int(consult.version),
            "revoked_grants": len(revoked), "grant_ids": [str(g.pk) for g in revoked]}

def expire_consults(now=None):
    reference = aware_datetime(now, "参考时间") if now is not None else db_now()
    ids = list(
        ConsultationRecord.objects.filter(
            status__in=("INVITED", "ACCEPTED"), due_at__lte=reference,
        ).order_by("pk").values_list("pk", flat=True)
    )
    expired_ids, revoked_total = [], 0
    for consult_id in ids:
        with transaction.atomic():
            note_ids = list(ClinicalNote.objects.filter(consult_id=consult_id).values_list("pk", flat=True))
            if note_ids:
                lock_many(ClinicalNote, note_ids)
            consult = lock_one(ConsultationRecord, consult_id)
            if consult.status not in ("INVITED", "ACCEPTED") or consult.due_at > reference:
                continue
            inv_ids = list(ConsultInvite.objects.filter(consult_id=consult_id).values_list("pk", flat=True))
            invites = lock_many(ConsultInvite, inv_ids)
            gr_ids = list(ConsultGrant.objects.filter(consult_id=consult_id).values_list("pk", flat=True))
            grants = lock_many(ConsultGrant, gr_ids)
            ConsultationRecord.objects.filter(pk=consult.pk, version=int(consult.version)).update(
                status="EXPIRED", version=int(consult.version) + 1, updated_at=reference,
            )
            for invite in invites:
                if invite.status == "PENDING":
                    invite.status = "EXPIRED"
                    invite.version = int(invite.version) + 1
                    invite.updated_at = reference
                    invite.save(update_fields=["status", "version", "updated_at"])
            revoked_ids = []
            for grant in grants:
                if grant.status == "ACTIVE":
                    grant.status = "REVOKED"
                    grant.revoked_at = reference
                    grant.version = int(grant.version) + 1
                    grant.updated_at = reference
                    grant.save(update_fields=["status", "revoked_at", "version", "updated_at"])
                    revoked_ids.append(str(grant.pk))
            expired_ids.append(str(consult.pk))
            revoked_total += len(revoked_ids)
            record_system_event(
                "emr_consult", consult.pk, "ConsultExpired",
                {"consult_id": str(consult.pk), "status": "EXPIRED",
                 "version": int(consult.version) + 1, "revoked_grants": len(revoked_ids)},
                action="CONSULT_EXPIRED", detail={"consult_id": str(consult.pk),
                                                  "revoked_grants": len(revoked_ids)},
            )
    return {"expired_count": len(expired_ids), "expired": len(expired_ids),
            "consult_ids": expired_ids, "revoked_grants": revoked_total}


expire_consultations = expire_consults
expire_consult_timeouts = expire_consults
