"""统一临床对象访问与 FHIR REST 入口（与 FHIR 共用 ScopeGuard）。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, int_param, merged_params, require_user


def _metric_codes(params):
    raw = params.get("metric_codes")
    if isinstance(raw, list):
        return raw
    if raw:
        return [item.strip() for item in str(raw).split(",") if item.strip()]
    return None


class ObjectCollectionView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        result = facade.list_objects(
            actor, resource_type=params.get("resource_type") or params.get("object_type") or "object",
            patient_id=params.get("patient_id"), encounter_id=params.get("encounter_id"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
            status=params.get("status"), barcode=params.get("barcode"),
            limit=int_param(params.get("limit"), 50, field="limit"),
            offset=int_param(params.get("offset"), 0, field="offset"),
        )
        return Response(result, status=200)


class ObjectDetailView(APIView):
    def get(self, request, resource_type, object_id):
        actor = require_user(request)
        params = merged_params(request)
        result = facade.get_detail(
            actor, resource_type, object_id,
            patient_id=params.get("patient_id"), encounter_id=params.get("encounter_id"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
        )
        return Response(result, status=200)


class TrendView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        result = facade.get_trend(
            actor, patient_id=params.get("patient_id"),
            encounter_id=params.get("encounter_id"),
            metric_code=params.get("metric_code"),
            metric_codes=_metric_codes(params),
            start=params.get("start"), end=params.get("end"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
        )
        return Response(result, status=200)


class EncounterLabTrendsView(APIView):
    def get(self, request, encounter_id):
        actor = require_user(request)
        params = merged_params(request)
        result = facade.get_encounter_lab_trends(
            actor, str(encounter_id),
            codes=params.get("codes") or None,
            window_hours=int_param(
                params.get("window_hours"), 168, field="window_hours",
            ),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
        )
        return Response(result, status=200)


class DispatchCollectionView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        result = facade.list_dispatch(
            actor, order_no=params.get("order_no"), status=params.get("status"),
            patient_id=params.get("patient_id"), encounter_id=params.get("encounter_id"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
            limit=int_param(params.get("limit"), 50, field="limit"),
            offset=int_param(params.get("offset"), 0, field="offset"),
        )
        return Response(result, status=200)


class FhirResourceView(APIView):
    def get(self, request, resource_type):
        actor = require_user(request)
        params = merged_params(request)
        resource_id = params.get("_id") or params.get("id") or params.get("resource_id")
        result = facade.fhir_read(
            actor, resource_type, resource_id,
            patient_id=params.get("patient_id"), encounter_id=params.get("encounter_id"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
            search_params=params,
            limit=int_param(params.get("limit"), 50, field="limit"),
            offset=int_param(params.get("offset"), 0, field="offset"),
        )
        return Response(result, status=200)

    def post(self, request, resource_type):
        actor = require_user(request)
        data = body(request)
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else (
            data.get("resource") if isinstance(data.get("resource"), dict) else data
        )
        result = facade.fhir_write(
            actor, resource_type, data.get("operation") or data.get("op"), payload,
            resource_id=data.get("resource_id") or data.get("id"),
            patient_id=data.get("patient_id"), encounter_id=data.get("encounter_id"),
            tenant_id=data.get("tenant_id") or "default",
            purpose=data.get("purpose") or "CLINICAL",
            idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class FhirDetailView(APIView):
    def get(self, request, resource_type, resource_id):
        actor = require_user(request)
        params = merged_params(request)
        result = facade.fhir_read(
            actor, resource_type, resource_id,
            patient_id=params.get("patient_id"), encounter_id=params.get("encounter_id"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
        )
        return Response(result, status=200)


class FhirWriteView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else (
            data.get("resource") if isinstance(data.get("resource"), dict) else data
        )
        result = facade.fhir_write(
            actor, data.get("resource_type"), data.get("operation") or data.get("op"),
            payload, resource_id=data.get("resource_id") or data.get("id"),
            patient_id=data.get("patient_id"), encounter_id=data.get("encounter_id"),
            tenant_id=data.get("tenant_id") or "default",
            purpose=data.get("purpose") or "CLINICAL",
            idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class AccessEvaluateView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        decision = facade.evaluate_clinical_object_access(
            actor, data.get("resource_type") or data.get("object_type"), data.get("action") or "READ",
            patient_id=data.get("patient_id"), encounter_id=data.get("encounter_id"),
            object_id=data.get("object_id"), object_type=data.get("object_type"),
            purpose=data.get("purpose") or "CLINICAL",
            tenant_id=data.get("tenant_id") or "default",
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        return Response(decision.to_dict(), status=200)
