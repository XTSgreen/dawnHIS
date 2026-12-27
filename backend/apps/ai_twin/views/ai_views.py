"""模块 08 AI 插槽、护栏与熔断 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from dawn_his.exceptions import DomainError
from .. import facade
from ..models import AIPluginSlot, AIInvocationLog
from ..services.common import require_permission
from ..services.guardrails import post_check, pre_check
from ..services.guardrails_context import check_context
from .common import body, idem_key, int_param, merged_params, optional_int, require_user


def _slot_or_404(slot_key, slot_version=None):
    qs = AIPluginSlot.objects.filter(slot_key=slot_key)
    if slot_version is not None:
        slot = qs.filter(slot_version=int(slot_version)).first()
    else:
        slot = qs.filter(enabled=True).order_by("-slot_version").first() or qs.order_by(
            "-slot_version"
        ).first()
    if slot is None:
        raise DomainError("AI_SLOT_NOT_FOUND", "AI 插槽不存在", 404)
    return slot


def _context_view(decision):
    result = dict(decision)
    ctx = result.pop("context", None)
    if isinstance(ctx, facade.GuardrailContextSnapshot):
        result["context"] = ctx.to_dict()
    else:
        result["context"] = ctx
    return facade.jsonable(result)


class SlotCollectionView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        return Response(facade.list_slots(actor, slot_key=params.get("slot_key")), status=200)

    def post(self, request):
        actor = require_user(request)
        return Response(facade.register_slot(actor, body(request)), status=201)


class SlotDetailView(APIView):
    def get(self, request, slot_key):
        actor = require_user(request)
        params = merged_params(request)
        return Response(
            facade.get_slot(actor, slot_key, optional_int(params.get("slot_version"),
                                                         field="slot_version")),
            status=200,
        )


class SlotActionView(APIView):
    def post(self, request, slot_key, action):
        actor = require_user(request)
        data = body(request)
        slot_version = optional_int(data.get("slot_version"), field="slot_version")
        if action == "enable":
            result = facade.set_slot_enabled(actor, slot_key, True, slot_version=slot_version)
        elif action == "disable":
            result = facade.set_slot_enabled(actor, slot_key, False, slot_version=slot_version)
        else:
            raise DomainError("NOT_FOUND_404", "未知插槽操作", 404)
        return Response(result, status=200)


class InvocationCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        key = idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        result = facade.invoke_slot(actor, data)
        return Response(result, status=200 if result.get("replayed") else 201)

    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        return Response(
            facade.list_invocations(actor, slot_key=params.get("slot_key"),
                                    status=params.get("status")),
            status=200,
        )


class InvocationDetailView(APIView):
    def get(self, request, invocation_id):
        actor = require_user(request)
        return Response(facade.get_invocation(actor, invocation_id), status=200)


class InvocationConfirmView(APIView):
    def post(self, request, invocation_id):
        actor = require_user(request)
        data = body(request)
        result = facade.confirm_human(
            actor, invocation_id, decision=data.get("decision", "ACCEPT"),
            reason=data.get("reason", ""),
        )
        return Response(result, status=200)


class InvocationEvaluateView(APIView):
    def post(self, request, invocation_id):
        actor = require_user(request)
        data = body(request)
        slot_key = str(data.get("slot_key") or "")
        if not slot_key:
            log = AIInvocationLog.objects.filter(pk=invocation_id).first() if _is_uuid(invocation_id) else None
            if log is not None:
                slot_key = log.slot_key
        result = facade.evaluate(
            actor, slot_key, invocation_id,
            human_decision=data.get("human_decision"),
            final_outcome=data.get("final_outcome"),
        )
        return Response(result, status=200)


def _is_uuid(value):
    from uuid import UUID
    try:
        UUID(str(value))
        return True
    except (TypeError, ValueError):
        return False


class GuardrailPreCheckView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        slot = _slot_or_404(
            str(data.get("slot_key") or ""),
            optional_int(data.get("slot_version"), field="slot_version"),
        )
        decision = pre_check(
            slot, actor, data.get("payload") or {}, data.get("context"),
            purpose=str(data.get("purpose") or ""),
            subject_ref=str(data.get("subject_ref") or ""),
            encounter_ref=data.get("encounter_ref"),
        )
        return Response(_context_view(decision), status=200)


class GuardrailPostCheckView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        slot = _slot_or_404(
            str(data.get("slot_key") or ""),
            optional_int(data.get("slot_version"), field="slot_version"),
        )
        structured = data.get("structured")
        if not isinstance(structured, dict):
            structured = {
                "output": data.get("output"),
                "evidence": data.get("evidence") or [],
                "confidence": data.get("confidence", 0),
            }
        decision = post_check(
            slot, structured, data.get("payload") or {}, data.get("context"),
        )
        return Response(_context_view(decision), status=200)


class GuardrailContextView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        slot = _slot_or_404(
            str(data.get("slot_key") or ""),
            optional_int(data.get("slot_version"), field="slot_version"),
        )
        codes: list[str] = []
        ctx = check_context(slot, data.get("payload") or {}, data.get("context"), codes)
        return Response({
            "ok": not codes, "rule_codes": codes,
            "context_digest": ctx.digest if ctx is not None else None,
            "context_valid": bool(ctx is not None and ctx.valid),
        }, status=200)


class CircuitDetailView(APIView):
    def get(self, request, slot_key):
        actor = require_user(request)
        require_permission(actor, "ai.slot.read")
        return Response(facade.circuit_get(slot_key), status=200)


class CircuitSignalView(APIView):
    def post(self, request, slot_key):
        actor = require_user(request)
        require_permission(actor, "ai.circuit.operate")
        data = body(request)
        result = facade.record_signal(
            slot_key, str(data.get("signal_type") or ""), actor=actor,
            reason=str(data.get("reason") or ""), immediate=bool(data.get("immediate", False)),
            value=data.get("value"),
        )
        return Response(result, status=200)


class CircuitProbeView(APIView):
    def post(self, request, slot_key):
        actor = require_user(request)
        require_permission(actor, "ai.circuit.operate")
        data = body(request)
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else None
        return Response(facade.run_probe(slot_key, actor=actor, payload=payload), status=200)


class CircuitProbeCompleteView(APIView):
    def post(self, request, slot_key):
        require_user(request)
        require_permission(require_user(request), "ai.circuit.operate")
        raise DomainError(
            "CIRCUIT_MANUAL_PROBE_FORBIDDEN",
            "探针健康结果仅可由服务端真实模型探针与护栏校验产生",
            409,
        )


class CircuitRecoverView(APIView):
    def post(self, request, slot_key):
        actor = require_user(request)
        data = body(request)
        result = facade.recover(
            slot_key, actor, approved=bool(data.get("approved", False)),
            expected_version=optional_int(data.get("expected_version"),
                                          field="expected_version"),
            approval_token=str(data.get("approval_token") or ""),
        )
        return Response(result, status=200)


__all__ = [
    "CircuitDetailView", "CircuitProbeCompleteView", "CircuitProbeView",
    "CircuitRecoverView", "CircuitSignalView", "GuardrailContextView",
    "GuardrailPostCheckView", "GuardrailPreCheckView", "InvocationCollectionView",
    "InvocationConfirmView", "InvocationDetailView", "InvocationEvaluateView",
    "SlotActionView", "SlotCollectionView", "SlotDetailView",
]
