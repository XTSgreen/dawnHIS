"""受控修订、归档冻结、双审限时解冻与法律留置测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.emr import facade
from apps.emr.models import (
    ArchiveUnfreezeRequest, ClinicalNoteVersion, LegalHold, MedicalRecordArchive,
)
from .helpers import STRONG, make_user, setup_clinical, sign_sample_note, uid


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_amend_authority_reason_and_version_chain():
    ctx = setup_clinical("am")
    draft, signed = sign_sample_note(ctx, key="am-note")
    # 无授权医生（非作者/非主治）修订拒绝
    with pytest.raises(facade.DomainError) as exc:
        facade.amend_note(
            draft["note_id"], content_json={"chief_complaint": "修改"},
            reason_code="CORRECTION", reason_text="补充", expected_version=signed["version"],
            actor=ctx["other_doc"], idempotency_key="am-other",
        )
    assert exc.value.code == "NOTE_AMEND_FORBIDDEN_403"
    # 空原因拒绝
    with pytest.raises(facade.DomainError) as exc:
        facade.amend_note(
            draft["note_id"], content_json={"chief_complaint": "修改"},
            reason_code="", reason_text="", expected_version=signed["version"],
            actor=ctx["doc"], idempotency_key="am-empty-reason",
        )
    assert exc.value.code == "NOTE_AMEND_REASON_REQUIRED_422"
    amended = facade.amend_note(
        draft["note_id"], content_json={"chief_complaint": "修改后", "assessment": "复核"},
        reason_code="CORRECTION", reason_text="上级医师复核", expected_version=signed["version"],
        actor=ctx["doc"], idempotency_key="am-ok",
    )
    assert amended["version"] == 2 and amended["old_version_id"] == signed["version_id"]
    assert amended["note_status"] == "AMENDED"
    old = ClinicalNoteVersion.objects.get(pk=uid(signed["version_id"]))
    new = ClinicalNoteVersion.objects.get(pk=uid(amended["version_id"]))
    assert old.status == "AMENDED" and old.is_current is False
    assert old.content_json["chief_complaint"] == "胸痛"
    assert new.is_current is True and new.amends_version_id == old.pk
    assert new.reason_code == "CORRECTION" and new.reason_text == "上级医师复核"
    assert facade.verify_note_snapshot(version_id=amended["version_id"])["valid"] is True
    assert facade.verify_note_snapshot(version_id=signed["version_id"])["valid"] is True
    replay = facade.amend_note(
        draft["note_id"], content_json={"chief_complaint": "修改后", "assessment": "复核"},
        reason_code="CORRECTION", reason_text="上级医师复核", expected_version=signed["version"],
        actor=ctx["doc"], idempotency_key="am-ok",
    )
    assert replay["version_id"] == amended["version_id"]
    diff = facade.diff_note_versions(
        draft["note_id"], from_version_id=signed["version_id"],
        to_version_id=amended["version_id"], actor=ctx["doc"],
    )
    assert diff["change_count"] >= 1
    with pytest.raises(facade.DomainError) as exc:
        facade.amend_note(
            draft["note_id"], content_json={"chief_complaint": "过期版本"},
            reason_code="CORRECTION", reason_text="过期", expected_version=signed["version"],
            actor=ctx["doc"], idempotency_key="am-stale",
        )
    assert exc.value.code == "NOTE_VERSION_CONFLICT_409"


@pytest.mark.django_db(transaction=True)
def test_freeze_blocks_writes_dual_unfreeze_window_and_refreeze():
    ctx = setup_clinical("ar")
    draft, signed = sign_sample_note(ctx, key="ar-note")
    frozen = facade.freeze_archive(
        ctx["encounter_id"], batch="B1", reason="归档封存", actor=ctx["admin"],
        idempotency_key="ar-freeze",
    )
    assert frozen["status"] == "FROZEN" and frozen["affected_notes"] == 1
    with pytest.raises(facade.DomainError) as exc:
        facade.freeze_archive(
            ctx["encounter_id"], reason="再度冻结", actor=ctx["admin"],
            idempotency_key="ar-freeze-2",
        )
    assert exc.value.code == "ARCHIVE_ALREADY_FROZEN_409"
    for code, fn in (
        ("draft", lambda: facade.save_note_draft(
            ctx["encounter_id"], "PROGRESS", content_json={"x": 1},
            actor=ctx["doc"], idempotency_key="ar-draft-blocked")),
        ("amend", lambda: facade.amend_note(
            draft["note_id"], content_json={"chief_complaint": "冻结修改"},
            reason_code="CORRECTION", reason_text="试图修改", expected_version=signed["version"],
            actor=ctx["doc"], idempotency_key="ar-amend-blocked")),
    ):
        with pytest.raises(facade.DomainError) as exc:
            fn()
        assert exc.value.code == "NOTE_ARCHIVED_423", code
    req = facade.request_unfreeze(
        ctx["encounter_id"], scope={"note_id": draft["note_id"]}, reason="合规复查",
        ttl_hours=2, actor=ctx["admin"], idempotency_key="ar-unfreeze-req",
    )
    assert req["status"] == "REQUESTED"
    with pytest.raises(facade.DomainError) as exc:
        facade.request_unfreeze(
            ctx["encounter_id"], reason="重复", actor=ctx["admin"],
            idempotency_key="ar-unfreeze-dup",
        )
    assert exc.value.code == "UNFREEZE_DUPLICATE_OPEN_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.approve_unfreeze(
            req["unfreeze_request_id"], password=STRONG, actor=ctx["admin"],
            idempotency_key="ar-self-approve",
        )
    assert exc.value.code == "UNFREEZE_SELF_APPROVAL_403"
    with pytest.raises(facade.DomainError) as exc:
        facade.approve_unfreeze(
            req["unfreeze_request_id"], password="wrong", actor=ctx["director"],
            idempotency_key="ar-bad-reauth",
        )
    assert exc.value.code == "UNFREEZE_REAUTH_FAILED_403"
    approved = facade.approve_unfreeze(
        req["unfreeze_request_id"], password=STRONG, expected_version=req["version"],
        actor=ctx["director"], idempotency_key="ar-approve",
    )
    assert approved["status"] == "APPROVED" and approved["window_status"] == "ACTIVE"
    archive = MedicalRecordArchive.objects.get(pk=uid(frozen["archive_id"]))
    assert archive.status == "UNFROZEN_TEMP"
    amended = facade.amend_note(
        draft["note_id"], content_json={"chief_complaint": "窗口内修订"},
        reason_code="LEGAL", reason_text="合规窗口修订", expected_version=signed["version"],
        actor=ctx["doc"], idempotency_key="ar-amend-window",
    )
    assert amended["unfreeze_request_id"] == req["unfreeze_request_id"]
    # 到期自动重冻，重跑幂等（不破坏 expires_at > created_at 约束）
    result = facade.freeze_after_window(now=timezone.now() + timedelta(hours=3))
    assert result["refrozen_count"] >= 1 and result["expired_count"] >= 1
    archive.refresh_from_db()
    assert archive.status == "FROZEN"
    again = facade.freeze_after_window()
    assert again["refrozen_count"] == 0
    with pytest.raises(facade.DomainError) as exc:
        facade.amend_note(
            draft["note_id"], content_json={"chief_complaint": "到期后修改"},
            reason_code="CORRECTION", reason_text="到期", expected_version=amended["version"],
            actor=ctx["doc"], idempotency_key="ar-amend-expired",
        )
    assert exc.value.code == "NOTE_ARCHIVED_423"


@pytest.mark.django_db(transaction=True)
def test_legal_hold_blocks_release_and_trigger_guards():
    ctx = setup_clinical("lh")
    draft, _signed = sign_sample_note(ctx, key="lh-note")
    frozen = facade.freeze_archive(
        ctx["encounter_id"], reason="封存", actor=ctx["admin"], idempotency_key="lh-freeze",
    )
    hold = facade.register_legal_hold(
        encounter_id=ctx["encounter_id"], authority="人民法院", reference_no="LH-2026-001",
        actor=ctx["director"], idempotency_key="lh-hold",
    )
    assert hold["status"] == "ACTIVE"
    with pytest.raises(facade.DomainError) as exc:
        facade.release_archive(
            archive_id=frozen["archive_id"], reason="释放", actor=ctx["admin"],
            idempotency_key="lh-release-blocked",
        )
    assert exc.value.code == "ARCHIVE_BLOCKED_LEGAL_409"
    archive = MedicalRecordArchive.objects.get(pk=uid(frozen["archive_id"]))
    archive_table = MedicalRecordArchive._meta.db_table
    msg = _raw_error(
        f'UPDATE "{archive_table}" SET status = %s WHERE id = %s',
        ["RELEASED", archive.pk.hex],
    )
    assert "legal_hold" in msg
    with pytest.raises(facade.DomainError) as exc:
        facade.release_legal_hold(
            hold["legal_hold_id"], reason="解除", actor=ctx["nurse"],
            idempotency_key="lh-release-hold-unauth",
        )
    assert exc.value.code == "FORBIDDEN_403"
    released_hold = facade.release_legal_hold(
        hold["legal_hold_id"], reason="文书撤回", actor=ctx["director"],
        idempotency_key="lh-release-hold",
    )
    assert released_hold["status"] == "RELEASED"
    assert LegalHold.objects.get(pk=uid(hold["legal_hold_id"])).status == "RELEASED"
    released = facade.release_archive(
        archive_id=frozen["archive_id"], reason="合规释放", actor=ctx["admin"],
        idempotency_key="lh-release",
    )
    assert released["status"] == "RELEASED"
    # 法律留置引文号唯一
    facade.register_legal_hold(
        encounter_id=ctx["encounter_id"], authority="法院", reference_no="LH-2026-002",
        actor=ctx["admin"], idempotency_key="lh-hold-2",
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.register_legal_hold(
            encounter_id=ctx["encounter_id"], authority="法院", reference_no="LH-2026-002",
            actor=ctx["admin"], idempotency_key="lh-hold-dup",
        )
    assert exc.value.code == "LEGAL_HOLD_DUPLICATE_409"
