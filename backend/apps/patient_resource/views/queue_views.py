"""候诊队列与叫号接诊 REST 视图。"""

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, device_fingerprint, idem_key, if_match, int_value, query_params, require_user, session_id


class EnqueueTicketView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = query_params(request)
        result = facade.list_queue_tickets(
            department_code=params.get("department_code"),
            status=params.get("status"),
            ticket_no=params.get("ticket_no"),
            limit=int_value(params.get("limit"), 50, field="查询上限"),
            offset=int_value(params.get("offset"), 0, field="偏移量"),
            actor=actor,
        )
        return Response(result, status=200)

    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.enqueue_ticket(
            data.get("encounter_id"), data.get("schedule_id"), data.get("department_code"),
            data.get("priority"), data.get("room_id", ""), data.get("ticket_no"),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class CallNextView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.call_next(
            data.get("doctor_id"), data.get("room_id", ""), session_id(request, data),
            data.get("department_code"), device_fingerprint(request, data),
            data.get("lease_seconds", 120), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class AcceptTicketView(APIView):
    def post(self, request, ticket_id):
        actor = require_user(request)
        data = body(request)
        result = facade.accept_ticket(
            ticket_id, data.get("lease_token") or data.get("token"), if_match(request, data),
            data.get("doctor_id"), session_id(request, data), device_fingerprint(request, data),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class CheckInTicketView(APIView):
    def post(self, request, ticket_id):
        actor = require_user(request)
        result = facade.check_in_ticket(
            ticket_id, actor=actor, idempotency_key=idem_key(request, body(request)),
        )
        return Response(result, status=200)


class SkipTicketView(APIView):
    def post(self, request, ticket_id):
        actor = require_user(request)
        data = body(request)
        result = facade.skip_ticket(
            ticket_id, data.get("reason", ""), data.get("lease_token") or data.get("token", ""),
            if_match(request, data), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class RequeueTicketView(APIView):
    def post(self, request, ticket_id):
        actor = require_user(request)
        data = body(request)
        result = facade.requeue_no_show(
            ticket_id, data.get("reason", ""), if_match(request, data),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class CompleteTicketView(APIView):
    def post(self, request, ticket_id):
        actor = require_user(request)
        data = body(request)
        result = facade.complete_ticket(
            ticket_id, if_match(request, data), data.get("reason", ""),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)
