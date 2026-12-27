"""外部 LIS/PACS 入站、发送方登记与停嘱传播 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, merged_params, require_user


class ExternalSenderCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.register_external_sender(
            data.get("sender_code"), data.get("sender_type"),
            shared_secret=data.get("shared_secret") or data.get("secret"),
            certificate_fingerprint=data.get("certificate_fingerprint", ""),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)

    def get(self, request):
        from .. import facade as f

        require_user(request)
        params = merged_params(request)
        if params.get("sender_code"):
            row = f.get_sender(params["sender_code"])
            if row is None:
                from dawn_his.exceptions import DomainError

                raise DomainError("EXT_SENDER_UNKNOWN", "未登记发送方", 403)
            return Response(row, status=200)
        return Response({"count": 0, "items": []}, status=200)


class _IngestBase(APIView):
    channel = None

    def post(self, request):
        data = body(request)
        result = facade.ingest_external_message(data)
        status = int(result.get("http_status", 200))
        return Response(result, status=status)


class ExternalIngestView(_IngestBase):
    pass


class LisIngestView(_IngestBase):
    channel = "LIS"

    def post(self, request):
        data = body(request)
        data = {**data, "channel": self.channel}
        result = facade.ingest_external_message(data)
        return Response(result, status=int(result.get("http_status", 200)))


class PacsIngestView(LisIngestView):
    channel = "PACS"


class StopPropagationView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.propagate_stop(
            data.get("order_id"), data.get("stop_version"),
            channels=data.get("channels") if data.get("channels") is not None else data.get("channel"),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)

    def get(self, request):
        require_user(request)
        params = merged_params(request)
        return Response(facade.list_stop_propagations(
            order_id=params.get("order_id"), status=params.get("status"),
            channel=params.get("channel"),
        ), status=200)


class StopReceiptView(APIView):
    def post(self, request, stop_id=None):
        actor = require_user(request)
        data = body(request)
        result = facade.record_stop_receipt(
            stop_id, order_id=data.get("order_id"), channel=data.get("channel"),
            stop_version=data.get("stop_version"), status=data.get("status") or "ACKED",
            ack_no=data.get("ack_no"), acked_at=data.get("acked_at"), actor=actor,
        )
        return Response(result, status=200)


class StopFailureView(APIView):
    def post(self, request, stop_id=None):
        actor = require_user(request)
        data = body(request)
        result = facade.record_stop_failure(
            stop_id, order_id=data.get("order_id"), channel=data.get("channel"),
            stop_version=data.get("stop_version"),
            error_text=str(data.get("error") or data.get("error_text") or ""),
            timeout=bool(data.get("timeout", True)),
            status_code=data.get("status_code"), actor=actor,
        )
        return Response(result, status=200)
