"""归档冻结、双审限时解冻、法律留置与归档释放服务。"""

from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.db.models import F, Q

from apps.kernel import facade as kernel

from ..models import (
    ArchiveUnfreezeRequest, ClinicalNote, ClinicalNoteVersion, LegalHold, MedicalRecordArchive,
)
from .common import (
    STAFF_ADMIN, aware_datetime, db_now, error, get_active_archive, lock_many, row, same_id,
    utc_iso, uuid_value,
)
from .runtime import command, record_system_event


def _lock_encounter_notes(encounter_id):
    ids = list(ClinicalNote.objects.filter(encounter_id=encounter_id).values_list("pk", flat=True))
    return lock_many(ClinicalNote, ids) if ids else []


@command
def freeze_archive(ctx, encounter_id, batch=None, freeze_reason=None, reason=None,
                   expected_version=None):
    from .common import encounter_dto

    if ctx.staff.get("role") not in STAFF_ADMIN:
        error("FORBIDDEN_403", "无权执行归档冻结", 403)
    encounter = encounter_dto(encounter_id)
    notes = _lock_encounter_notes(encounter_id)
    archive = get_active_archive(encounter_id)
    if archive is not None and archive.status == "FROZEN":
        error("ARCHIVE_ALREADY_FROZEN_409", "病历已归档冻结", 409)
    if archive is not None and expected_version is not None and int(archive.version) != int(expected_version):
        error("VERSION_STALE_409", "归档版本已变化", 409)
    reason_text = str(freeze_reason if freeze_reason is not None else (reason or ""))
    now = db_now()
    ctx.set_before({"archive_id": str(archive.pk) if archive else None,
                    "encounter_id": str(encounter_id),
                    "status": archive.status if archive else None,
                    "affected_notes": len(notes)})
    ctx.set_reason(reason_text, "ARCHIVE")
    if archive is None:
        archive = MedicalRecordArchive.objects.create(
            encounter_id=uuid_value(encounter_id), patient_id=uuid_value(encounter["patient_id"]),
            status="FROZEN", freeze_reason=reason_text, frozen_at=now, frozen_by=ctx.actor_id,
            legal_hold=False, version=0,
        )
    else:
        archive.status = "FROZEN"
        archive.freeze_reason = reason_text
        archive.frozen_at = now
        archive.frozen_by = ctx.actor_id
        archive.legal_hold = LegalHold.objects.filter(
            Q(archive=archive) | Q(encounter_id=archive.encounter_id), status="ACTIVE",
        ).exists()
        archive.version = int(archive.version) + 1
        archive.updated_at = now
        archive.save(update_fields=[
            "status", "freeze_reason", "frozen_at", "frozen_by", "legal_hold", "version", "updated_at",
        ])
    note_ids = [note.pk for note in notes]
    if note_ids:
        ClinicalNote.objects.filter(pk__in=note_ids).update(
            status="ARCHIVED", version=F("version") + 1, updated_at=now,
        )
        ClinicalNoteVersion.objects.filter(note_id__in=note_ids).update(frozen_at=now)
    ctx.set_after({"archive_id": str(archive.pk), "encounter_id": str(encounter_id),
                   "status": "FROZEN", "affected_notes": len(notes),
                   "patient_id": str(archive.patient_id), "version": int(archive.version)})
    ctx.emit("emr_archive", archive.pk, "EncounterArchived", archive_id=archive.pk,
             encounter_id=archive.encounter_id, status="FROZEN",
             affected_notes=len(notes), version=int(archive.version))
    ctx.commit("ENCOUNTER_ARCHIVED_FROZEN", resource_type="emr_archive",
               resource_id=str(archive.pk))
    return {"archive_id": str(archive.pk), "encounter_id": str(archive.encounter_id),
            "status": "FROZEN", "affected_notes": len(notes), "version": int(archive.version),
            "frozen_at": utc_iso(archive.frozen_at)}



@command
def request_unfreeze(ctx, encounter_id=None, scope=None, reason="", ttl_hours=24,
                     archive_id=None, scope_json=None, unfreeze_reason=None, expires_at=None):
    if ctx.staff.get("role") not in STAFF_ADMIN:
        error("FORBIDDEN_403", "无权申请解冻", 403)
    if archive_id is not None:
        archive = row(MedicalRecordArchive, archive_id)
    else:
        if encounter_id is None:
            error("INVALID_REQUEST_422", "缺少归档或就诊标识", 422)
        archive = get_active_archive(uuid_value(encounter_id))
        if archive is None:
            error("UNFREEZE_NOT_FROZEN_409", "病历未归档冻结", 409)
    if archive.status == "UNFROZEN_TEMP":
        error("UNFREEZE_DUPLICATE_OPEN_409", "已存在进行中的解冻窗口", 409)
    if archive.status != "FROZEN":
        error("UNFREEZE_NOT_FROZEN_409", "病历未归档冻结", 409)
    open_request = ArchiveUnfreezeRequest.objects.filter(
        archive=archive, status__in=("REQUESTED", "APPROVED", "ACTIVE"),
    ).exists()
    if open_request:
        error("UNFREEZE_DUPLICATE_OPEN_409", "已存在未完结的解冻申请", 409)
    reason_text = str(unfreeze_reason if unfreeze_reason is not None else (reason or "")).strip()
    if not reason_text:
        error("INVALID_REQUEST_422", "解冻申请必须填写原因", 422)
    now = db_now()
    window_end = now + timedelta(hours=float(ttl_hours or 24))
    if expires_at is not None:
        window_end = aware_datetime(expires_at, "解冻到期时间")
        if window_end <= now:
            error("INVALID_REQUEST_422", "解冻到期时间必须晚于当前时间", 422)
    scope_data = scope_json if scope_json is not None else scope
    if scope_data is None:
        scope_data = {}
    elif isinstance(scope_data, (list, tuple)):
        scope_data = {"note_ids": [str(item) for item in scope_data]}
    elif not isinstance(scope_data, dict):
        error("INVALID_REQUEST_422", "解冻范围格式无效", 422)
    ctx.set_before({"archive_id": str(archive.pk), "status": archive.status,
                    "version": int(archive.version)})
    ctx.set_reason(reason_text, "UNFREEZE_REQUEST")
    req = ArchiveUnfreezeRequest.objects.create(
        archive=archive, scope_json=scope_data, reason=reason_text,
        requester_id=ctx.actor_id, expires_at=window_end, status="REQUESTED", version=0,
    )
    ctx.set_after({"archive_id": str(archive.pk), "unfreeze_request_id": str(req.pk),
                   "status": "REQUESTED", "version": 0,
                   "expires_at": utc_iso(window_end)})
    ctx.emit("emr_archive", archive.pk, "ArchiveUnfreezeRequested",
             archive_id=archive.pk, unfreeze_request_id=req.pk,
             encounter_id=archive.encounter_id, status="REQUESTED")
    ctx.commit("ARCHIVE_UNFREEZE_REQUESTED", resource_type="emr_archive",
               resource_id=str(archive.pk))
    return {"unfreeze_request_id": str(req.pk), "archive_id": str(archive.pk),
            "status": "REQUESTED", "expires_at": utc_iso(window_end), "version": 0}


@command
def approve_unfreeze(ctx, request_id, password=None, reauth_password=None, auth_password=None,
                     expires_at=None, ttl_hours=None, expected_version=None):
    if ctx.staff.get("role") not in STAFF_ADMIN:
        error("FORBIDDEN_403", "无权审批解冻", 403)
    supplied = password if password is not None else (
        reauth_password if reauth_password is not None else auth_password
    )
    if not supplied or not kernel.verify_staff_password(ctx.actor_id, str(supplied)):
        error("UNFREEZE_REAUTH_FAILED_403", "第二审批人独立重认证失败", 403)
    req = ArchiveUnfreezeRequest.objects.select_for_update().filter(pk=uuid_value(request_id)).first()
    if req is None:
        error("NOT_FOUND_404", "解冻申请不存在", 404)
    if same_id(req.requester_id, ctx.actor_id):
        error("UNFREEZE_SELF_APPROVAL_403", "申请人不得自批解冻", 403)
    if req.status != "REQUESTED":
        error("UNFREEZE_STALE_409", "解冻申请状态已变化", 409)
    if expected_version is not None and int(req.version) != int(expected_version):
        error("UNFREEZE_STALE_409", "解冻申请版本已变化", 409)
    archive = MedicalRecordArchive.objects.select_for_update().get(pk=req.archive_id)
    now = db_now()
    if expires_at is not None:
        window_end = aware_datetime(expires_at, "解冻到期时间")
    elif ttl_hours is not None:
        window_end = now + timedelta(hours=float(ttl_hours))
    else:
        window_end = req.expires_at or (now + timedelta(hours=24))
    if window_end <= now:
        error("UNFREEZE_STALE_409", "解冻窗口已过期", 409)
    ctx.set_before({"unfreeze_request_id": str(req.pk), "archive_id": str(archive.pk),
                    "status": req.status, "archive_status": archive.status,
                    "version": int(req.version)})
    req.approver_id = ctx.actor_id
    req.approved_at = now
    req.expires_at = window_end
    req.status = "APPROVED"
    req.version = int(req.version) + 1
    req.updated_at = now
    req.save(update_fields=[
        "approver_id", "approved_at", "expires_at", "status", "version", "updated_at",
    ])
    archive.status = "UNFROZEN_TEMP"
    archive.version = int(archive.version) + 1
    archive.updated_at = now
    archive.save(update_fields=["status", "version", "updated_at"])
    ctx.set_after({"unfreeze_request_id": str(req.pk), "archive_id": str(archive.pk),
                   "status": "APPROVED", "archive_status": "UNFROZEN_TEMP",
                   "expires_at": utc_iso(window_end), "version": int(req.version)})
    ctx.emit("emr_archive", archive.pk, "ArchiveUnfrozenTemp", archive_id=archive.pk,
             unfreeze_request_id=req.pk, status="APPROVED",
             expires_at=utc_iso(window_end), version=int(req.version))
    ctx.commit("ARCHIVE_UNFREEZE_APPROVED", resource_type="emr_archive",
               resource_id=str(archive.pk))
    return {"unfreeze_request_id": str(req.pk), "archive_id": str(archive.pk),
            "status": "APPROVED", "window_status": "ACTIVE",
            "approver_id": str(req.approver_id), "expires_at": utc_iso(window_end),
            "version": int(req.version)}


def freeze_after_window(now=None):
    reference = aware_datetime(now, "参考时间") if now is not None else db_now()
    candidates = list(
        ArchiveUnfreezeRequest.objects.filter(
            status__in=("APPROVED", "ACTIVE"), expires_at__isnull=False, expires_at__lte=reference,
        ).order_by("pk").values_list("pk", flat=True)
    )
    expired_ids = []
    refrozen = 0
    for req_id in candidates:
        with transaction.atomic():
            req = ArchiveUnfreezeRequest.objects.select_for_update().filter(pk=req_id).first()
            if req is None or req.status not in ("APPROVED", "ACTIVE") or req.expires_at is None:
                continue
            if req.expires_at > reference:
                continue
            archive = MedicalRecordArchive.objects.select_for_update().get(pk=req.archive_id)
            note_ids = list(ClinicalNote.objects.filter(encounter_id=archive.encounter_id).values_list("pk", flat=True))
            if note_ids:
                lock_many(ClinicalNote, note_ids)
            req.status = "EXPIRED"
            req.version = int(req.version) + 1
            req.updated_at = reference
            req.save(update_fields=["status", "version", "updated_at"])
            expired_ids.append(str(req.pk))
            still_open = ArchiveUnfreezeRequest.objects.filter(
                archive=archive, status__in=("APPROVED", "ACTIVE"),
                expires_at__isnull=False, expires_at__gt=reference,
            ).exists()
            if archive.status == "UNFROZEN_TEMP" and not still_open:
                archive.status = "FROZEN"
                archive.frozen_at = reference
                archive.version = int(archive.version) + 1
                archive.updated_at = reference
                archive.save(update_fields=["status", "frozen_at", "version", "updated_at"])
                refrozen += 1
                record_system_event(
                    "emr_archive", archive.pk, "ArchiveRefrozenAfterWindow",
                    {"archive_id": str(archive.pk), "encounter_id": str(archive.encounter_id),
                     "status": "FROZEN", "unfreeze_request_id": str(req.pk)},
                    action="ARCHIVE_REFROZEN_AFTER_WINDOW",
                    detail={"archive_id": str(archive.pk), "unfreeze_request_id": str(req.pk),
                            "refrozen": True},
                )
    return {"refrozen_count": refrozen, "refrozen": refrozen, "expired_count": len(expired_ids),
            "expired": len(expired_ids), "expired_request_ids": expired_ids}


@command
def release_archive(ctx, archive_id=None, encounter_id=None, reason="", expected_version=None):
    if ctx.staff.get("role") not in STAFF_ADMIN:
        error("FORBIDDEN_403", "无权释放归档", 403)
    if archive_id is not None:
        archive = MedicalRecordArchive.objects.select_for_update().filter(pk=uuid_value(archive_id)).first()
    else:
        archive = get_active_archive(uuid_value(encounter_id))
    if archive is None:
        error("NOT_FOUND_404", "归档记录不存在", 404)
    if archive.status == "RELEASED":
        error("ARCHIVE_ALREADY_RELEASED_409", "归档已释放", 409)
    if expected_version is not None and int(archive.version) != int(expected_version):
        error("VERSION_STALE_409", "归档版本已变化", 409)
    active_hold = LegalHold.objects.filter(
        Q(archive=archive) | Q(encounter_id=archive.encounter_id), status="ACTIVE",
    ).exists()
    if archive.legal_hold or active_hold:
        error("ARCHIVE_BLOCKED_LEGAL_409", "法律留置期间禁止释放归档", 409)
    ctx.set_before({"archive_id": str(archive.pk), "encounter_id": str(archive.encounter_id),
                    "status": archive.status, "version": int(archive.version)})
    ctx.set_reason(str(reason or ""), "ARCHIVE_RELEASE")
    now = db_now()
    archive.status = "RELEASED"
    archive.version = int(archive.version) + 1
    archive.updated_at = now
    archive.save(update_fields=["status", "version", "updated_at"])
    ctx.set_after({"archive_id": str(archive.pk), "encounter_id": str(archive.encounter_id),
                   "status": "RELEASED", "version": int(archive.version)})
    ctx.emit("emr_archive", archive.pk, "ArchiveReleased", archive_id=archive.pk,
             encounter_id=archive.encounter_id, status="RELEASED", version=int(archive.version))
    ctx.commit("ARCHIVE_RELEASED", resource_type="emr_archive", resource_id=str(archive.pk))
    return {"archive_id": str(archive.pk), "encounter_id": str(archive.encounter_id),
            "status": "RELEASED", "version": int(archive.version),
            "released_at": utc_iso(now)}


@command
def register_legal_hold(ctx, encounter_id=None, archive_id=None, authority=None,
                        reference_no=None, end_at=None, reason="", legal_reason=None):
    if ctx.staff.get("role") not in STAFF_ADMIN:
        error("FORBIDDEN_403", "无权登记法律留置", 403)
    archive = None
    if archive_id is not None:
        archive = row(MedicalRecordArchive, archive_id)
        encounter_id = archive.encounter_id
    elif encounter_id is not None:
        archive = get_active_archive(uuid_value(encounter_id))
    if encounter_id is None:
        error("INVALID_REQUEST_422", "缺少就诊或归档标识", 422)
    authority_text = str(authority or "").strip()
    reference_text = str(reference_no or "").strip()
    if not authority_text or not reference_text:
        error("INVALID_REQUEST_422", "法律留置必须提供机关与文号", 422)
    if LegalHold.objects.filter(reference_no=reference_text).exists():
        error("LEGAL_HOLD_DUPLICATE_409", "法律留置文号已存在", 409)
    now = db_now()
    end_time = aware_datetime(end_at, "留置截止时间") if end_at is not None else None
    if end_time is not None and end_time <= now:
        error("INVALID_REQUEST_422", "留置截止时间无效", 422)
    hold = LegalHold.objects.create(
        archive=archive, encounter_id=uuid_value(encounter_id), authority=authority_text,
        reference_no=reference_text, start_at=now, end_at=end_time, status="ACTIVE", version=0,
    )
    if archive is not None:
        archive.legal_hold = True
        archive.version = int(archive.version) + 1
        archive.updated_at = now
        archive.save(update_fields=["legal_hold", "version", "updated_at"])
    ctx.set_before({"legal_hold_id": None, "encounter_id": str(encounter_id),
                    "archive_id": str(archive.pk) if archive else None})
    ctx.set_reason(str(legal_reason or reason or ""), "LEGAL_HOLD")
    ctx.set_after({"legal_hold_id": str(hold.pk), "encounter_id": str(hold.encounter_id),
                   "archive_id": str(archive.pk) if archive else None, "status": "ACTIVE",
                   "reference_hash": kernel_digest_reference(reference_text)})
    ctx.emit("emr_archive", archive.pk if archive else hold.encounter_id, "LegalHoldRegistered",
             legal_hold_id=hold.pk, encounter_id=hold.encounter_id,
             archive_id=archive.pk if archive else None, status="ACTIVE")
    ctx.commit("LEGAL_HOLD_REGISTERED", resource_type="emr_legal_hold", resource_id=str(hold.pk))
    return {"legal_hold_id": str(hold.pk), "hold_id": str(hold.pk),
            "archive_id": str(archive.pk) if archive else None,
            "encounter_id": str(hold.encounter_id), "status": "ACTIVE", "version": 0}


def kernel_digest_reference(value: str) -> str:
    from .common import digest

    return digest(value, purpose="emr-legal-reference")


@command
def release_legal_hold(ctx, hold_id, reason="", expected_version=None):
    if ctx.staff.get("role") not in STAFF_ADMIN:
        error("FORBIDDEN_403", "无权解除法律留置", 403)
    hold = LegalHold.objects.select_for_update().filter(pk=uuid_value(hold_id)).first()
    if hold is None:
        error("NOT_FOUND_404", "法律留置不存在", 404)
    if hold.status != "ACTIVE":
        error("LEGAL_HOLD_NOT_ACTIVE_409", "法律留置已解除", 409)
    if expected_version is not None and int(hold.version) != int(expected_version):
        error("VERSION_STALE_409", "法律留置版本已变化", 409)
    now = db_now()
    ctx.set_before({"legal_hold_id": str(hold.pk), "status": hold.status,
                    "version": int(hold.version)})
    ctx.set_reason(str(reason or ""), "LEGAL_HOLD_RELEASE")
    hold.status = "RELEASED"
    hold.released_at = now
    hold.version = int(hold.version) + 1
    hold.updated_at = now
    hold.save(update_fields=["status", "released_at", "version", "updated_at"])
    if hold.archive_id:
        archive = MedicalRecordArchive.objects.filter(pk=hold.archive_id).first()
        if archive is not None:
            other = LegalHold.objects.filter(
                Q(archive=archive) | Q(encounter_id=archive.encounter_id), status="ACTIVE",
            ).exists()
            archive.legal_hold = other
            archive.version = int(archive.version) + 1
            archive.updated_at = now
            archive.save(update_fields=["legal_hold", "version", "updated_at"])
    ctx.set_after({"legal_hold_id": str(hold.pk), "status": "RELEASED",
                   "version": int(hold.version)})
    ctx.emit("emr_archive", hold.encounter_id, "LegalHoldReleased",
             legal_hold_id=hold.pk, encounter_id=hold.encounter_id, status="RELEASED")
    ctx.commit("LEGAL_HOLD_RELEASED", resource_type="emr_legal_hold", resource_id=str(hold.pk))
    return {"legal_hold_id": str(hold.pk), "status": "RELEASED", "version": int(hold.version)}
