"""召回公共 DTO、范围与覆盖计算工具。"""

from __future__ import annotations

from ..models import DrugRecallAffectedDispense, DrugRecallOrder
from .common import error, row_or_404, utc_iso

RECALL_ISSUED_STATES = ("ISSUED", "NOTIFYING", "RECOVERING", "RECONCILED")
RECALL_OPEN_STATES = ("DRAFT", "ISSUED", "NOTIFYING", "RECOVERING", "RECONCILED")


def recall_dto(recall: DrugRecallOrder) -> dict:
    batch = recall.batch
    return {
        "recall_id": str(recall.pk), "recall_no": recall.recall_no,
        "drug_code": recall.drug_code, "batch_id": str(recall.batch_id),
        "batch_no": batch.batch_no if batch else None,
        "warehouse_id": batch.warehouse_id if batch else None,
        "batch_status": batch.status if batch else None,
        "recall_level": recall.recall_level, "reason_code": recall.reason_code,
        "source_ref": recall.source_ref, "status": recall.status,
        "coverage_total": int(recall.coverage_total),
        "coverage_done": int(recall.coverage_done),
        "issued_at": utc_iso(recall.issued_at), "closed_at": utc_iso(recall.closed_at),
        "version": int(recall.version),
    }


def affected_refs(recall: DrugRecallOrder):
    return DrugRecallAffectedDispense.objects.filter(recall=recall).order_by("id")


def coverage_done(recall: DrugRecallOrder) -> int:
    terminal = affected_refs(recall).filter(status__in=("RETURNED", "DISPOSED")).count()
    return min(int(recall.coverage_total), 1 + terminal)


def get_recall_probe(recall_id):
    return row_or_404(
        DrugRecallOrder, recall_id, code="RECALL_NOT_FOUND_404", message="召回单不存在",
    )
