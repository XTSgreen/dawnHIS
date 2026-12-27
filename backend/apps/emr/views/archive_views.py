"""归档冻结、双审限时解冻与法律留置 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, if_match, reauth_password, require_user


class FreezeArchiveView(APIView):
    def post(self, request, encounter_id=None):
        actor = require_user(request)
        data = body(request)
        target = encounter_id or data.get("encounter_id")
        result = facade.freeze_archive(
            target, batch=data.get("batch"),
            freeze_reason=data.get("freeze_reason") if data.get("freeze_reason") is not None else data.get("reason"),
            expected_version=if_match(request, data), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class RequestUnfreezeView(APIView):
    def post(self, request, archive_id=None):
        actor = require_user(request)
        data = body(request)
        result = facade.request_unfreeze(
            encounter_id=data.get("encounter_id"), archive_id=archive_id or data.get("archive_id"),
            scope=data.get("scope"), scope_json=data.get("scope_json"), reason=data.get("reason"),
            unfreeze_reason=data.get("unfreeze_reason"),
            ttl_hours=data.get("ttl_hours", 24), expires_at=data.get("expires_at"),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class ApproveUnfreezeView(APIView):
    def post(self, request, request_id):
        actor = require_user(request)
        data = body(request)
        result = facade.approve_unfreeze(
            request_id, password=reauth_password(request, data),
            expires_at=data.get("expires_at"), ttl_hours=data.get("ttl_hours"),
            expected_version=if_match(request, data), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class ReleaseArchiveView(APIView):
    def post(self, request, archive_id=None):
        actor = require_user(request)
        data = body(request)
        result = facade.release_archive(
            archive_id=archive_id or data.get("archive_id"), encounter_id=data.get("encounter_id"),
            reason=data.get("reason"), expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class LegalHoldCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.register_legal_hold(
            encounter_id=data.get("encounter_id"), archive_id=data.get("archive_id"),
            authority=data.get("authority"), reference_no=data.get("reference_no"),
            end_at=data.get("end_at"),
            reason=data.get("reason") or data.get("legal_reason"), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class LegalHoldReleaseView(APIView):
    def post(self, request, hold_id):
        actor = require_user(request)
        data = body(request)
        result = facade.release_legal_hold(
            hold_id, reason=data.get("reason"), expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)
