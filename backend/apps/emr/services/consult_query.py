"""会诊只读查询与授权校验辅助。"""

from __future__ import annotations

from django.db import transaction

from apps.kernel import facade as kernel

from ..models import ClinicalNote, ConsultGrant, ConsultInvite, ConsultationRecord
from .common import STAFF_ADMIN, encounter_dto, error, is_care_team, lock_one, row, same_id, staff_snapshot
from .consult_core import _authorize_write_grant, _lock_chain, _consult_dto


def get_consult(consult_id=None, encounter_id=None, actor=None):
    from .common import staff_snapshot

    staff = staff_snapshot(actor)
    if consult_id is not None:
        consult = row(ConsultationRecord, consult_id)
        invites = list(ConsultInvite.objects.filter(consult_id=consult.pk).order_by("pk"))
        grants = list(ConsultGrant.objects.filter(consult_id=consult.pk).order_by("pk"))
        permitted = (
            same_id(consult.requester_id, staff["id"])
            or is_care_team(consult.encounter_id, staff["id"])
            or any(same_id(inv.invitee_id, staff["id"]) for inv in invites)
            or staff.get("role") in STAFF_ADMIN
        )
        if not permitted:
            try:
                from apps.kernel import facade as kernel

                kernel.record_audit(
                    actor_id=str(staff["id"]), actor_role=staff.get("role", ""),
                    action="CONSULT_VIEW", resource_type="emr_consult",
                    resource_id=str(consult.pk), result="DENIED", detail={"code": "FORBIDDEN_403"},
                )
            except Exception:
                pass
            error("FORBIDDEN_403", "无权查看该会诊", 403)
        return _consult_dto(consult, invites, grants)
    if encounter_id is not None:
        encounter = encounter_dto(encounter_id)
        same_department = bool(
            staff.get("department_code")
            and staff.get("department_code") == encounter.get("department_code")
        )
        base_relation = (
            is_care_team(encounter_id, staff["id"])
            or staff.get("role") in STAFF_ADMIN
            or same_department
        )
        consults = list(
            ConsultationRecord.objects.filter(encounter_id=encounter_id).order_by("-created_at")
        )
        consult_ids = [item.pk for item in consults]
        invited_ids = set(
            ConsultInvite.objects.filter(
                consult_id__in=consult_ids, invitee_id=staff["id"],
            ).values_list("consult_id", flat=True)
        ) if consult_ids else set()
        visible = [
            item for item in consults
            if base_relation
            or same_id(item.requester_id, staff["id"])
            or item.pk in invited_ids
        ]
        if not base_relation and not visible:
            error("FORBIDDEN_403", "无权查看该就诊会诊", 403)
        return {"encounter_id": str(encounter["encounter_id"]),
                "consults": [_consult_dto(item) for item in visible],
                "count": len(visible)}
    error("CONSULT_NOT_FOUND_404", "缺少会诊标识", 404)


def authorize_consult_write(actor, note_id=None, consult_id=None, action="CONSULT_NOTE"):
    from .common import staff_snapshot

    staff = staff_snapshot(actor)
    note = None
    if note_id is not None:
        note = row(ClinicalNote, note_id)
        consult_id = consult_id or note.consult_id
    if consult_id is None:
        error("CONSULT_GRANT_REQUIRED_403", "缺少会诊授权引用", 403)
    with transaction.atomic():
        if note is not None:
            note = lock_one(ClinicalNote, note.pk)
        _, consult, invites, grants = _lock_chain(consult_id, prelocked_note=note)
        _, grant = _authorize_write_grant(consult, invites, grants, staff["id"], note)
    return {"allowed": True, "consult_id": str(consult.pk), "grant_id": str(grant.pk),
            "scope": grant.scope, "invitee_id": str(grant.invitee_id)}


def has_active_consult_grant(actor, consult_id, note_id=None) -> bool:
    try:
        authorize_consult_write(actor, note_id=note_id, consult_id=consult_id)
        return True
    except Exception:
        return False
