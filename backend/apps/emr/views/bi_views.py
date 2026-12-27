"""院长 BI 只读聚合与异步导出 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, metrics_value, query_merged, require_user


class DirectorBIQueryView(APIView):
    def _run(self, request):
        actor = require_user(request)
        data = query_merged(request)
        result = facade.director_bi_query(
            metrics=metrics_value(data), start=data.get("start") or data.get("period_start"),
            end=data.get("end") or data.get("period_end"), org_key=data.get("org_key"),
            department_code=data.get("department_code"),
            granularity=data.get("granularity", "TOTAL"),
            k_threshold=data.get("k_threshold", 5), actor=actor,
            include_pii=str(data.get("include_pii", "")).lower() in ("1", "true", "yes"),
            patient_level=str(data.get("patient_level", "")).lower() in ("1", "true", "yes"),
        )
        return Response(result, status=200)

    def get(self, request):
        return self._run(request)

    def post(self, request):
        return self._run(request)


class BIExportView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.request_bi_export(
            metrics=metrics_value(data), start=data.get("start") or data.get("period_start"),
            end=data.get("end") or data.get("period_end"), org_key=data.get("org_key"),
            department_code=data.get("department_code"),
            granularity=data.get("granularity", "TOTAL"), format=data.get("format", "CSV"),
            reason=data.get("reason", ""),
            include_pii=bool(data.get("include_pii")),
            patient_level=bool(data.get("patient_level")),
            k_threshold=data.get("k_threshold", 5), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=202)


class BIExportJobDetailView(APIView):
    def get(self, request, job_id):
        actor = require_user(request)
        return Response(facade.get_bi_export_job(job_id, actor=actor), status=200)
