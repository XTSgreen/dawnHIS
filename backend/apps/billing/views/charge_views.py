"""收费目录计价、费用项与就诊财务投影 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from ..models import FeeCatalogItem
from dawn_his.exceptions import DomainError
from .common import body, idem_key, int_param, merged_params, require_user

LIST_ROLES = {"front_desk", "sys_admin", "ops_director", "sec_auditor"}


class CatalogCollectionView(APIView):
    def get(self, request):
        require_user(request)
        rows = FeeCatalogItem.objects.order_by("code")[:200]
        return Response({
            "count": len(rows),
            "items": [{
                "catalog_code": row.code, "code": row.code, "name": row.name,
                "charge_kind": row.charge_kind, "unit": row.unit or "",
                "unit_price": str(row.unit_price),
                "is_active": row.is_active, "version": int(row.version),
            } for row in rows],
        }, status=200)

    def post(self, request):
        actor = require_user(request)
        data = body(request)
        return Response(facade.create_catalog_item(data, actor=actor), status=201)


class ChargePriceView(APIView):
    def post(self, request):
        require_user(request)
        data = body(request)
        return Response(facade.price(data), status=200)


class ChargeCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = dict(body(request))
        key = idem_key(request, data)
        if key:
            data["idempotency_key"] = key
        result = facade.post_charge(data, actor=actor)
        return Response(result, status=200 if result.get("replayed") else 201)

    def get(self, request):
        actor = require_user(request)
        params = merged_params(request)
        has_scope = bool(params.get("encounter_id") or params.get("patient_id"))
        if not has_scope and getattr(actor, "role", "") not in LIST_ROLES:
            raise DomainError("BILL_SCOPE_DENIED", "无权查看全院费用列表", 403)
        return Response(facade.list_charges(
            encounter_id=params.get("encounter_id"), patient_id=params.get("patient_id"),
            actor=actor, status=params.get("status"),
            department_code=params.get("department_code"),
            limit=int_param(params.get("limit"), 50, field="limit"),
        ), status=200)


class ChargeDetailView(APIView):
    def get(self, request, charge_id):
        actor = require_user(request)
        return Response(facade.get_charge(charge_id, actor=actor), status=200)


class ChargeActionView(APIView):
    def post(self, request, charge_id, action):
        actor = require_user(request)
        data = body(request)
        key = idem_key(request, data)
        if action == "void":
            result = facade.void_charge(
                charge_id, reason=data.get("reason", ""), idempotency_key=key, actor=actor,
            )
        elif action == "settle":
            result = facade.settle_charge(
                charge_id, actor=actor, idempotency_key=key, shift_id=data.get("shift_id"),
            )
        else:
            from dawn_his.exceptions import DomainError
            raise DomainError("NOT_FOUND_404", "未知费用操作", 404)
        return Response(result, status=200)


class EncounterStateView(APIView):
    def get(self, request, encounter_id):
        actor = require_user(request)
        return Response(facade.get_state(encounter_id, actor=actor), status=200)

    def post(self, request, encounter_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.recalculate_encounter_financial_state(
            encounter_id, data.get("trigger_event_id"),
            actor=actor, source_watermark=data.get("source_watermark"),
            force=bool(data.get("force", False)),
        ), status=200)


class DispenseGateView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.assert_order_dispense_billing_eligible(
            data.get("order_id"), data.get("drug_lines") or data.get("lines"),
            actor=actor, encounter_id=data.get("encounter_id"),
        )
        return Response(result, status=200)
