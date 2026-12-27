"""渠道退款与部分退幂等 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, int_param, merged_params, require_user


class RefundCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        key = idem_key(request, data)
        if key:
            data["refund_idempotency_key"] = key
        data["actor"] = actor
        result = facade.request_refund(data)
        return Response(result, status=200 if result.get("replayed") else 201)

    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        if not params.get("encounter_id") and getattr(actor, "role", "") not in (
            {"front_desk", "sys_admin", "ops_director", "sec_auditor"}
        ):
            from dawn_his.exceptions import DomainError
            raise DomainError("BILL_SCOPE_DENIED", "无权查看全院退款列表", 403)
        return Response(facade.list_refunds(
            charge_item_id=params.get("charge_item_id"),
            encounter_id=params.get("encounter_id"), actor=actor,
            limit=int_param(params.get("limit"), 100, field="limit"),
        ), status=200)


class RefundDetailView(APIView):
    def get(self, request, refund_id):
        actor = require_user(request)
        return Response(facade.get_refund(refund_id, actor=actor), status=200)


class RefundActionView(APIView):
    def post(self, request, refund_id, action):
        actor = require_user(request)
        data = dict(body(request))
        data["refund_id"] = refund_id
        data["actor"] = actor
        if action == "submit":
            result = facade.submit_refund(data)
        elif action in ("query", "reconcile"):
            result = facade.query_refund(data)
        elif action in ("freeze-release", "freeze_release", "release"):
            result = facade.freeze_release(data)
        else:
            from dawn_his.exceptions import DomainError
            raise DomainError("NOT_FOUND_404", "未知退款操作", 404)
        return Response(result, status=200)
