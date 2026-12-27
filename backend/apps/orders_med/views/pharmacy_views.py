"""发药单与精确批次退药 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, if_match, query_merged, require_user


class DispenseDetailView(APIView):
    def get(self, request, dispense_id):
        actor = require_user(request)
        return Response(facade.get_dispense(dispense_id, actor=actor), status=200)


class OrderDispensesView(APIView):
    def get(self, request, order_id):
        actor = require_user(request)
        return Response(facade.list_dispenses(order_id, actor=actor), status=200)


class ReturnCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.request_dispense_return(
            data.get("dispense_line_id"),
            requested_qty=data.get("requested_qty")
            if data.get("requested_qty") is not None else data.get("qty"),
            reason_code=data.get("reason_code", "PATIENT_REFUSED"),
            description=data.get("description", ""),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)

    def get(self, request):
        actor = require_user(request)
        data = query_merged(request)
        return Response(facade.list_returns(
            dispense_line_id=data.get("dispense_line_id"), actor=actor,
        ), status=200)


class ReturnDetailView(APIView):
    def get(self, request, return_id):
        actor = require_user(request)
        return Response(facade.get_return(return_id, actor=actor), status=200)


class ReceiveReturnView(APIView):
    def post(self, request, return_id):
        actor = require_user(request)
        data = body(request)
        result = facade.receive_return(
            return_id, received_qty=data.get("received_qty")
            if data.get("received_qty") is not None else data.get("qty"),
            quality_disposition=data.get("quality_disposition"),
            inspected_by=data.get("inspected_by"),
            expected_version=if_match(request, data),
            discrepancy_json=data.get("discrepancy_json"),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class RestockReturnView(APIView):
    def post(self, request, return_id):
        actor = require_user(request)
        data = body(request)
        result = facade.restock_return(
            return_id, target_disposition=data.get("target_disposition"),
            expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class CancelReturnView(APIView):
    def post(self, request, return_id):
        actor = require_user(request)
        data = body(request)
        result = facade.cancel_return(
            return_id, reason=data.get("reason", ""),
            expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)
