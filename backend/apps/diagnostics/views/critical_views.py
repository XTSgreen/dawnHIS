"""危急值 REST 视图：识别、送达、确认、升级与闭环。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import (
    body, idem_key, if_match, int_param, merged_params, reauth_password, require_user,
)


class CriticalIdentifyView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.identify_critical_values(
            data.get("report_id"), version=data.get("version"),
            items=data.get("items") if data.get("items") is not None else data.get("trigger_items"),
            rule_version=data.get("rule_version") or "CRITICAL_RULES:v1",
            target_doctor_id=data.get("target_doctor_id"),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201 if result.get("count") else 200)


class CriticalCollectionView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        result = facade.list_objects(
            actor, resource_type="critical_value", patient_id=params.get("patient_id"),
            encounter_id=params.get("encounter_id"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
            status=params.get("status"),
            limit=int_param(params.get("limit"), 50, field="limit"),
            offset=int_param(params.get("offset"), 0, field="offset"),
        )
        return Response(result, status=200)


class CriticalDeliverView(APIView):
    def post(self, request, delivery_id):
        actor = require_user(request)
        data = body(request)
        result = facade.deliver_critical_value(
            delivery_id, target_doctor_id=data.get("target_doctor_id"),
            channel=data.get("channel") or "IN_APP", message=data.get("message", ""),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class CriticalAckView(APIView):
    def post(self, request, delivery_id):
        actor = require_user(request)
        data = body(request)
        password = reauth_password(request, data)
        result = facade.acknowledge_critical_value(
            delivery_id, actor=actor, password=password,
            credential_method=data.get("credential_method") or "PASSWORD_REAUTH",
            opinion=data.get("opinion") or data.get("clinical_opinion") or "",
            expected_version=if_match(request, data),
            evidence=data.get("evidence") if isinstance(data.get("evidence"), dict) else None,
            session_id=str(request.headers.get("X-Session-Id") or data.get("session_id") or ""),
            device_id=str(request.headers.get("X-Device-Id") or data.get("device_id") or ""),
            ip_address=str(request.META.get("REMOTE_ADDR") or ""),
            idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class CriticalEscalateView(APIView):
    def post(self, request, delivery_id):
        actor = require_user(request)
        data = body(request)
        result = facade.escalate_critical_value(
            delivery_id, level=data.get("level"), reason=data.get("reason", ""),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class CriticalCloseView(APIView):
    def post(self, request, delivery_id):
        actor = require_user(request)
        data = body(request)
        result = facade.close_critical_value(
            delivery_id, actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class CriticalOverdueView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.escalate_overdue_criticals(
            deadline_minutes=int_param(data.get("deadline_minutes"), 30, field="deadline_minutes"),
            now=data.get("now"), actor=actor,
        )
        return Response(result, status=200)
