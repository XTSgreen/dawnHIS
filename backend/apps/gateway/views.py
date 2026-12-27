"""API 组合根 HTTP 视图（/api/v3/gateway/）。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from .services.ai_orchestrator import (
    build_research_cohort_nl,
    invoke_ai_with_context,
)
from .services.dispense_orchestrator import dispense_with_billing_gate
from .services.outbox_projector import (
    process_outbox_once,
    run_scheduled_housekeeping,
)
from .services.patient_context import build_patient_context
from .services.plugin_orchestrator import apply_plugin_draft, run_plugin_with_context
from .services.summary import workstation_summary


def _require_user(request):
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        raise DomainError("AUTH_REQUIRED", "需要有效员工身份", 401)
    return user


def _body(request) -> dict:
    data = getattr(request, "data", None)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise DomainError("INVALID_REQUEST_422", "请求体必须为 JSON object", 422)
    return data


def _idem_key(request, data: dict) -> str:
    return str(
        request.headers.get("Idempotency-Key")
        or data.get("idempotency_key")
        or ""
    ).strip()


class DispenseWithBillingGateView(APIView):
    def post(self, request):
        actor = _require_user(request)
        data = _body(request)
        order_id = data.get("order_id") or data.get("orderId")
        if not order_id:
            raise DomainError("INVALID_REQUEST_422", "缺少 order_id", 422)
        key = _idem_key(request, data)
        result = dispense_with_billing_gate(
            actor,
            order_id,
            warehouse_id=data.get("warehouse_id") or data.get("warehouse"),
            idempotency_key=key,
            qty=data.get("qty") if data.get("qty") is not None else data.get("quantity"),
            drug_lines=data.get("drug_lines") if data.get("drug_lines") is not None else data.get("lines"),
            lines=data.get("lines"),
            encounter_id=data.get("encounter_id"),
            partial=bool(data.get("partial")) or str(data.get("mode") or "").upper() == "PARTIAL",
            allow_partial=bool(data.get("allow_partial", True)),
            reason=str(data.get("reason") or ""),
        )
        return Response(result, status=201)


class OrderDispenseWithBillingGateView(APIView):
    """接管 orders-med 旧直连发药路径，强制统一走资金闸门事务编排。"""

    partial = False

    def post(self, request, order_id):
        actor = _require_user(request)
        data = _body(request)
        result = dispense_with_billing_gate(
            actor, order_id,
            warehouse_id=data.get("warehouse_id") or data.get("warehouse"),
            idempotency_key=_idem_key(request, data),
            qty=data.get("qty") if data.get("qty") is not None else data.get("quantity"),
            drug_lines=data.get("drug_lines") if data.get("drug_lines") is not None else data.get("lines"),
            lines=data.get("lines"), encounter_id=data.get("encounter_id"),
            partial=bool(self.partial),
            allow_partial=bool(data.get("allow_partial", True)),
            reason=str(data.get("reason") or ""),
        )
        return Response(result, status=201)


class OrderPartialDispenseWithBillingGateView(OrderDispenseWithBillingGateView):
    partial = True


class AiInvokeView(APIView):
    def post(self, request):
        actor = _require_user(request)
        data = _body(request)
        key = _idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        result = invoke_ai_with_context(actor, data)
        status = 200 if result.get("replayed") else 201
        return Response(result, status=status)


class ResearchNlCohortView(APIView):
    def post(self, request):
        actor = _require_user(request)
        data = _body(request)
        key = _idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        result = build_research_cohort_nl(actor, data)
        return Response(result, status=201)


class WorkstationSummaryView(APIView):
    def get(self, request):
        actor = _require_user(request)
        return Response(workstation_summary(actor), status=200)


class PatientContextView(APIView):
    def get(self, request):
        actor = _require_user(request)
        params = request.query_params
        result = build_patient_context(
            actor,
            encounter_id=params.get("encounter_id") or None,
            patient_id=params.get("patient_id") or None,
        )
        return Response(result, status=200)


class GatewayPluginRunView(APIView):
    def post(self, request, plugin_id):
        actor = _require_user(request)
        result = run_plugin_with_context(actor, plugin_id, _body(request))
        return Response(result, status=200)


class GatewayPluginApplyDraftView(APIView):
    def post(self, request, plugin_id):
        actor = _require_user(request)
        data = dict(_body(request))
        key = _idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        result = apply_plugin_draft(actor, plugin_id, data)
        return Response(result, status=201)


class WorkerTickView(APIView):
    def post(self, request):
        actor = _require_user(request)
        kernel.require_roles(actor, {"sys_admin", "ops_director"})
        data = _body(request)
        limit = data.get("limit", 100)
        outbox = process_outbox_once(limit=limit)
        housekeeping = run_scheduled_housekeeping()
        return Response(
            {
                "status": "ok",
                "outbox": outbox,
                "housekeeping": housekeeping,
                "processed": outbox.get("processed", 0),
                "published": outbox.get("published", 0),
            },
            status=200,
        )


__all__ = [
    "AiInvokeView", "DispenseWithBillingGateView", "GatewayPluginApplyDraftView",
    "GatewayPluginRunView", "OrderDispenseWithBillingGateView",
    "OrderPartialDispenseWithBillingGateView", "PatientContextView",
    "ResearchNlCohortView", "WorkerTickView", "WorkstationSummaryView",
]
