"""标本 REST 视图：申请、采集、交接、签收、拒收、重采、消耗、处置。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, if_match, int_param, merged_params, require_user


class SpecimenCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.apply_specimen(
            data.get("order_id"), patient_id=data.get("patient_id"),
            encounter_id=data.get("encounter_id"), item_codes=data.get("item_codes"),
            barcode=data.get("barcode"), container_type=data.get("container_type", ""),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)

    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        result = facade.list_specimens(
            actor, barcode=params.get("barcode"), status=params.get("status"),
            patient_id=params.get("patient_id"), encounter_id=params.get("encounter_id"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
            limit=int_param(params.get("limit"), 50, field="limit"),
            offset=int_param(params.get("offset"), 0, field="offset"),
        )
        return Response(result, status=200)


class SpecimenDetailView(APIView):
    def get(self, request, specimen_id):
        actor = require_user(request)
        params = merged_params(request)
        return Response(facade.get_detail(
            actor, "specimen", specimen_id, patient_id=params.get("patient_id"),
            encounter_id=params.get("encounter_id"),
            purpose=params.get("purpose") or "CLINICAL",
            tenant_id=params.get("tenant_id") or "default",
        ), status=200)


class SpecimenActionView(APIView):
    def post(self, request, specimen_id, action):
        actor = require_user(request)
        data = body(request)
        key = idem_key(request, data)
        version = if_match(request, data)
        if action == "collect":
            result = facade.collect_specimen(
                specimen_id, barcode=data.get("barcode"),
                collector_id=data.get("collector_id"),
                container_type=data.get("container_type"),
                collected_at=data.get("collected_at"), expected_version=version,
                actor=actor, idempotency_key=key,
            )
        elif action == "handover":
            result = facade.handover_specimen(
                specimen_id, to_user_id=data.get("to_user_id"),
                transport_note=data.get("transport_note", ""), at=data.get("at"),
                expected_version=version, actor=actor, idempotency_key=key,
            )
        elif action == "receive":
            result = facade.receive_specimen(
                specimen_id, barcode=data.get("barcode"),
                receiver_id=data.get("receiver_id"), received_at=data.get("received_at"),
                expected_version=version, actor=actor, idempotency_key=key,
            )
        elif action == "reject":
            result = facade.reject_specimen(
                specimen_id, reason_code=data.get("reason_code"),
                reason_text=data.get("reason_text", ""), expected_version=version,
                actor=actor, idempotency_key=key,
            )
        elif action == "recollect":
            result = facade.recollect_specimen(
                specimen_id, new_barcode=data.get("new_barcode") or data.get("barcode"),
                reason_code=data.get("reason_code") or "RECOLLECT",
                item_codes=data.get("item_codes"), actor=actor, idempotency_key=key,
            )
            return Response(result, status=201)
        elif action == "consume":
            result = facade.consume_specimen(
                specimen_id, expected_version=version, actor=actor, idempotency_key=key,
            )
        elif action == "dispose":
            result = facade.dispose_specimen(
                specimen_id, expected_version=version, actor=actor, idempotency_key=key,
            )
        elif action == "cancel":
            result = facade.cancel_specimen(
                specimen_id, reason=data.get("reason", ""), expected_version=version,
                actor=actor, idempotency_key=key,
            )
        else:
            from dawn_his.exceptions import DomainError

            raise DomainError("NOT_FOUND_404", "未知标本操作", 404)
        return Response(result, status=200)
