"""药师待审处方工作队列查询。"""

from __future__ import annotations

from ..models import ClinicalOrder
from .common import staff_snapshot

READ_GLOBAL = {"sys_admin", "ops_director", "sec_auditor"}


def list_order_workqueue(actor=None, *, status=None, review_status=None, limit=200, offset=0):
    staff = staff_snapshot(actor)
    if staff["role"] not in {"pharmacist"} | READ_GLOBAL:
        return {"count": 0, "orders": [], "items": []}
    qs = ClinicalOrder.objects.all()
    status_text = str(status or "").strip()
    review_text = str(review_status or "").strip()
    if not status_text and not review_text:
        review_text = "PENDING"
        qs = qs.filter(status__in=("VERIFIED", "ACTIVE"))
    if status_text:
        values = [item.strip().upper() for item in status_text.split(",") if item.strip()]
        if values:
            qs = qs.filter(status__in=values)
    elif review_text.upper() == "PENDING":
        qs = qs.filter(status__in=("VERIFIED", "ACTIVE"))
    if review_text:
        qs = qs.filter(review_status=review_text.upper())
    qs = qs.order_by("-created_at", "-pk")
    try:
        li = max(1, min(int(limit or 200), 500))
    except (TypeError, ValueError):
        li = 200
    try:
        off = max(0, int(offset or 0))
    except (TypeError, ValueError):
        off = 0
    total = qs.count()
    from .orders import order_dto
    rows = [order_dto(item) for item in qs[off:off + li]]
    return {"count": total, "orders": rows, "items": rows}
