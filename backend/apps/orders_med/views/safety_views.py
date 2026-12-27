"""皮试双签、独立审批令牌与统一给药 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import (
    body, idem_key, if_match, query_merged, reauth_password, reject_fields, require_user,
    session_id,
)

OVERRIDE_FORBIDDEN_FIELDS = (
    "approver_id", "approver_username", "doctor_username", "doctor_password",
    "approver_password", "issued_at", "expires_at", "status", "consumed_at",
    "consumed_by", "consumed_mar_id", "action_hash", "version",
)
REALTIME_ADMIN_FORBIDDEN = (
    "administered_at", "is_retrospective", "plan_status", "event_id", "outbox_event_id",
    "status", "executed_by", "retrospective_review_id", "version",
)


class OrderSkinTestView(APIView):
    def post(self, request, order_id=None):
        actor = require_user(request)
        data = body(request)
        return Response(facade.order_skin_test(
            data.get("plan_id"), order_id=order_id or data.get("order_id"),
            drug_code=data.get("drug_code"), test_type=data.get("test_type", "INTRADERMAL"),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=201)


class SkinTestCollectionView(APIView):
    def get(self, request):
        actor = require_user(request)
        data = query_merged(request)
        return Response(facade.list_skin_tests(
            patient_id=data.get("patient_id"), order_id=data.get("order_id"),
            plan_id=data.get("plan_id"), actor=actor,
        ), status=200)


class SkinTestDetailView(APIView):
    def get(self, request, skin_test_id):
        actor = require_user(request)
        return Response(facade.get_skin_test(skin_test_id, actor=actor), status=200)


class RecordSkinTestView(APIView):
    def post(self, request, skin_test_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.record_skin_test(
            skin_test_id, data.get("result"), batch_no=data.get("batch_no", ""),
            notes=data.get("notes", ""), actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)


class DualSignSkinTestView(APIView):
    def post(self, request, skin_test_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.dual_sign_skin_test(
            skin_test_id, password=reauth_password(request, data), result=data.get("result"),
            expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)


class SkinTestGateView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        return Response(facade.check_skin_test_gate(
            order_id=data.get("order_id"), plan_id=data.get("plan_id"),
            patient_id=data.get("patient_id"), drug_code=data.get("drug_code"),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)


class OverrideApprovalCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        reject_fields(data, OVERRIDE_FORBIDDEN_FIELDS, code="OVERRIDE_INPUT_INVALID_400", status=400)
        result = facade.issue_override_approval(
            data.get("patient_id"), data.get("encounter_id"), data.get("order_id"),
            data.get("plan_id"), data.get("override_type"), data.get("reason_code"),
            data.get("requester_id"), reason_text=data.get("reason_text", ""),
            ttl_seconds=data.get("ttl_seconds"), password=reauth_password(request, data),
            session_id=session_id(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)

    def get(self, request):
        actor = require_user(request)
        data = query_merged(request)
        return Response(facade.list_override_approvals(
            order_id=data.get("order_id"), plan_id=data.get("plan_id"), actor=actor,
        ), status=200)


class OverrideApprovalDetailView(APIView):
    def get(self, request, approval_no):
        actor = require_user(request)
        return Response(facade.get_override_approval(approval_no, actor=actor), status=200)


class RevokeOverrideApprovalView(APIView):
    def post(self, request, approval_no):
        actor = require_user(request)
        data = body(request)
        return Response(facade.revoke_override_approval(
            approval_no, expected_version=if_match(request, data), reason=data.get("reason", ""),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)


class ExecuteAdministrationView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        reject_fields(data, REALTIME_ADMIN_FORBIDDEN)
        result = facade.execute_medication_administration(
            data.get("plan_id"), order_id=data.get("order_id") or None,
            admin_seq=data.get("admin_seq", 1), patient_id=data.get("patient_id") or None,
            patient_no=data.get("patient_no"), batch_no=data.get("batch_no"),
            dose_given=data.get("dose_given"), route=data.get("route"),
            indication_code=data.get("indication_code"), approval_no=data.get("approval_no"),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)


class RetrospectiveAdministrationView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.record_retrospective_administration(
            data.get("plan_id"), order_id=data.get("order_id") or None,
            admin_seq=data.get("admin_seq", 1), patient_no=data.get("patient_no"),
            batch_no=data.get("batch_no"), dose_given=data.get("dose_given"),
            route=data.get("route"), occurred_at=data.get("occurred_at"),
            reason_code=data.get("reason_code", ""), evidence_ref=data.get("evidence_ref", ""),
            reviewer_a_id=data.get("reviewer_a_id"), reviewer_b_id=data.get("reviewer_b_id"),
            reviewer_a_password=data.get("reviewer_a_password"),
            reviewer_b_password=data.get("reviewer_b_password"),
            indication_code=data.get("indication_code"), approval_no=data.get("approval_no"),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)


class AdministrationDetailView(APIView):
    def get(self, request, mar_id):
        actor = require_user(request)
        return Response(facade.get_mar(mar_id, actor=actor), status=200)


class AdministrationCollectionView(APIView):
    def get(self, request, order_id=None):
        actor = require_user(request)
        data = query_merged(request)
        return Response(facade.list_mars(
            order_id=order_id or data.get("order_id"), plan_id=data.get("plan_id"), actor=actor,
        ), status=200)
