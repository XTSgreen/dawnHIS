"""会诊主管发起、受邀独立应答、最小授权与即时回收测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.emr import facade
from apps.emr.models import (
    ConsultGrant, ConsultInvite, ConsultationRecord,
)
from apps.patient_resource import facade as pr
from .helpers import (
    make_department, make_user, setup_clinical, sign_sample_note, uid,
)


def _invitee(ctx, name="iv_doc", dept_code="CARDIO"):
    dept = make_department(dept_code, "心血管内科")
    return make_user(name, "outpatient_doc", dept)


@pytest.mark.django_db(transaction=True)
def test_only_attending_can_initiate_and_no_pending_consult_exists():
    ctx = setup_clinical("cs")
    invitee = _invitee(ctx, "cs_invitee")
    for actor in (ctx["other_doc"], ctx["admin"], ctx["nurse"]):
        with pytest.raises(facade.DomainError) as exc:
            facade.request_consult(
                ctx["encounter_id"], consult_type="GENERAL", reason="越权尝试",
                invitee_ids=[str(invitee.pk)], actor=actor,
                idempotency_key=f"cs-unauth-{actor.username}",
            )
        assert exc.value.code == "CONSULT_INITIATOR_NOT_ATTENDING_403"
    assert ConsultationRecord.objects.count() == 0
    assert ConsultInvite.objects.count() == 0
    with pytest.raises(facade.DomainError) as exc:
        facade.request_consult(
            ctx["encounter_id"], consult_type="GENERAL", reason="自邀",
            invitee_ids=[str(ctx["doc"].pk)], actor=ctx["doc"],
            idempotency_key="cs-self",
        )
    assert exc.value.code == "CONSULT_INVITEE_SELF_422"
    with pytest.raises(facade.DomainError) as exc:
        facade.request_consult(
            ctx["encounter_id"], consult_type="GENERAL", reason="护士非医师",
            invitee_ids=[str(ctx["nurse"].pk)], actor=ctx["doc"],
            idempotency_key="cs-nurse",
        )
    assert exc.value.code == "CONSULT_INVITEE_INVALID_422"
    created = facade.request_consult(
        ctx["encounter_id"], consult_type="GENERAL", reason="胸痛会诊",
        invitee_ids=[str(invitee.pk)], actor=ctx["doc"], idempotency_key="cs-req",
    )
    assert created["status"] == "INVITED" and created["request_no"].startswith("CONS-")
    assert ConsultationRecord.objects.filter(status="PENDING").count() == 0
    replay = facade.request_consult(
        ctx["encounter_id"], consult_type="GENERAL", reason="胸痛会诊",
        invitee_ids=[str(invitee.pk)], actor=ctx["doc"], idempotency_key="cs-req",
    )
    assert replay["consult_id"] == created["consult_id"]
    with pytest.raises(facade.DomainError) as exc:
        facade.request_consult(
            ctx["encounter_id"], consult_type="GENERAL", reason="重复发起",
            invitee_ids=[str(invitee.pk)], actor=ctx["doc"],
            idempotency_key="cs-dup",
        )
    assert exc.value.code == "CONSULT_DUPLICATE_ACTIVE_409"


@pytest.mark.django_db(transaction=True)
def test_accept_creates_minimal_grant_and_complete_revokes_immediately():
    ctx = setup_clinical("ca")
    invitee = _invitee(ctx, "ca_invitee")
    unrelated = _invitee(ctx, "ca_unrelated", "NEURO")
    created = facade.request_consult(
        ctx["encounter_id"], consult_type="GENERAL", reason="会诊原因敏感文本",
        invitee_ids=[str(invitee.pk)], actor=ctx["doc"], idempotency_key="ca-req",
    )
    consult_id = created["consult_id"]
    with pytest.raises(facade.DomainError) as exc:
        facade.respond_consult(
            consult_id, decision="ACCEPT", expected_version=created["version"],
            actor=unrelated, idempotency_key="ca-not-invited",
        )
    assert exc.value.code == "CONSULT_NOT_INVITED_403"
    with pytest.raises(facade.DomainError) as exc:
        facade.respond_consult(
            consult_id, decision="ACCEPT", expected_version=99,
            actor=invitee, idempotency_key="ca-stale",
        )
    assert exc.value.code == "CONSULT_ALREADY_RESPONDED_409"
    accepted = facade.respond_consult(
        consult_id, decision="ACCEPT", comment="同意", expected_version=created["version"],
        actor=invitee, idempotency_key="ca-accept",
    )
    assert accepted["status"] == "ACCEPTED" and accepted["grant_id"]
    grant = ConsultGrant.objects.get(pk=uid(accepted["grant_id"]))
    assert grant.status == "ACTIVE" and "CONSULT_NOTE" in grant.scope
    assert "READ_NOTE" in grant.scope and "SIGN" not in grant.scope
    assert grant.encounter_id == uid(ctx["encounter_id"])
    replay = facade.respond_consult(
        consult_id, decision="ACCEPT", comment="同意", expected_version=created["version"],
        actor=invitee, idempotency_key="ca-accept",
    )
    assert replay["grant_id"] == accepted["grant_id"]
    with pytest.raises(facade.DomainError) as exc:
        facade.respond_consult(
            consult_id, decision="REJECT", expected_version=accepted["version"],
            actor=invitee, idempotency_key="ca-respond-again",
        )
    assert exc.value.code == "CONSULT_ALREADY_RESPONDED_409"
    revised = facade.revise_consult_note(
        consult_id, content_json={"opinion": "心内科会诊意见"},
        actor=invitee, idempotency_key="ca-write",
    )
    assert revised["note_id"] and revised["consult_id"] == consult_id
    with pytest.raises(facade.DomainError) as exc:
        facade.revise_consult_note(
            consult_id, content_json={"opinion": "越权"},
            actor=unrelated, idempotency_key="ca-write-unrelated",
        )
    assert exc.value.code == "CONSULT_GRANT_REQUIRED_403"
    # 修订已存在会诊文书产生新版本
    second = facade.revise_consult_note(
        consult_id, note_id=revised["note_id"], content_json={"opinion": "补充意见"},
        actor=invitee, idempotency_key="ca-write-2",
    )
    assert second["note_id"] == revised["note_id"]
    assert second["version"] == 2
    completed = facade.complete_consult(
        consult_id, conclusion="会诊完成", expected_version=accepted["version"],
        actor=ctx["doc"], idempotency_key="ca-complete",
    )
    assert completed["status"] == "COMPLETED" and completed["revoked_grants"] == 1
    grant.refresh_from_db()
    assert grant.status == "REVOKED" and grant.revoked_at is not None
    with pytest.raises(facade.DomainError) as exc:
        facade.revise_consult_note(
            consult_id, note_id=second["note_id"], content_json={"opinion": "完成后写入"},
            actor=invitee, idempotency_key="ca-write-after-complete",
        )
    assert exc.value.code == "CONSULT_GRANT_REVOKED_403"
    with pytest.raises(facade.DomainError) as exc:
        facade.complete_consult(
            consult_id, conclusion="再次完成", expected_version=completed["version"],
            actor=ctx["doc"], idempotency_key="ca-complete-again",
        )
    assert exc.value.code == "CONSULT_TERMINAL_409"


@pytest.mark.django_db(transaction=True)
def test_reject_cancel_expire_and_attending_change_recovery():
    ctx = setup_clinical("cx")
    invitee = _invitee(ctx, "cx_invitee")
    # 测试受邀医生被拒绝后无授权
    first = facade.request_consult(
        ctx["encounter_id"], consult_type="GENERAL", reason="第一轮",
        invitee_ids=[str(invitee.pk)], actor=ctx["doc"], idempotency_key="cx-req1",
    )
    rejected = facade.respond_consult(
        first["consult_id"], decision="REJECT", expected_version=first["version"],
        actor=invitee, idempotency_key="cx-reject",
    )
    assert rejected["status"] == "REJECTED" and rejected["grant_id"] is None
    with pytest.raises(facade.DomainError) as exc:
        facade.revise_consult_note(
            first["consult_id"], content_json={"x": 1}, actor=invitee,
            idempotency_key="cx-write-rejected",
        )
    assert exc.value.code == "CONSULT_GRANT_REQUIRED_403"
    # 取消同事务回收授权
    second = facade.request_consult(
        ctx["encounter_id"], consult_type="GENERAL", reason="第二轮",
        invitee_ids=[str(invitee.pk)], actor=ctx["doc"], idempotency_key="cx-req2",
    )
    accepted = facade.respond_consult(
        second["consult_id"], decision="ACCEPT", expected_version=second["version"],
        actor=invitee, idempotency_key="cx-accept2",
    )
    cancelled = facade.cancel_consult(
        second["consult_id"], reason="取消原因敏感文本", expected_version=accepted["version"],
        actor=ctx["doc"], idempotency_key="cx-cancel",
    )
    assert cancelled["status"] == "CANCELLED" and cancelled["revoked_grants"] == 1
    assert ConsultGrant.objects.get(pk=uid(accepted["grant_id"])).status == "REVOKED"
    # 到期应答与 worker 过期回收
    third = facade.request_consult(
        ctx["encounter_id"], consult_type="URGENT", reason="急诊会诊",
        invitee_ids=[str(invitee.pk)], actor=ctx["doc"], idempotency_key="cx-req3",
    )
    past = timezone.now() - timedelta(seconds=2)
    ConsultationRecord.objects.filter(pk=uid(third["consult_id"])).update(
        created_at=past - timedelta(seconds=2), due_at=past - timedelta(seconds=1),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.respond_consult(
            third["consult_id"], decision="ACCEPT", expected_version=third["version"],
            actor=invitee, idempotency_key="cx-expired-respond",
        )
    assert exc.value.code == "CONSULT_EXPIRED_409"
    expiry = facade.expire_consults()
    assert expiry["expired_count"] >= 1
    assert ConsultationRecord.objects.get(pk=uid(third["consult_id"])).status == "EXPIRED"
    assert facade.expire_consults()["expired_count"] == 0
    # 主治变更后旧发起人不可操作，新主治可取消
    fourth = facade.request_consult(
        ctx["encounter_id"], consult_type="MDT", reason="多学科",
        invitee_ids=[str(invitee.pk)], actor=ctx["doc"], idempotency_key="cx-req4",
    )
    new_doc = make_user("cx_new_doc", "inpatient_doc", ctx["ed"])
    enc = pr.get_encounter(ctx["encounter_id"])
    pr.bind_attending(
        ctx["encounter_id"], attending_id=new_doc.pk, expected_version=enc["version"],
        actor=ctx["admin"], idempotency_key="cx-bind-new",
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.cancel_consult(
            fourth["consult_id"], reason="旧主治", expected_version=fourth["version"],
            actor=ctx["doc"], idempotency_key="cx-cancel-old",
        )
    assert exc.value.code == "FORBIDDEN_403"
    new_cancel = facade.cancel_consult(
        fourth["consult_id"], reason="新主治取消", expected_version=fourth["version"],
        actor=new_doc, idempotency_key="cx-cancel-new",
    )
    assert new_cancel["status"] == "CANCELLED"
    with pytest.raises(facade.DomainError) as exc:
        facade.get_consult(consult_id=fourth["consult_id"], actor=ctx["other_doc"])
    assert exc.value.code == "FORBIDDEN_403"


@pytest.mark.django_db(transaction=True)
def test_consult_trigger_guards_for_self_invite_and_grant_gating():
    ctx = setup_clinical("ct")
    invitee = _invitee(ctx, "ct_invitee")
    created = facade.request_consult(
        ctx["encounter_id"], consult_type="GENERAL", reason="触发测试",
        invitee_ids=[str(invitee.pk)], actor=ctx["doc"], idempotency_key="ct-req",
    )
    consult = ConsultationRecord.objects.get(pk=uid(created["consult_id"]))
    from django.db import DatabaseError, connection, transaction

    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                f'INSERT INTO "{ConsultInvite._meta.db_table}" '
                "(id, created_at, updated_at, version, consult_id, invitee_id, status, "
                "responded_at, response_comment) VALUES (%s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, "
                "0, %s, %s, 'PENDING', NULL, '')",
                [uid("00000000-0000-0000-0000-000000000001").hex, consult.pk.hex,
                 ctx["doc"].pk.hex],
            )
    assert "self" in str(exc.value).lower()
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                f'INSERT INTO "{ConsultGrant._meta.db_table}" '
                "(id, created_at, updated_at, version, consult_id, invitee_id, encounter_id, "
                "scope, status, granted_at, expires_at, revoked_at) VALUES "
                "(%s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0, %s, %s, %s, '[\"CONSULT_NOTE\"]', "
                "'ACTIVE', CURRENT_TIMESTAMP, %s, NULL)",
                [uid("00000000-0000-0000-0000-000000000002").hex, consult.pk.hex,
                 invitee.pk.hex, uid(ctx["encounter_id"]).hex,
                 (timezone.now() + timedelta(hours=1)).isoformat()],
            )
    assert "accepted" in str(exc.value).lower()
