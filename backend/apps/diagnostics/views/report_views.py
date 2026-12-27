"""检验/影像报告 REST 视图：草稿、核验、发布、修订与详情。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, if_match, int_param, merged_params, require_user


class _ReportCollectionMixin:
    report_type = "lab"

    def _list(self, request, actor, params):
        kind = "lab_report" if self.report_type == "lab" else "imaging_report"
        result = facade.list_objects(
            actor, resource_type=kind, patient_id=params.get("patient_id"),
            encounter_id=params.get("encounter_id"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
            status=params.get("status"),
            limit=int_param(params.get("limit"), 50, field="limit"),
            offset=int_param(params.get("offset"), 0, field="offset"),
        )
        return Response(result, status=200)


class LabReportCollectionView(_ReportCollectionMixin, APIView):
    report_type = "lab"

    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.create_lab_report(
            data.get("specimen_id"), data.get("result_json") or data.get("content_json") or {},
            actor=actor, idempotency_key=idem_key(request, data),
            late_after_stop=bool(data.get("late_after_stop", False)),
            rule_version=str(data.get("rule_version") or ""),
        )
        return Response(result, status=201)

    def get(self, request):
        actor = require_user(request)
        return self._list(request, actor, merged_params(request))


class LabReportDetailView(APIView):
    def get(self, request, report_id):
        actor = require_user(request)
        params = merged_params(request)
        return Response(facade.get_detail(
            actor, "lab_report", report_id, patient_id=params.get("patient_id"),
            encounter_id=params.get("encounter_id"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
        ), status=200)


class LabReportActionView(APIView):
    def post(self, request, report_id, action):
        actor = require_user(request)
        data = body(request)
        key = idem_key(request, data)
        version = if_match(request, data)
        if action == "verify":
            result = facade.verify_lab_report(
                report_id, expected_version=version, opinion=data.get("opinion", ""),
                actor=actor, idempotency_key=key,
            )
        elif action == "release":
            result = facade.release_lab_report(
                report_id, expected_version=version, actor=actor, idempotency_key=key,
            )
        elif action == "amend":
            result = facade.amend_lab_report(
                report_id, result_json=data.get("result_json") if "result_json" in data else data.get("content_json"),
                change_reason=data.get("change_reason") or data.get("reason") or "",
                actor=actor, idempotency_key=key,
            )
            return Response(result, status=201)
        else:
            from dawn_his.exceptions import DomainError

            raise DomainError("NOT_FOUND_404", "未知报告操作", 404)
        return Response(result, status=200)


class ImagingReportCollectionView(_ReportCollectionMixin, APIView):
    report_type = "imaging"

    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.create_imaging_report(
            data.get("order_id"), data.get("accession_no"),
            data.get("report_json") or data.get("content_json") or {},
            actor=actor, idempotency_key=idem_key(request, data),
            late_after_stop=bool(data.get("late_after_stop", False)),
            rule_version=str(data.get("rule_version") or ""),
        )
        return Response(result, status=201)

    def get(self, request):
        actor = require_user(request)
        return self._list(request, actor, merged_params(request))


class ImagingReportDetailView(APIView):
    def get(self, request, report_id):
        actor = require_user(request)
        params = merged_params(request)
        return Response(facade.get_detail(
            actor, "imaging_report", report_id, patient_id=params.get("patient_id"),
            encounter_id=params.get("encounter_id"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
        ), status=200)


class ImagingReportActionView(APIView):
    def post(self, request, report_id, action):
        actor = require_user(request)
        data = body(request)
        key = idem_key(request, data)
        version = if_match(request, data)
        if action == "verify":
            result = facade.verify_imaging_report(
                report_id, expected_version=version, opinion=data.get("opinion", ""),
                actor=actor, idempotency_key=key,
            )
        elif action == "release":
            result = facade.release_imaging_report(
                report_id, expected_version=version, actor=actor, idempotency_key=key,
            )
        elif action == "amend":
            result = facade.amend_imaging_report(
                report_id, report_json=data.get("report_json") if "report_json" in data else data.get("content_json"),
                change_reason=data.get("change_reason") or data.get("reason") or "",
                actor=actor, idempotency_key=key,
            )
            return Response(result, status=201)
        else:
            from dawn_his.exceptions import DomainError

            raise DomainError("NOT_FOUND_404", "未知报告操作", 404)
        return Response(result, status=200)
