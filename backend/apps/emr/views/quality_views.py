"""质控扫描/整改/复议与院感筛查/确认 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, if_match, query_merged, reauth_password, require_user


class ScanDefectsView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.scan_emr_defects(
            encounter_id=data.get("encounter_id"), encounter_ids=data.get("encounter_ids"),
            department_code=data.get("department_code"), start=data.get("start"),
            end=data.get("end"), rule_package=data.get("rule_package"),
            rule_version=data.get("rule_version", "RULE_ONLY:v1"),
            source=data.get("source", "MANUAL"), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class DefectCollectionView(APIView):
    def get(self, request):
        actor = require_user(request)
        data = query_merged(request)
        result = facade.list_defects(
            encounter_id=data.get("encounter_id"), status=data.get("status"), actor=actor,
        )
        return Response(result, status=200)


class DefectRectifyView(APIView):
    def post(self, request, defect_id):
        actor = require_user(request)
        data = body(request)
        result = facade.rectify_defect(
            defect_id, evidence_refs=data.get("evidence_refs"), evidence=data.get("evidence"),
            note_text=data.get("note_text"),
            summary=data.get("summary") or data.get("rectification_note", ""),
            expected_version=if_match(request, data), reviewer_id=data.get("reviewer_id"),
            action=data.get("action", "RECTIFY"), close=data.get("close"), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class DefectAppealView(APIView):
    def post(self, request, defect_id):
        actor = require_user(request)
        data = body(request)
        result = facade.appeal_defect(
            defect_id, reason=data.get("reason", ""),
            evidence_refs=data.get("evidence_refs"), evidence=data.get("evidence"),
            expected_version=if_match(request, data), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class ScreenInfectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.screen_infection(
            encounter_id=data.get("encounter_id"), encounter_ids=data.get("encounter_ids"),
            department_code=data.get("department_code"), since=data.get("since"),
            rule_version=data.get("rule_version", "RULE_ONLY:v1"),
            source=data.get("source", "MANUAL"), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class ConfirmInfectionView(APIView):
    def post(self, request, alert_id):
        actor = require_user(request)
        data = body(request)
        result = facade.confirm_infection_report(
            alert_id, content_json=data.get("content_json") if "content_json" in data else data.get("content"),
            report_content=data.get("report_content"), report_type=data.get("report_type", "INFECTION"),
            expected_version=if_match(request, data), password=reauth_password(request, data),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class DismissInfectionView(APIView):
    def post(self, request, alert_id):
        actor = require_user(request)
        data = body(request)
        result = facade.dismiss_infection_alert(
            alert_id, reason=data.get("reason", ""), expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)
