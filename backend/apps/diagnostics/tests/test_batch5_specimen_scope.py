"""标本采集等写操作按就诊范围校验、外病区护士 403 与医技职责放行回归测试。"""

from __future__ import annotations

from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from apps.diagnostics import facade
from .helpers import key, make_applied, make_department, make_user, setup_diag


@pytest.mark.django_db(transaction=True)
def test_foreign_ward_nurse_collect_returns_403_while_technician_flow_allowed():
    ctx = setup_diag("b5spec")
    card = make_department("CARD", "心内科")
    foreign_nurse = make_user(f"b5_foreign_nurse_{uuid4().hex[:6]}", "nurse", card)
    lab = make_department("LAB", "检验科")
    lab_tech = make_user(f"b5_lab_tech_{uuid4().hex[:6]}", "technician", lab)

    applied = make_applied(ctx, actor=ctx["nurse"])
    client = APIClient()
    client.force_authenticate(user=foreign_nurse)
    denied = client.post(
        f"/api/v3/diagnostics/specimens/{applied['specimen_id']}/collect",
        {"barcode": applied["barcode"]},
        format="json", HTTP_IDEMPOTENCY_KEY=key("b5-foreign-collect"),
    )
    assert denied.status_code == 403

    with pytest.raises(facade.DomainError) as exc:
        facade.collect_specimen(
            applied["specimen_id"], barcode=applied["barcode"], actor=foreign_nurse,
            idempotency_key=key("b5-foreign-direct"),
        )
    assert exc.value.status_code == 403

    collected = facade.collect_specimen(
        applied["specimen_id"], barcode=applied["barcode"], actor=ctx["nurse"],
        idempotency_key=key("b5-own-collect"),
    )
    assert collected["status"] == "COLLECTED"
    facade.handover_specimen(
        collected["specimen_id"], actor=ctx["nurse"], idempotency_key=key("b5-own-handover"),
    )
    received = facade.receive_specimen(
        collected["specimen_id"], barcode=collected["barcode"], actor=lab_tech,
        idempotency_key=key("b5-tech-receive"),
    )
    assert received["status"] == "RECEIVED"
    consumed = facade.consume_specimen(
        received["specimen_id"], actor=lab_tech, idempotency_key=key("b5-tech-consume"),
    )
    assert consumed["status"] == "CONSUMED"


@pytest.mark.django_db(transaction=True)
def test_foreign_ward_nurse_apply_specimen_returns_403():
    ctx = setup_diag("b5apply")
    card = make_department("CARD", "心内科")
    foreign_nurse = make_user(f"b5_apply_foreign_{uuid4().hex[:6]}", "nurse", card)
    client = APIClient()
    client.force_authenticate(user=foreign_nurse)
    denied = client.post(
        "/api/v3/diagnostics/specimens",
        {
            "order_id": ctx["order_id"], "patient_id": ctx["patient_id"],
            "encounter_id": ctx["encounter_id"], "item_codes": ["K"],
            "barcode": f"BC-{uuid4().hex[:10].upper()}",
        },
        format="json", HTTP_IDEMPOTENCY_KEY=key("b5-foreign-apply-http"),
    )
    assert denied.status_code == 403
    with pytest.raises(facade.DomainError) as exc:
        facade.apply_specimen(
            ctx["order_id"], patient_id=ctx["patient_id"],
            encounter_id=ctx["encounter_id"], item_codes=["K"],
            barcode=f"BC-{uuid4().hex[:10].upper()}", actor=foreign_nurse,
            idempotency_key=key("b5-foreign-apply-direct"),
        )
    assert exc.value.status_code == 403
