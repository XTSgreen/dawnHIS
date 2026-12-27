"""急诊分诊与受控绿通 REST 视图。"""

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, if_match, require_user


def _triage_request(request, encounter_id=None):
    actor = require_user(request)
    data = body(request)
    result = facade.triage_patient(
        encounter_id or data.get("encounter_id"), data.get("level"), data.get("vitals"),
        data.get("chief_complaint", ""), data.get("reason", ""),
        actor=actor, idempotency_key=idem_key(request),
    )
    return Response(result, status=201)


class TriageView(APIView):
    def post(self, request, encounter_id=None):
        return _triage_request(request, encounter_id)


class ReTriageView(APIView):
    def post(self, request, triage_id):
        actor = require_user(request)
        data = body(request)
        result = facade.re_triage(
            triage_id, data.get("level"), data.get("vitals"), data.get("chief_complaint"),
            data.get("reason", ""), if_match(request, data), data.get("reviewer_id"),
            data.get("reviewer_password"), data.get("password"),
            data.get("new_level"), data.get("review_reason"),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class GreenChannelRequestView(APIView):
    def post(self, request, encounter_id=None):
        actor = require_user(request)
        data = body(request)
        result = facade.request_green_channel(
            encounter_id or data.get("encounter_id"), data.get("reason"), data.get("scope"),
            data.get("valid_until"), data.get("expected_duration_seconds"), data.get("evidence"),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class GreenChannelApproveView(APIView):
    def post(self, request, approval_id):
        actor = require_user(request)
        data = body(request)
        default_decision = "REJECTED" if request.path.rstrip("/").endswith("/reject") else "APPROVED"
        result = facade.approve_green_channel(
            approval_id, data.get("decision", default_decision), data.get("decision_reason", ""),
            data.get("password"), data.get("approver_password"), data.get("valid_until"),
            if_match(request, data), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class GreenChannelActivateView(APIView):
    def post(self, request, approval_id):
        actor = require_user(request)
        data = body(request)
        result = facade.activate_green_channel(
            approval_id, data.get("encounter_id"), if_match(request, data),
            data.get("valid_until"), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class GreenChannelConsumeView(APIView):
    def post(self, request, grant_id):
        actor = require_user(request)
        data = body(request)
        result = facade.consume_green_channel(
            grant_id, data.get("target_type"), data.get("target_id"), data.get("encounter_id"),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class GreenChannelRevokeView(APIView):
    def post(self, request, grant_id):
        actor = require_user(request)
        data = body(request)
        result = facade.revoke_green_channel(
            grant_id, data.get("reason", ""), if_match(request, data),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)
