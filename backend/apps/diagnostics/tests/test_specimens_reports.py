"""标本全生命周期、重采/拒收、报告版本化与双引擎触发器测试。"""

from __future__ import annotations

from uuid import uuid4

import pytest
from django.db import DatabaseError, IntegrityError, connection, transaction

from apps.diagnostics import facade
from apps.diagnostics.models import (
    ImagingReport, LabReport, Specimen, SpecimenBindingAudit,
)
from apps.kernel.models import EventLog
from .helpers import key, make_applied, make_received, make_user, setup_diag


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_specimen_full_lifecycle_reject_recollect_and_idempotency():
    ctx = setup_diag("spec")
    code = f"BC-{uuid4().hex[:8].upper()}"
    # apply 幂等与条码冲突
    applied = facade.apply_specimen(
        ctx["order_id"], patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
        item_codes=["K"], barcode=code, actor=ctx["nurse"], idempotency_key="spec-apply-idem",
    )
    assert applied["status"] == "APPLIED" and applied["version"] == 0
    replay = facade.apply_specimen(
        ctx["order_id"], patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
        item_codes=["K"], barcode=code, actor=ctx["nurse"], idempotency_key="spec-apply-idem",
    )
    assert replay["specimen_id"] == applied["specimen_id"]
    with pytest.raises(facade.DomainError) as exc:
        facade.apply_specimen(
            ctx["order_id"], barcode=code, actor=ctx["nurse"], idempotency_key=key("dup"),
        )
    assert exc.value.code == "SPEC_BARCODE_DUP" and exc.value.status_code == 409

    # 非法跃迁与无资质采集
    applied2 = make_applied(ctx)
    with pytest.raises(facade.DomainError) as exc:
        facade.handover_specimen(applied2["specimen_id"], actor=ctx["nurse"],
                                 idempotency_key=key("bad-ho"))
    assert exc.value.code == "SPEC_ILLEGAL_TRANSITION"
    with pytest.raises(facade.DomainError) as exc:
        facade.receive_specimen(applied2["specimen_id"], actor=ctx["tech"],
                                idempotency_key=key("bad-rcv"))
    assert exc.value.code == "SPEC_ILLEGAL_TRANSITION"
    front = make_user(f"fd_{uuid4().hex[:6]}", "front_desk", ctx["ed"])
    with pytest.raises(facade.DomainError) as exc:
        facade.collect_specimen(applied2["specimen_id"], barcode=key("BC"),
                                actor=front, idempotency_key=key("unauth-col"))
    assert exc.value.code == "SPEC_COLLECTOR_UNAUTHORIZED" and exc.value.status_code == 403

    # 正常采集→交接→签收→消耗→处置
    collected = facade.collect_specimen(
        applied["specimen_id"], barcode=code, collector_id=str(ctx["nurse"].pk),
        container_type="EDTA", actor=ctx["nurse"], idempotency_key="col-1",
    )
    assert collected["status"] == "COLLECTED" and collected["version"] == 1
    replay_col = facade.collect_specimen(
        applied["specimen_id"], barcode=code, collector_id=str(ctx["nurse"].pk),
        container_type="EDTA", actor=ctx["nurse"], idempotency_key="col-1",
    )
    assert replay_col["status"] == "COLLECTED"
    assert EventLog.objects.filter(event_type="SpecimenCollected").count() == 1
    # 采集中条码唯一
    applied3 = make_applied(ctx)
    with pytest.raises(facade.DomainError) as exc:
        facade.collect_specimen(applied3["specimen_id"], barcode=code,
                                actor=ctx["nurse"], idempotency_key=key("dup-col"))
    assert exc.value.code == "SPEC_BARCODE_DUP"

    in_transit = facade.handover_specimen(
        applied["specimen_id"], to_user_id=str(ctx["tech"].pk), transport_note="冷链",
        actor=ctx["nurse"], idempotency_key=key("ho"),
    )
    assert in_transit["status"] == "IN_TRANSIT"
    with pytest.raises(facade.DomainError) as exc:
        facade.receive_specimen(applied["specimen_id"], barcode="WRONG",
                                actor=ctx["tech"], idempotency_key=key("wrong-scan"))
    assert exc.value.code == "SPEC_PATIENT_MISMATCH"
    received = facade.receive_specimen(
        applied["specimen_id"], barcode=code, actor=ctx["tech"],
        idempotency_key=key("rcv"),
    )
    assert received["status"] == "RECEIVED"
    consumed = facade.consume_specimen(
        applied["specimen_id"], actor=ctx["tech"], idempotency_key=key("consume"),
    )
    assert consumed["status"] == "CONSUMED"
    disposed = facade.dispose_specimen(
        applied["specimen_id"], actor=ctx["tech"], idempotency_key=key("dispose"),
    )
    assert disposed["status"] == "DISPOSED"
    with pytest.raises(facade.DomainError) as exc:
        facade.consume_specimen(applied["specimen_id"], actor=ctx["tech"],
                                idempotency_key=key("again"))
    assert exc.value.code == "SPEC_ILLEGAL_TRANSITION"

    # 拒收原因必填与重采
    rejected_spec = make_received(ctx)
    with pytest.raises(facade.DomainError) as exc:
        facade.reject_specimen(rejected_spec["specimen_id"], reason_code=" ",
                               actor=ctx["tech"], idempotency_key=key("rej-bad"))
    assert exc.value.code == "SPEC_REJECT_REASON_REQUIRED" and exc.value.status_code == 422
    rejected = facade.reject_specimen(
        rejected_spec["specimen_id"], reason_code="HEMOLYZED", reason_text="溶血",
        actor=ctx["tech"], idempotency_key=key("rej"),
    )
    assert rejected["status"] == "REJECTED" and rejected["reject_reason_code"] == "HEMOLYZED"
    with pytest.raises(facade.DomainError) as exc:
        facade.consume_specimen(rejected_spec["specimen_id"], actor=ctx["tech"],
                                idempotency_key=key("rej-consume"))
    assert exc.value.code == "SPEC_ILLEGAL_TRANSITION"
    new_code = f"REC-{uuid4().hex[:8].upper()}"
    recollected = facade.recollect_specimen(
        rejected_spec["specimen_id"], new_barcode=new_code, reason_code="HEMOLYZED",
        actor=ctx["nurse"], idempotency_key=key("recollect"),
    )
    assert recollected["status"] == "APPLIED"
    assert recollected["replaced_specimen_id"] == rejected_spec["specimen_id"]
    original = Specimen.objects.get(pk=rejected_spec["specimen_id"])
    assert original.status == "REJECTED"
    assert SpecimenBindingAudit.objects.filter(
        specimen_id=recollected["specimen_id"], action="RECOLLECT").exists()
    with pytest.raises(facade.DomainError) as exc:
        facade.recollect_specimen(
            rejected_spec["specimen_id"], new_barcode=f"REC2-{uuid4().hex[:6]}",
            actor=ctx["nurse"], idempotency_key=key("recollect-dup"),
        )
    assert exc.value.code == "SPEC_RECOLLECT_DUP" and exc.value.status_code == 409

    # 绑定字段不可变与终态防回退（DB 触发器）
    raw = Specimen.objects.get(pk=rejected_spec["specimen_id"])
    table = Specimen._meta.db_table
    err = _raw_error(
        f'UPDATE "{table}" SET order_id = %s WHERE id = %s',
        [uuid4().hex, raw.pk.hex],
    )
    assert "diag_specimen_binding_immutable" in err
    err = _raw_error(
        f'UPDATE "{table}" SET status = %s WHERE id = %s',
        ["COLLECTED", raw.pk.hex],
    )
    assert "diag_specimen_terminal_status" in err
    err = _raw_error(
        f'UPDATE "{table}" SET barcode = %s WHERE id = %s',
        ["HACKED-BC", raw.pk.hex],
    )
    assert "diag_specimen_barcode_immutable" in err


@pytest.mark.django_db(transaction=True)
def test_report_versioning_release_immutability_and_late_guards():
    ctx = setup_diag("rep")
    specimen = make_received(ctx)
    draft = facade.create_lab_report(
        specimen["specimen_id"], {"items": [{"item_code": "K", "value": "4.1"}]},
        actor=ctx["tech"], idempotency_key=key("lab-create"),
    )
    assert draft["status"] == "DRAFT" and draft["version"] == 1 and not draft["current"]
    with pytest.raises(facade.DomainError) as exc:
        facade.release_lab_report(draft["report_id"], actor=ctx["tech"],
                                  idempotency_key=key("rel-draft"))
    assert exc.value.code == "DIAG_ILLEGAL_TRANSITION"
    verified = facade.verify_lab_report(
        draft["report_id"], expected_version=1, actor=ctx["tech"],
        idempotency_key=key("lab-verify"),
    )
    assert verified["status"] == "VERIFIED"
    released = facade.release_lab_report(
        draft["report_id"], expected_version=1, actor=ctx["tech"],
        idempotency_key=key("lab-release"),
    )
    assert released["status"] == "RELEASED" and released["current"] is True

    amended = facade.amend_lab_report(
        released["report_id"], result_json={"items": [{"item_code": "K", "value": "4.2"}]},
        change_reason="复测修正", actor=ctx["tech"], idempotency_key=key("amend"),
    )
    assert amended["version"] == 2 and amended["status"] == "DRAFT" and not amended["current"]
    old = LabReport.objects.get(pk=released["report_id"])
    assert old.status == "RELEASED" and old.current is True
    facade.verify_lab_report(amended["report_id"], expected_version=2,
                             actor=ctx["tech"], idempotency_key=key("v2-verify"))
    v2 = facade.release_lab_report(amended["report_id"], expected_version=2,
                                   actor=ctx["tech"], idempotency_key=key("v2-release"))
    assert v2["status"] == "RELEASED" and v2["current"] is True
    old.refresh_from_db()
    assert old.current is False and old.status == "RELEASED"
    assert LabReport.objects.filter(specimen_id=specimen["specimen_id"]).count() == 2
    # 当前发布版唯一
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            LabReport.objects.filter(pk=old.pk).update(current=True)

    # 已发布报告禁止篡改核心字段/删除
    table = LabReport._meta.db_table
    row = LabReport.objects.get(pk=released["report_id"])
    err = _raw_error(
        f'UPDATE "{table}" SET result_json = %s WHERE id = %s',
        ['{"hacked": true}', row.pk.hex],
    )
    assert "diag_labreport_released_immutable" in err
    err = _raw_error(
        f'UPDATE "{table}" SET snapshot_hash = %s WHERE id = %s',
        ["0" * 64, row.pk.hex],
    )
    assert "diag_labreport_released_immutable" in err
    err = _raw_error(f'DELETE FROM "{table}" WHERE id = %s', [row.pk.hex])
    assert "diag_labreport_released" in err

    # 迟到报告：不可发布、不可改回 late=false
    late = facade.create_lab_report(
        specimen["specimen_id"], {"items": [{"item_code": "K", "value": "9.9"}]},
        actor=ctx["tech"], idempotency_key=key("late"), late_after_stop=True,
    )
    assert late["late_after_stop"] is True and late["status"] == "LATE_AFTER_STOP"
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_lab_report(late["report_id"], actor=ctx["tech"],
                                 idempotency_key=key("late-verify"))
    assert exc.value.code == "DIAG_ILLEGAL_TRANSITION"
    late_row = LabReport.objects.get(pk=late["report_id"])
    err = _raw_error(
        f'UPDATE "{table}" SET late_after_stop = FALSE WHERE id = %s', [late_row.pk.hex],
    )
    assert "diag_labreport_late_guard" in err or "diag_labreport_late_after_stop" in err
    err = _raw_error(
        f'UPDATE "{table}" SET status = %s WHERE id = %s',
        ["RELEASED", late_row.pk.hex],
    )
    assert "diag_labreport_late_guard" in err or "diag_labreport_late_after_stop" in err

    # 影像报告同样版本化、修订与已发布不可变
    img = facade.create_imaging_report(
        ctx["order_id"], f"ACC-{uuid4().hex[:8].upper()}",
        {"findings": "未见异常", "impression": "正常"}, actor=ctx["tech"],
        idempotency_key=key("img"),
    )
    facade.verify_imaging_report(img["report_id"], expected_version=1, actor=ctx["tech"],
                                 idempotency_key=key("img-v"))
    rel = facade.release_imaging_report(img["report_id"], expected_version=1,
                                        actor=ctx["tech"], idempotency_key=key("img-r"))
    assert rel["status"] == "RELEASED" and rel["current"] is True
    amd = facade.amend_imaging_report(
        rel["report_id"], report_json={"findings": "复查", "impression": "正常"},
        actor=ctx["tech"], idempotency_key=key("img-amend"),
    )
    assert amd["version"] == 2 and not amd["current"]
    img_table = ImagingReport._meta.db_table
    img_row = ImagingReport.objects.get(pk=rel["report_id"])
    err = _raw_error(
        f'UPDATE "{img_table}" SET report_json = %s WHERE id = %s',
        ['{"impression": "hack"}', img_row.pk.hex],
    )
    assert "diag_imagingreport_released_immutable" in err
    err = _raw_error(f'DELETE FROM "{img_table}" WHERE id = %s', [img_row.pk.hex])
    assert "diag_imagingreport_released" in err
