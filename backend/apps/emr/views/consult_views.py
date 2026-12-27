"""会诊发起、应答、会诊文书与完成取消 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, content_value, idem_key, if_match, query_merged, require_user


class ConsultCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        raw_invitees = data.get("invitee_ids")
        if raw_invitees is None:
            raw_invitees = data.get("invitees")
        if raw_invitees is None and data.get("invitee_id") is not None:
            raw_invitees = [data.get("invitee_id")]
        if isinstance(raw_invitees, str):
            raw_invitees = [item.strip() for item in raw_invitees.split(",") if item.strip()]
        result = facade.request_consult(
            data.get("encounter_id"), consult_type=data.get("consult_type", "GENERAL"),
            reason=data.get("reason", ""), invitee_ids=raw_invitees,
            due_at=data.get("due_at"), due_in_minutes=data.get("due_in_minutes"),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)

    def get(self, request):
        actor = require_user(request)
        data = query_merged(request)
        result = facade.get_consult(
            consult_id=data.get("consult_id"), encounter_id=data.get("encounter_id"), actor=actor,
        )
        return Response(result, status=200)


class ConsultDetailView(APIView):
    def get(self, request, consult_id):
        actor = require_user(request)
        return Response(facade.get_consult(consult_id=consult_id, actor=actor), status=200)


class RespondConsultView(APIView):
    def post(self, request, consult_id):
        actor = require_user(request)
        data = body(request)
        result = facade.respond_consult(
            consult_id, decision=data.get("decision"), accept=data.get("accept"),
            comment=data.get("comment") or data.get("opinion") or data.get("reason", ""),
            expected_version=if_match(request, data), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class ReviseConsultNoteView(APIView):
    def post(self, request, consult_id):
        actor = require_user(request)
        data = body(request)
        result = facade.revise_consult_note(
            consult_id, note_id=data.get("note_id"), content_json=content_value(data),
            base_version_id=data.get("base_version_id"),
            expected_version=if_match(request, data),
            reason_code=data.get("reason_code", "CONSULT_NOTE"),
            reason_text=data.get("reason_text", "Consult note"), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class CompleteConsultView(APIView):
    def post(self, request, consult_id):
        actor = require_user(request)
        data = body(request)
        result = facade.complete_consult(
            consult_id, conclusion=data.get("conclusion", ""),
            expected_version=if_match(request, data), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class CancelConsultView(APIView):
    def post(self, request, consult_id):
        actor = require_user(request)
        data = body(request)
        result = facade.cancel_consult(
            consult_id, reason=data.get("reason", ""),
            expected_version=if_match(request, data), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=200)
