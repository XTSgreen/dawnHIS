"""按员工会话路由查询未确认的科室危急值。"""

from collections.abc import Iterator

from django.db.models import Exists, OuterRef, Q

from apps.kernel import facade
from apps.realtime.models import EventDeliveryReceipt, RealtimeEvent, WorkstationSession
from apps.realtime.services.routing import event_matches_session, session_context


def unacked_critical_events(session: WorkstationSession) -> Iterator[RealtimeEvent]:
    ctx = session_context(session)
    if (ctx.is_public or not ctx.staff_id or not session.department_id
            or not ctx.department_code or ctx.staff_role in {"sys_admin", "ops_director"}):
        return
    if "critical_value.read" not in facade.get_workstation_config(ctx.staff_role).permissions:
        return

    acked = EventDeliveryReceipt.objects.filter(
        event_id=OuterRef("pk"), receipt_type=EventDeliveryReceipt.RECEIPT_ACKED,
    )
    rows = RealtimeEvent.objects.filter(
        Q(priority__in=("STAT", "URGENT")) | Q(event_type__icontains="CRITICAL"),
        ~Exists(acked),
        is_public_safe=False,
        department_code__in=(ctx.department_code, ""),
    ).order_by("seq")
    for event in rows.iterator():
        if (event.department_code or event.target_departments) and event_matches_session(event, ctx):
            yield event
