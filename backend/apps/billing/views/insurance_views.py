"""医保资格、单向结算、回调与对账 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, int_param, merged_params, require_user


class EligibilityView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        data["actor"] = actor
        return Response(facade.validate_eligibility(data), status=200)


class SettlementCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        data["actor"] = actor
        if data.get("draft") or data.get("status") == "DRAFT":
            result = facade.create_draft(data)
            return Response(result, status=201)
        return Response(facade.submit_settlement(data), status=201)

    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        if not params.get("encounter_id") and getattr(actor, "role", "") not in (
            {"front_desk", "sys_admin", "ops_director", "sec_auditor"}
        ):
            from dawn_his.exceptions import DomainError
            raise DomainError("BILL_SCOPE_DENIED", "无权查看全院结算列表", 403)
        return Response(facade.list_settlements(
            encounter_id=params.get("encounter_id"), actor=actor,
            limit=int_param(params.get("limit"), 100, field="limit"),
        ), status=200)


class SettlementDetailView(APIView):
    def get(self, request, settle_no):
        actor = require_user(request)
        return Response(facade.get_settlement(settle_no, actor=actor), status=200)


class SettlementActionView(APIView):
    def post(self, request, settle_no, action):
        actor = require_user(request)
        data = dict(body(request))
        data["settle_no"] = settle_no
        data["actor"] = actor
        if action == "callback":
            result = facade.handle_callback(data)
        elif action in ("reconcile", "reconcile-close"):
            result = facade.reconcile_settlement(data)
        else:
            from dawn_his.exceptions import DomainError
            raise DomainError("NOT_FOUND_404", "未知结算操作", 404)
        return Response(result, status=200)
