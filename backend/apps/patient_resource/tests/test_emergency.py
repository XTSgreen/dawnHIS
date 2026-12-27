"""急诊分诊分级、危急升级与受控绿通授权测试。"""

from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.kernel import facade as kernel
from apps.patient_resource import facade
from apps.patient_resource.models import (
    GreenChannelApproval, GreenChannelGrant, GreenChannelUsage, TriageRecord,
)
from .helpers import STRONG, make_department, make_encounter, make_user, register_patient


RED_VITALS = {"gcs": 7, "spo2": 88, "sbp": 60, "hr": 140, "rr": 30, "temp": 36.5}
NORMAL_VITALS = {"gcs": 15, "spo2": 98, "sbp": 120, "hr": 80, "rr": 16, "temp": 36.8}


@pytest.mark.django_db(transaction=True)
def test_triage_levels_vitals_rule_escalation_and_downgrade_guard():
    ed = make_department("ED")
    opd = make_department("OPD", "门诊")
    admin = make_user("tri_admin", "sys_admin", ed)
    nurse = make_user("tri_nurse", "nurse", ed)
    doc = make_user("tri_doc", "outpatient_doc", ed)
    front = make_user("tri_front", "front_desk", ed)
    other_doc = make_user("tri_other", "outpatient_doc", opd)
    patient = register_patient(admin, "TRI000001")
    enc = make_encounter(admin, patient["patient_id"], "ED", mode="EMERGENCY", key="tri-enc")
    enc_id = enc["encounter_id"]

    for bad in (0, 6, True, "3"):
        with pytest.raises(kernel.DomainError) as exc:
            facade.triage_patient(enc_id, bad, RED_VITALS, actor=nurse, idempotency_key=f"tri-bad-{bad}")
        assert exc.value.code == "TRIAGE_LEVEL_INVALID_422"
    with pytest.raises(kernel.DomainError) as exc:
        facade.triage_patient(enc_id, 2, {}, actor=nurse, idempotency_key="tri-empty")
    assert exc.value.code == "TRIAGE_FIELDS_INCOMPLETE_422"
    with pytest.raises(kernel.DomainError) as exc:
        facade.triage_patient(enc_id, 4, {"gcs": 15}, actor=nurse, idempotency_key="tri-incomplete")
    assert exc.value.code == "TRIAGE_FIELDS_INCOMPLETE_422"
    with pytest.raises(kernel.DomainError) as exc:
        facade.triage_patient(enc_id, 2, {"spo2": 101}, actor=nurse, idempotency_key="tri-range")
    assert exc.value.code == "TRIAGE_FIELDS_INCOMPLETE_422"
    for actor, key in ((front, "tri-front"), (other_doc, "tri-other")):
        with pytest.raises(kernel.DomainError) as exc:
            facade.triage_patient(enc_id, 2, NORMAL_VITALS, actor=actor, idempotency_key=key)
        assert exc.value.code == "FORBIDDEN_403"

    # RULE_ONLY：请求 5 级但红色危急规则强制升级为 1 级并提升队列优先级
    tri = facade.triage_patient(
        enc_id, 5, RED_VITALS, "胸痛", actor=nurse, idempotency_key="tri-red",
    )
    assert tri["requested_level"] == 5 and tri["level"] == 1 and tri["escalated"] is True
    assert tri["rule_version"] == "RULE_ONLY:v1" and tri["priority"] == 9
    with pytest.raises(kernel.DomainError) as exc:
        facade.triage_patient(enc_id, 3, NORMAL_VITALS, actor=nurse, idempotency_key="tri-dup")
    assert exc.value.code == "TRIAGE_ACTIVE_EXISTS_409"

    # 降级必须高资质复核：护士自降、无资质复核人、错误密码均被拦截
    with pytest.raises(kernel.DomainError) as exc:
        facade.re_triage(
            tri["triage_id"], 5, NORMAL_VITALS, "", "要求降级", tri["version"],
            actor=nurse, idempotency_key="rt-self",
        )
    assert exc.value.code == "TRIAGE_DOWNGRADE_FORBIDDEN_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.re_triage(
            tri["triage_id"], 5, NORMAL_VITALS, "", "要求降级", tri["version"],
            reviewer_id=admin.pk, reviewer_password=STRONG, actor=nurse, idempotency_key="rt-unqualified",
        )
    assert exc.value.code == "TRIAGE_DOWNGRADE_FORBIDDEN_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.re_triage(
            tri["triage_id"], 5, NORMAL_VITALS, "", "要求降级", tri["version"],
            reviewer_id=doc.pk, reviewer_password="wrong-pass", actor=nurse, idempotency_key="rt-pwd",
        )
    assert exc.value.code == "TRIAGE_DOWNGRADE_FORBIDDEN_409"
    redo = facade.re_triage(
        tri["triage_id"], 5, NORMAL_VITALS, "", "医师复核后降级", tri["version"],
        reviewer_id=doc.pk, reviewer_password=STRONG, actor=nurse, idempotency_key="rt-ok",
    )
    assert redo["level"] == 5 and redo["old_level"] == 1 and redo["downgraded"] is True
    assert str(redo["reviewed_by"]) == str(doc.pk)
    assert str(redo["previous_triage_id"]) == tri["triage_id"]
    assert TriageRecord.objects.get(pk=tri["triage_id"]).status == "RE_TRIAGED"
    assert TriageRecord.objects.filter(encounter_id=enc_id, status="TRIAGED").count() == 1


@pytest.mark.django_db(transaction=True)
def test_green_channel_lifecycle_consume_replay_and_scope():
    ed = make_department("ED")
    admin = make_user("gc_admin", "sys_admin", ed)
    nurse = make_user("gc_nurse", "nurse", ed)
    doc = make_user("gc_doc", "outpatient_doc", ed)
    approver = make_user("gc_approver", "ops_director", ed)
    patient = register_patient(admin, "GRE000001")
    pid = patient["patient_id"]
    enc = make_encounter(admin, pid, "ED", mode="EMERGENCY", key="gc-enc")
    enc_id = enc["encounter_id"]

    req = facade.request_green_channel(
        enc_id, "急性胸痛", ["lab", "pharmacy"], expected_duration_seconds=900,
        actor=nurse, idempotency_key="gc-req",
    )
    assert req["status"] == "REQUESTED" and set(req["scope"]) == {"lab", "pharmacy"}
    with pytest.raises(kernel.DomainError) as exc:
        facade.request_green_channel(enc_id, "重复", ["lab"], actor=nurse, idempotency_key="gc-req-dup")
    assert exc.value.code == "GREEN_DUPLICATE_ACTIVE_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.request_green_channel(enc_id, "越权", ["unknown"], actor=nurse, idempotency_key="gc-req-bad")
    assert exc.value.code in {"GREEN_DUPLICATE_ACTIVE_409", "GREEN_SCOPE_INVALID_422"}

    # 申请人自批、非白名单审批人、密码错误均拒绝
    with pytest.raises(kernel.DomainError) as exc:
        facade.approve_green_channel(
            req["approval_id"], "APPROVED", password=STRONG, expected_version=req["version"],
            actor=nurse, idempotency_key="gc-self",
        )
    assert exc.value.code == "GREEN_SELF_APPROVAL_403"
    with pytest.raises(kernel.DomainError) as exc:
        facade.approve_green_channel(
            req["approval_id"], "APPROVED", password=STRONG, expected_version=req["version"],
            actor=doc, idempotency_key="gc-unqualified",
        )
    assert exc.value.code == "GREEN_APPROVER_NOT_QUALIFIED_403"
    with override_settings(PATIENT_ED_APPROVERS=[str(approver.pk)]):
        with pytest.raises(kernel.DomainError) as exc:
            facade.approve_green_channel(
                req["approval_id"], "APPROVED", password="bad-password", expected_version=req["version"],
                actor=approver, idempotency_key="gc-badpwd",
            )
        assert exc.value.code == "GREEN_APPROVER_NOT_QUALIFIED_403"
        approved = facade.approve_green_channel(
            req["approval_id"], "APPROVED", password=STRONG, expected_version=req["version"],
            actor=approver, idempotency_key="gc-approve",
        )
    assert approved["status"] == "APPROVED" and str(approved["approved_by"]) == str(approver.pk)
    with override_settings(PATIENT_ED_APPROVERS=[str(approver.pk)]):
        with pytest.raises(kernel.DomainError) as exc:
            facade.approve_green_channel(
                req["approval_id"], "APPROVED", password=STRONG, actor=approver, idempotency_key="gc-approve-2",
            )
    assert exc.value.code == "GREEN_APPROVAL_STATE_INVALID_409"

    grant = facade.activate_green_channel(
        req["approval_id"], enc_id, expected_version=approved["version"],
        actor=nurse, idempotency_key="gc-activate",
    )
    grant_id = grant["grant_id"]
    assert grant["status"] == "ACTIVE" and set(grant["scope"]) == {"lab", "pharmacy"}
    with pytest.raises(kernel.DomainError) as exc:
        facade.activate_green_channel(
            req["approval_id"], actor=nurse, idempotency_key="gc-activate-2",
        )
    assert exc.value.code == "GREEN_ALREADY_ACTIVATED_409"

    target_lab = "11111111-1111-1111-1111-111111111111"
    other_enc = make_encounter(admin, pid, "ED", mode="OUTPATIENT", key="gc-enc-other")["encounter_id"]
    with pytest.raises(kernel.DomainError) as exc:
        facade.consume_green_channel(
            grant_id, "lab", target_lab, encounter_id=other_enc, actor=nurse, idempotency_key="gc-cross",
        )
    assert exc.value.code == "GREEN_PATIENT_MISMATCH_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.consume_green_channel(
            grant_id, "imaging", target_lab, encounter_id=enc_id, actor=nurse,
            idempotency_key="gc-scope-out",
        )
    assert exc.value.code == "GREEN_SCOPE_INVALID_403"
    used = facade.consume_green_channel(
        grant_id, "lab", target_lab, encounter_id=enc_id, actor=nurse, idempotency_key="gc-consume-1",
    )
    assert used["replayed"] is False and used["grant_status"] == "ACTIVE"
    replay = facade.consume_green_channel(
        grant_id, "lab", target_lab, encounter_id=enc_id, actor=nurse, idempotency_key="gc-consume-replay",
    )
    assert replay["replayed"] is True and replay["usage_id"] == used["usage_id"]
    assert GreenChannelUsage.objects.filter(grant_id=grant_id).count() == 1

    target_pharm = "22222222-2222-2222-2222-222222222222"
    done = facade.consume_green_channel(
        grant_id, "pharmacy", target_pharm, encounter_id=enc_id, actor=nurse, idempotency_key="gc-consume-2",
    )
    assert done["grant_status"] == "CONSUMED"
    assert GreenChannelGrant.objects.get(pk=grant_id).status == "CONSUMED"
    assert GreenChannelApproval.objects.get(pk=req["approval_id"]).status == "CONSUMED"
    with pytest.raises(kernel.DomainError) as exc:
        facade.consume_green_channel(
            grant_id, "pharmacy", "33333333-3333-3333-3333-333333333333",
            encounter_id=enc_id, actor=nurse, idempotency_key="gc-consume-terminal",
        )
    assert exc.value.code == "GREEN_ALREADY_TERMINAL_409"


@pytest.mark.django_db(transaction=True)
def test_green_channel_revoke_and_expiry_reclaim():
    ed = make_department("ED")
    admin = make_user("gce_admin", "sys_admin", ed)
    nurse = make_user("gce_nurse", "nurse", ed)
    approver = make_user("gce_approver", "ops_director", ed)
    patient = register_patient(admin, "GRX000001")
    pid = patient["patient_id"]

    def issue(tag, scope=("lab",)):
        enc = make_encounter(admin, pid, "ED", mode="EMERGENCY", key=f"gce-enc-{tag}")
        req = facade.request_green_channel(
            enc["encounter_id"], f"原因{tag}", list(scope), expected_duration_seconds=900,
            actor=nurse, idempotency_key=f"gce-req-{tag}",
        )
        with override_settings(PATIENT_ED_APPROVERS=[str(approver.pk)]):
            app = facade.approve_green_channel(
                req["approval_id"], "APPROVED", password=STRONG, expected_version=req["version"],
                actor=approver, idempotency_key=f"gce-app-{tag}",
            )
        grant = facade.activate_green_channel(
            req["approval_id"], expected_version=app["version"], actor=nurse,
            idempotency_key=f"gce-act-{tag}",
        )
        return enc, req, grant

    # 撤销回收
    enc_a, req_a, grant_a = issue("a")
    revoked = facade.revoke_green_channel(
        grant_a["grant_id"], "医嘱取消", expected_version=grant_a["version"], actor=nurse,
        idempotency_key="gce-revoke",
    )
    assert revoked["status"] == "REVOKED"
    assert GreenChannelApproval.objects.get(pk=req_a["approval_id"]).status == "REVOKED"
    with pytest.raises(kernel.DomainError) as exc:
        facade.revoke_green_channel(grant_a["grant_id"], actor=nurse, idempotency_key="gce-revoke-2")
    assert exc.value.code == "GREEN_ALREADY_TERMINAL_409"

    # 授权到期回收
    enc_b, req_b, grant_b = issue("b")
    past = timezone.now() - timedelta(seconds=10)
    GreenChannelGrant.objects.filter(pk=grant_b["grant_id"]).update(
        granted_at=past - timedelta(minutes=5), expires_at=past,
    )
    with pytest.raises(kernel.DomainError) as exc:
        facade.consume_green_channel(
            grant_b["grant_id"], "lab", "44444444-4444-4444-4444-444444444444",
            encounter_id=enc_b["encounter_id"], actor=nurse, idempotency_key="gce-consume-expired",
        )
    assert exc.value.code == "GREEN_GRANT_EXPIRED_409"
    result = facade.expire_green_channels(limit=100, actor=facade.SYSTEM, idempotency_key="gce-expire-1")
    assert grant_b["grant_id"] in result["grant_ids"] and result["expired_grants"] >= 1
    assert GreenChannelGrant.objects.get(pk=grant_b["grant_id"]).status == "EXPIRED"
    assert GreenChannelApproval.objects.get(pk=req_b["approval_id"]).status == "EXPIRED"
    with pytest.raises(kernel.DomainError) as exc:
        facade.consume_green_channel(
            grant_b["grant_id"], "lab", "44444444-4444-4444-4444-444444444444",
            encounter_id=enc_b["encounter_id"], actor=nurse, idempotency_key="gce-consume-after-expire",
        )
    assert exc.value.code == "GREEN_ALREADY_TERMINAL_409"
    again = facade.expire_green_channels(limit=100, actor=facade.SYSTEM, idempotency_key="gce-expire-2")
    assert grant_b["grant_id"] not in again["grant_ids"]

    # 审批单到期回收（未激活）
    enc_c = make_encounter(admin, pid, "ED", mode="EMERGENCY", key="gce-enc-c")["encounter_id"]
    req_c = facade.request_green_channel(
        enc_c, "待审批", ["lab"], expected_duration_seconds=600, actor=nurse,
        idempotency_key="gce-req-c",
    )
    old = timezone.now() - timedelta(hours=1)
    GreenChannelApproval.objects.filter(pk=req_c["approval_id"]).update(
        created_at=old - timedelta(minutes=10), valid_until=old,
    )
    expired = facade.expire_green_channels(limit=100, actor=facade.SYSTEM, idempotency_key="gce-expire-3")
    assert req_c["approval_id"] in expired["approval_ids"]
    assert GreenChannelApproval.objects.get(pk=req_c["approval_id"]).status == "EXPIRED"
