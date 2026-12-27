"""收费员班次封账、迟到归属、调整与不可变日结 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, int_param, merged_params, require_user


class ShiftOpenView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        key = idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        data["actor"] = actor
        result = facade.open_shift(data)
        return Response(result, status=200 if result.get("replayed") else 201)


class ShiftCloseView(APIView):
    def post(self, request, shift_id):
        actor = require_user(request)
        data = dict(body(request))
        data["shift_id"] = shift_id
        key = idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        data["actor"] = actor
        result = facade.close_shift(data)
        return Response(result, status=200 if result.get("replayed") else 200)


class ShiftReconcileView(APIView):
    def post(self, request, shift_id):
        actor = require_user(request)
        data = dict(body(request))
        data["shift_id"] = shift_id
        data["actor"] = actor
        return Response(facade.reconcile_shift(data), status=200)


class LateAttributionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        key = idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        data["actor"] = actor
        result = facade.attribute_late(data)
        return Response(result, status=200 if result.get("replayed") else 201)


class ShiftAdjustmentView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        key = idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        data["actor"] = actor
        result = facade.adjust_shift(data)
        return Response(result, status=200 if result.get("replayed") else 201)


class DailyCloseCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        key = idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        data["actor"] = actor
        result = facade.seal_daily_close(
            data, institution_id=data.get("institution_id") or "DEFAULT",
        )
        return Response(result, status=200 if result.get("replayed") else 201)

    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        if params.get("business_date"):
            return Response(
                facade.get_daily_close(params.get("business_date"), actor=actor),
                status=200,
            )
        return Response(facade.list_daily_closes(
            limit=int_param(params.get("limit"), 100, field="limit"), actor=actor,
        ), status=200)


class DailyCloseDetailView(APIView):
    def get(self, request, business_date):
        actor = require_user(request)
        return Response(facade.get_daily_close(business_date, actor=actor), status=200)
