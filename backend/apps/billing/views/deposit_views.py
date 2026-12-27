"""预交金账户、流水、防透支与渠道通知 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, merged_params, require_user


class DepositCreditView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        key = idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        data["actor"] = actor
        result = facade.credit(data)
        return Response(result, status=200 if result.get("replayed") else 201)


class DepositDebitView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        key = idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        data["actor"] = actor
        result = facade.debit(data)
        return Response(result, status=200 if result.get("replayed") else 201)


class DepositAdjustView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        key = idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        data["actor"] = actor
        result = facade.adjust(data)
        return Response(result, status=200 if result.get("replayed") else 201)


class DepositBalanceView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        return Response(facade.balance(
            params.get("account_id"), patient_id=params.get("patient_id"),
            encounter_id=params.get("encounter_id"), actor=actor,
        ), status=200)


class DepositNotifyView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        data["actor"] = actor
        return Response(facade.handle_channel_notify(data), status=200)
