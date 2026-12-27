"""药品批次召回闭环 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, if_match, query_merged, require_user


class RecallCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.create_drug_recall(
            drug_code=data.get("drug_code"), batch_no=data.get("batch_no"),
            batch_id=data.get("batch_id") or data.get("batch_uuid"),
            warehouse_id=data.get("warehouse_id") or data.get("warehouse_code"),
            recall_level=data.get("recall_level", "LEVEL_1"),
            reason_code=data.get("reason_code", "QUALITY_DEFECT"),
            source_ref=data.get("source_ref", ""),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)

    def get(self, request):
        actor = require_user(request)
        data = query_merged(request)
        return Response(facade.list_drug_recalls(
            batch_id=data.get("batch_id"), drug_code=data.get("drug_code"), actor=actor,
        ), status=200)


class RecallDetailView(APIView):
    def get(self, request, recall_id):
        actor = require_user(request)
        return Response(facade.get_drug_recall(recall_id, actor=actor), status=200)


class IssueRecallView(APIView):
    def post(self, request, recall_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.issue_drug_recall(
            recall_id, expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)


class DispatchRecallNoticeView(APIView):
    def post(self, request, recall_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.dispatch_recall_notice(
            recall_id, data.get("recipient_type"), data.get("recipient_ref"),
            channel=data.get("channel", "IN_APP"),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=201)


class AckRecallNoticeView(APIView):
    def post(self, request, notice_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.ack_recall_notice(
            notice_id, recipient_ref=data.get("recipient_ref"),
            receipt_status=data.get("receipt_status", data.get("action", "ACKED")),
            ack_token=data.get("ack_token"),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)


class ExecuteRecallReturnView(APIView):
    def post(self, request, recall_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.execute_recall_return(
            recall_id, data.get("dispense_line_id"), data.get("qty"),
            disposition=data.get("disposition", "QUARANTINE"),
            reason=data.get("reason", ""),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)


class RecallFeeAdjustmentView(APIView):
    def post(self, request, recall_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.request_recall_fee_adjustment(
            recall_id, data.get("requested_amount"), affected_refs=data.get("affected_refs"),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=201)


class AckRecallFeeAdjustmentView(APIView):
    def post(self, request, request_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.ack_recall_fee_adjustment(
            request_id, ack_ref=data.get("ack_ref", ""),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)


class CloseRecallView(APIView):
    def post(self, request, recall_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.close_drug_recall(
            recall_id, expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)
