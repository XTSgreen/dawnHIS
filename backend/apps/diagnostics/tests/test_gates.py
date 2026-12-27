"""锁序反例、跨表归属约束与模块静态门禁测试。"""

from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

import pytest
from django.db import DatabaseError, transaction

from apps.diagnostics import facade
from apps.diagnostics.models import LabReport, Specimen
from apps.kernel import facade as kernel
from apps.kernel.locking import LockOrderViolationError
from .helpers import key, make_received, make_released_lab, setup_diag


@pytest.mark.django_db(transaction=True)
def test_lock_order_l9_cannot_acquire_l8_and_valid_order_succeeds():
    ctx = setup_diag("lock")
    specimen = make_received(ctx)
    released = make_released_lab(ctx, {"items": [{"item_code": "K", "value": "4.0"}]},
                                 specimen=specimen)["report"]
    specimen_uuid = UUID(specimen["specimen_id"])
    report_uuid = UUID(released["report_id"])
    with pytest.raises(LockOrderViolationError) as exc:
        with transaction.atomic():
            kernel.lock_one(LabReport, report_uuid)
            kernel.lock_one(Specimen, specimen_uuid)
    assert exc.value.code == "lock_order_violation"
    with transaction.atomic():
        kernel.lock_one(Specimen, specimen_uuid)
        kernel.lock_one(LabReport, report_uuid)
    # 事务外锁行必须拒绝
    with pytest.raises(facade.DomainError) as exc:
        kernel.lock_one(Specimen, specimen_uuid)
    assert exc.value.code == "transaction_required"


@pytest.mark.django_db(transaction=True)
def test_specimen_cross_table_binding_trigger_rejects_mismatched_order_owner():
    ctx = setup_diag("bind")
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic():
            Specimen.objects.create(
                barcode=f"BAD-{uuid4().hex[:10]}", order_id=ctx["order_id"],
                patient_id=uuid4(), encounter_id=ctx["encounter_id"], status="APPLIED",
            )
    assert (
        "diag_specimen_binding_insert_i" in str(exc.value)
        or "diag_specimen_order_binding_mismatch" in str(exc.value)
    )


def test_diagnostics_module_stays_facade_only_and_single_file_under_450_lines():
    module_dir = Path(__file__).resolve().parents[1]
    forbidden = [
        "apps.kernel.models", "apps.patient_resource.models", "apps.emr.models",
        "apps.orders_med.models", "apps.realtime", "apps.billing", "apps.interop_research",
    ]
    violations = []
    for path in module_dir.rglob("*.py"):
        rel = path.relative_to(module_dir)
        if "tests" in rel.parts or "migrations" in rel.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            if token in text:
                violations.append(f"{rel}:{token}")
        if len(text.splitlines()) > 450:
            violations.append(f"{rel}:line_limit")
    assert violations == []
