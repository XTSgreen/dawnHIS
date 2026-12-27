"""科研队列与双人脱敏导出 REST 视图（/api/v3/research/）。"""

from __future__ import annotations

from django.http import HttpResponse
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import actor_of, body, params, reauth_password


def _tenant(data, request):
    return data.get("tenant_id") or request.headers.get("X-Tenant-Id") or "default"


class CohortCollectionView(APIView):
    def get(self, request):
        actor = actor_of(request)
        data = params(request)
        result = facade.list_cohorts(
            actor=actor, tenant_id=_tenant(data, request) if data.get("tenant_id") else None,
            status=data.get("status"),
        )
        return Response(result, status=200)

    def post(self, request):
        actor = actor_of(request)
        data = body(request)
        result = facade.build_cohort(command=data, actor=actor,
                                     tenant_id=_tenant(data, request))
        return Response(result, status=201)


class CohortDetailView(APIView):
    def get(self, request, cohort_id):
        actor = actor_of(request)
        data = params(request)
        result = facade.get_cohort(
            cohort_id, actor=actor, tenant_id=data.get("tenant_id"),
            version_no=data.get("version_no"),
        )
        return Response(result, status=200)


class CohortActionView(APIView):
    def post(self, request, cohort_id, action):
        actor = actor_of(request)
        data = body(request)
        if action in ("activate", "activate-version"):
            result = facade.activate_cohort(
                cohort_id, version_no=data.get("version_no") or data.get("cohort_version"),
                actor=actor, tenant_id=data.get("tenant_id") or _tenant(data, request),
            )
        elif action in ("archive",):
            result = facade.archive_cohort(
                cohort_id, actor=actor, tenant_id=data.get("tenant_id") or _tenant(data, request),
            )
        else:
            from dawn_his.exceptions import DomainError
            raise DomainError("INVALID_REQUEST_422", "未知队列操作", 422)
        return Response(result, status=200)


class CohortPreviewView(APIView):
    def get(self, request, cohort_id=None):
        return self._preview(request, cohort_id)

    def post(self, request, cohort_id=None):
        return self._preview(request, cohort_id)

    def _preview(self, request, cohort_id):
        actor = actor_of(request)
        data = params(request)
        result = facade.preview_cohort(
            cohort_id or data.get("cohort_id"),
            cohort_version=data.get("cohort_version") or data.get("version_no"),
            grouping=data.get("grouping") or data.get("group_by"),
            actor=actor, tenant_id=_tenant(data, request),
            purpose=data.get("purpose") or "RESEARCH",
            threshold=data.get("threshold"),
            cohort_version_id=data.get("cohort_version_id"),
        )
        return Response(result, status=200)


class ExportCollectionView(APIView):
    def get(self, request):
        actor = actor_of(request)
        data = params(request)
        result = facade.list_exports(
            actor=actor, tenant_id=data.get("tenant_id"),
            status=data.get("status"), cohort_id=data.get("cohort_id"),
        )
        return Response(result, status=200)

    def post(self, request):
        actor = actor_of(request)
        data = body(request)
        result = facade.request_export(command=data, actor=actor,
                                       tenant_id=_tenant(data, request))
        return Response(result, status=201)


class ExportDetailView(APIView):
    def get(self, request, export_id):
        actor = actor_of(request)
        result = facade.get_export(export_id, actor=actor)
        return Response(result, status=200)


class ExportApproveView(APIView):
    def post(self, request, export_id):
        actor = actor_of(request)
        data = body(request)
        result = facade.approve_export(
            export_id, decision=data.get("decision") or data.get("action") or "APPROVE",
            reason=data.get("reason", ""), reauth_proof=data.get("reauth_proof") or data.get("reauth"),
            actor=actor, password=reauth_password(request, data),
            approver_role=data.get("approver_role"), approval_seq=data.get("approval_seq"),
            tenant_id=data.get("tenant_id"), reauth_at=data.get("reauth_at"),
        )
        return Response(result, status=200)


class ExportExecuteView(APIView):
    def post(self, request, export_id):
        actor = actor_of(request)
        data = body(request)
        result = facade.execute_export(
            export_id, token=data.get("token") or data.get("download_token"),
            actor=actor, policy_version=data.get("policy_version"),
            date_shift_days=data.get("date_shift_days"),
        )
        return Response(result, status=200)


class ExportDownloadView(APIView):
    def get(self, request, export_id):
        return self._download(request, export_id)

    def post(self, request, export_id):
        return self._download(request, export_id)

    def _download(self, request, export_id):
        actor = actor_of(request)
        data = params(request)
        token = (data.get("token") or data.get("download_token") or
                 request.headers.get("X-Export-Token") or request.headers.get("X-Download-Token"))
        result = facade.download_export(export_id, token=token, actor=actor,
                                        consumer_id=data.get("consumer_id"))
        if str(data.get("raw", "")).lower() in ("1", "true", "yes") or \
                request.headers.get("X-Raw-Download") == "1":
            response = HttpResponse(result.get("content") or b"",
                                    content_type=result.get("content_type") or "application/octet-stream")
            response["Content-Disposition"] = f'attachment; filename="{result.get("filename", "export")}"'
            response["X-Content-SHA256"] = result.get("sha256", "")
            return response
        content = result.get("content") or b""
        if isinstance(content, (bytes, bytearray)):
            content = bytes(content).decode("utf-8")
        payload = {**result, "content": content, "body": content}
        return Response(payload, status=200)


class ExportTokenView(APIView):
    def get(self, request, export_id):
        return self._issue(request, export_id)

    def post(self, request, export_id):
        return self._issue(request, export_id)

    def _issue(self, request, export_id):
        actor = actor_of(request)
        data = body(request) if getattr(request, "method", "GET") not in ("GET", "HEAD") else {}
        token = (data.get("token") or data.get("download_token") or
                 request.headers.get("X-Export-Token"))
        result = facade.issue_download_token(export_id, actor=actor, reuse_token=token)
        return Response(result, status=200)


class ExportPurgeView(APIView):
    def post(self, request, export_id=None):
        actor = actor_of(request)
        body(request)
        if export_id:
            result = facade.purge_export(export_id, actor=actor)
        else:
            result = facade.purge_expired_exports(actor=actor)
        return Response(result, status=200)
