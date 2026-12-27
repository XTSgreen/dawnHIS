"""病历草稿签署、快照哈希、验签与数据库不可变触发器测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.emr import facade
from apps.emr.models import (
    ClinicalNote, ClinicalNoteVersion, NoteSignature, NoteTemplate,
)
from .helpers import STRONG, setup_clinical, sign_sample_note, uid


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_draft_sign_snapshot_verify_and_audit_chain():
    ctx = setup_clinical("ns")
    draft = facade.save_note_draft(
        ctx["encounter_id"], "PROGRESS",
        content_json={"chief_complaint": "胸痛", "assessment": "心绞痛", "plan": "心电图"},
        actor=ctx["doc"], idempotency_key="ns-draft",
    )
    assert draft["draft_version"] == 1 and draft["status"] == "DRAFT"
    replay = facade.save_note_draft(
        ctx["encounter_id"], "PROGRESS",
        content_json={"chief_complaint": "胸痛", "assessment": "心绞痛", "plan": "心电图"},
        actor=ctx["doc"], idempotency_key="ns-draft",
    )
    assert replay["note_id"] == draft["note_id"] and replay["version_id"] == draft["version_id"]
    with pytest.raises(facade.DomainError) as exc:
        facade.save_note_draft(
            ctx["encounter_id"], "PROGRESS", content_json={"chief_complaint": "不同"},
            actor=ctx["doc"], idempotency_key="ns-draft",
        )
    assert exc.value.code == "IDEMPOTENCY_MISMATCH_409"
    # 非诊疗关系医生不可写草稿
    with pytest.raises(facade.DomainError) as exc:
        facade.save_note_draft(
            ctx["encounter_id"], "PROGRESS", content_json={"chief_complaint": "x"},
            actor=ctx["other_doc"], idempotency_key="ns-other-draft",
        )
    assert exc.value.code == "FORBIDDEN_403"
    # 错误密码、管理员代签、护士代签、未来时间均拒绝
    for actor, password in ((ctx["doc"], "wrong-pass"), (ctx["admin"], STRONG),
                            (ctx["nurse"], STRONG)):
        with pytest.raises(facade.DomainError) as exc:
            facade.sign_note(
                draft["note_id"], expected_version=draft["version"], password=password,
                actor=actor, idempotency_key=f"ns-sign-bad-{actor.username}",
            )
        assert exc.value.code == "NOTE_SIGN_AUTH_FAILED_403"
    with pytest.raises(facade.DomainError) as exc:
        facade.sign_note(
            draft["note_id"], expected_version=draft["version"], password=STRONG,
            signed_at=timezone.now() + timedelta(hours=1),
            actor=ctx["doc"], idempotency_key="ns-sign-future",
        )
    assert exc.value.code == "NOTE_SIGN_TIME_INVALID_422"
    signed = facade.sign_note(
        draft["note_id"], expected_version=draft["version"], password=STRONG,
        actor=ctx["doc"], idempotency_key="ns-sign",
    )
    assert signed["status"] == "SIGNED" and signed["signed_version"] == 1
    assert len(signed["snapshot_hash"]) == 64
    signed_replay = facade.sign_note(
        draft["note_id"], expected_version=draft["version"], password=STRONG,
        actor=ctx["doc"], idempotency_key="ns-sign",
    )
    assert signed_replay["snapshot_hash"] == signed["snapshot_hash"]
    with pytest.raises(facade.DomainError) as exc:
        facade.sign_note(
            draft["note_id"], expected_version=signed["version"], password=STRONG,
            actor=ctx["doc"], idempotency_key="ns-sign-again",
        )
    assert exc.value.code == "NOTE_NOT_DRAFT_409"
    version = ClinicalNoteVersion.objects.get(pk=uid(signed["version_id"]))
    assert version.status == "SIGNED" and version.is_current is True
    assert NoteSignature.objects.filter(version=version, signer_id=ctx["doc"].pk).count() == 1
    note = ClinicalNote.objects.get(pk=uid(draft["note_id"]))
    assert note.status == "SIGNED" and note.current_version_id == version.pk
    valid = facade.verify_note_snapshot(version_id=signed["version_id"], actor=ctx["doc"])
    assert valid["valid"] is True and valid["snapshot_hash"] == signed["snapshot_hash"]
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_note_snapshot(
            version_id=signed["version_id"], content_json={"tampered": True}, actor=ctx["doc"],
        )
    assert exc.value.code == "SNAPSHOT_TAMPERED_409"
    got = facade.get_note_version(version_id=signed["version_id"], actor=ctx["doc"])
    assert got["content_json"]["chief_complaint"] == "胸痛"
    assert len(got["signatures"]) == 1
    with pytest.raises(facade.DomainError) as exc:
        facade.get_note_version(version_id=signed["version_id"], actor=ctx["other_doc"])
    assert exc.value.code == "FORBIDDEN_403"
    listed = facade.list_note_versions(note_id=draft["note_id"], actor=ctx["doc"])
    assert listed["count"] == 1 and "content_json" not in listed["versions"][0]
    assert facade.verify_note_snapshot(version_id=signed["version_id"])["valid"] is True


@pytest.mark.django_db(transaction=True)
def test_template_required_fields_and_type_validation():
    ctx = setup_clinical("tp")
    NoteTemplate.objects.create(
        code="PROGRESS", version=1, status="PUBLISHED",
        schema_json={"required": ["chief_complaint", "assessment"]},
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.save_note_draft(
            ctx["encounter_id"], "INVALID", content_json={"x": 1},
            actor=ctx["doc"], idempotency_key="tp-bad-type",
        )
    assert exc.value.code == "NOTE_TYPE_INVALID_422"
    draft = facade.save_note_draft(
        ctx["encounter_id"], "PROGRESS", content_json={"chief_complaint": "胸痛"},
        actor=ctx["doc"], idempotency_key="tp-draft",
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.sign_note(
            draft["note_id"], expected_version=draft["version"], password=STRONG,
            actor=ctx["doc"], idempotency_key="tp-sign-missing",
        )
    assert exc.value.code == "NOTE_TEMPLATE_INCOMPLETE_422"
    assert "missing_fields" in exc.value.detail
    assert "胸痛" not in str(exc.value.detail)


@pytest.mark.django_db(transaction=True)
def test_signed_version_and_signature_trigger_immutability():
    ctx = setup_clinical("im")
    _, signed = sign_sample_note(ctx, key="im-note")
    version = ClinicalNoteVersion.objects.get(pk=uid(signed["version_id"]))
    table = ClinicalNoteVersion._meta.db_table
    msg = _raw_error(
        f'UPDATE "{table}" SET content_jsonb = %s WHERE id = %s',
        ['{"chief_complaint":"篡改"}', version.pk.hex],
    )
    assert "immutable" in msg
    msg = _raw_error(f'DELETE FROM "{table}" WHERE id = %s', [version.pk.hex])
    assert "immutable" in msg
    sig_table = NoteSignature._meta.db_table
    msg = _raw_error(
        f'UPDATE "{sig_table}" SET signer_role_snapshot = %s WHERE version_id = %s',
        ["sys_admin", version.pk.hex],
    )
    assert "immutable" in msg
    msg = _raw_error(f'DELETE FROM "{sig_table}" WHERE version_id = %s', [version.pk.hex])
    assert "immutable" in msg
    # 白名单元数据列 is_current 可切换
    with connection.cursor() as cursor:
        cursor.execute(f'UPDATE "{table}" SET is_current = %s WHERE id = %s',
                       [False, version.pk.hex])


@pytest.mark.django_db(transaction=True)
def test_draft_version_conflict_and_single_current_constraint():
    ctx = setup_clinical("cv")
    draft = facade.save_note_draft(
        ctx["encounter_id"], "PROGRESS", content_json={"chief_complaint": "A"},
        actor=ctx["doc"], idempotency_key="cv-d1",
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.save_note_draft(
            ctx["encounter_id"], "PROGRESS", content_json={"chief_complaint": "B"},
            expected_version=99, actor=ctx["doc"], idempotency_key="cv-d2-stale",
        )
    assert exc.value.code == "NOTE_VERSION_CONFLICT_409"
    updated = facade.save_note_draft(
        ctx["encounter_id"], "PROGRESS", content_json={"chief_complaint": "B"},
        expected_version=draft["version"], actor=ctx["doc"], idempotency_key="cv-d2",
    )
    assert updated["draft_version"] == 1 and updated["version"] == draft["version"] + 1
    signed = facade.sign_note(
        draft["note_id"], expected_version=updated["version"], password=STRONG,
        actor=ctx["doc"], idempotency_key="cv-sign",
    )
    assert signed["signed_version"] == 1
    note = ClinicalNote.objects.get(pk=uid(draft["note_id"]))
    assert ClinicalNoteVersion.objects.filter(note=note, is_current=True).count() == 1
