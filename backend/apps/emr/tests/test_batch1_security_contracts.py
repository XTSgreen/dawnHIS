"""病历正文破窗边界、会诊应答词表与按就诊列表过滤回归测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.emr import facade
from apps.kernel.models import BreakGlassGrant
from .helpers import make_department, make_user, setup_clinical, sign_sample_note


@pytest.mark.django_db(transaction=True)
def test_admin_note_read_metadata_only_until_break_glass_grant():
    ctx = setup_clinical("b1n")
    draft, signed = sign_sample_note(ctx, key="b1n-note")
    admin_view = facade.get_note_version(
        version_id=signed["version_id"], actor=ctx["admin"],
    )
    assert "content_json" not in admin_view
    assert admin_view["content_redacted"] is True
    assert admin_view["snapshot_hash"]
    doctor_view = facade.get_note_version(
        version_id=signed["version_id"], actor=ctx["doc"],
    )
    assert doctor_view["content_json"]["chief_complaint"] == "胸痛"

    BreakGlassGrant.objects.create(
        grant_no="BG-REG-001", actor=ctx["admin"], patient_ref=str(ctx["patient_id"]),
        reason="合规复查患者病历正文", scope="READ_ONLY", status="ACTIVE",
        expires_at=timezone.now() + timedelta(minutes=30),
        idempotency_key="b1n-bg", version=1,
    )
    with_grant = facade.get_note_version(
        version_id=signed["version_id"], actor=ctx["admin"],
    )
    assert with_grant["content_json"]["chief_complaint"] == "胸痛"


@pytest.mark.django_db(transaction=True)
def test_consult_accepts_decline_alias_and_filters_encounter_list():
    ctx = setup_clinical("b1c")
    cardio = make_department("CARDIO", "心血管内科")
    neuro = make_department("NEURO", "神经内科")
    invitee = make_user("b1c_invitee", "outpatient_doc", cardio)
    other = make_user("b1c_neuro", "outpatient_doc", neuro)
    created = facade.request_consult(
        ctx["encounter_id"], consult_type="GENERAL", reason="词表测试",
        invitee_ids=[str(invitee.pk)], actor=ctx["doc"], idempotency_key="b1c-req",
    )
    rejected = facade.respond_consult(
        created["consult_id"], decision="DECLINE",
        expected_version=created["version"], actor=invitee,
        idempotency_key="b1c-decline",
    )
    assert rejected["status"] == "REJECTED" and rejected["invite_status"] == "REJECTED"

    second = facade.request_consult(
        ctx["encounter_id"], consult_type="MDT", reason="列表过滤",
        invitee_ids=[str(invitee.pk)], actor=ctx["doc"], idempotency_key="b1c-req2",
    )
    listed = facade.get_consult(encounter_id=ctx["encounter_id"], actor=invitee)
    assert {item["consult_id"] for item in listed["consults"]} == {
        created["consult_id"], second["consult_id"]
    }
    with pytest.raises(facade.DomainError) as exc:
        facade.get_consult(encounter_id=ctx["encounter_id"], actor=other)
    assert exc.value.code == "FORBIDDEN_403"


@pytest.mark.django_db(transaction=True)
def test_note_admin_break_glass_grant_revocation_restores_redaction():
    ctx = setup_clinical("b1r")
    draft, signed = sign_sample_note(ctx, key="b1r-note")
    grant = BreakGlassGrant.objects.create(
        grant_no="BG-REG-002", actor=ctx["director"], patient_ref=str(ctx["patient_id"]),
        reason="运营合规抽查正文", scope="READ_ONLY", status="ACTIVE",
        expires_at=timezone.now() + timedelta(minutes=30),
        idempotency_key="b1r-bg", version=1,
    )
    assert facade.get_note_version(
        version_id=signed["version_id"], actor=ctx["director"],
    )["content_json"]["chief_complaint"] == "胸痛"
    grant.status = BreakGlassGrant.STATUS_REVOKED
    grant.revoked_at = timezone.now()
    grant.save(update_fields=["status", "revoked_at"])
    redacted = facade.get_note_version(
        version_id=signed["version_id"], actor=ctx["director"],
    )
    assert "content_json" not in redacted and redacted["content_redacted"] is True
    assert draft["note_id"]
