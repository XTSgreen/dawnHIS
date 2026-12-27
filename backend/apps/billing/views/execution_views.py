"""医嘱执行确认证据核验 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, require_user


class ExecutionVerifyView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        result = facade.verify_order_execution_evidence(
            data.get("order_id"), execution_type=data.get("execution_type") or "MEDICATION",
            specimen_id=data.get("specimen_id"), plan_id=data.get("plan_id"),
            action=data.get("action") or "EXECUTE", actor=actor,
            idempotency_key=idem_key(request, data),
            require_funding=bool(data.get("require_funding", False)),
            drug_lines=data.get("drug_lines") or data.get("lines"),
        )
        return Response(result, status=200 if result.get("replayed") else 201)


class ExecutionConfirmView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        result = facade.confirm_execution(
            data.get("order_id"), plan_id=data.get("plan_id"),
            action=data.get("action") or "EXECUTE", actor=actor,
            idempotency_key=idem_key(request, data),
            execution_type=data.get("execution_type") or "MEDICATION",
            specimen_id=data.get("specimen_id"),
            require_funding=bool(data.get("require_funding", False)),
            drug_lines=data.get("drug_lines") or data.get("lines"),
        )
        return Response(result, status=200 if result.get("replayed") else 201)


class SpecimenCheckView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        return Response(facade.assert_specimen_not_rejected(
            data.get("order_id"), specimen_id=data.get("specimen_id"),
            barcode=data.get("barcode"), actor=actor,
        ), status=200)
