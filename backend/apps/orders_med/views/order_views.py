"""医嘱 CPOE 与执行计划排程 REST 视图。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from dawn_his.exceptions import DomainError

from .. import facade
from .common import body, idem_key, if_match, query_merged, require_user


class OrderCollectionView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.draft_order(
            data.get("encounter_id"), data.get("drug_code"), data.get("dose"),
            dose_unit=data.get("dose_unit", "mg"), route=data.get("route", "PO"),
            freq_code=data.get("freq_code", "QD"), order_type=data.get("order_type", "DRUG"),
            start_at=data.get("start_at"), end_at=data.get("end_at"),
            min_interval_minutes=data.get("min_interval_minutes", 0),
            window_seconds=data.get("window_seconds", 0),
            max_doses=data.get("max_doses"), total_doses=data.get("total_doses"),
            max_daily_dose=data.get("max_daily_dose", 0),
            prn_max_per_day=data.get("prn_max_per_day", 0),
            indication_codes=data.get("indication_codes"),
            authorized_qty=data.get("authorized_qty"),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)

    def get(self, request):
        actor = require_user(request)
        data = query_merged(request)
        if data.get("encounter_id"):
            return Response(facade.list_orders(data["encounter_id"], actor=actor), status=200)
        if data.get("order_id"):
            return Response(facade.get_order(data["order_id"], actor=actor), status=200)
        return Response(facade.list_order_workqueue(
            actor=actor, status=data.get("status"), review_status=data.get("review_status"),
            limit=data.get("limit") or 200, offset=data.get("offset") or 0,
        ), status=200)


class OrderDetailView(APIView):
    def get(self, request, order_id):
        actor = require_user(request)
        return Response(facade.get_order(order_id, actor=actor), status=200)


class VerifyOrderView(APIView):
    def post(self, request, order_id):
        actor = require_user(request)
        data = body(request)
        result = facade.verify_order(
            order_id, expected_version=if_match(request, data),
            opinion=data.get("opinion", ""), warning_reason=data.get("warning_reason", ""),
            override_approval_no=data.get("override_approval_no"),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class ActivateOrderView(APIView):
    def post(self, request, order_id):
        actor = require_user(request)
        data = body(request)
        result = facade.activate_order(
            order_id, expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class DiscontinueOrderView(APIView):
    def post(self, request, order_id):
        actor = require_user(request)
        data = body(request)
        result = facade.discontinue_order(
            order_id, reason_code=data.get("reason_code", ""),
            reason_text=data.get("reason_text") or data.get("reason", ""),
            expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class CancelDraftOrderView(APIView):
    def post(self, request, order_id):
        actor = require_user(request)
        data = body(request)
        result = facade.cancel_draft(
            order_id, reason_text=data.get("reason_text") or data.get("reason", ""),
            expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class EvaluateSafetyView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.evaluate_safety(
            order_id=data.get("order_id"), encounter_id=data.get("encounter_id"),
            drug_code=data.get("drug_code"), dose=data.get("dose"),
            dose_unit=data.get("dose_unit", "mg"), route=data.get("route", "PO"),
            freq_code=data.get("freq_code", "QD"), actor=actor,
        )
        return Response(result, status=200)


class ReviewOrderView(APIView):
    def post(self, request, order_id):
        actor = require_user(request)
        data = body(request)
        result = facade.review_order(
            order_id, decision=data.get("decision") or data.get("review_decision"),
            opinion=data.get("opinion") or data.get("review_opinion") or "",
            expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=200)


class DispenseOrderView(APIView):
    """HTTP 直连发药已被组合根资金闸门路由接管，禁止绕过财务闸门。"""

    def post(self, request, order_id):
        raise DomainError(
            "DISPENSE_GATE_REQUIRED_409",
            "发药必须经 /api/v3/gateway/dispense-with-billing-gate 统一事务编排",
            409,
        )


class PartialDispenseView(APIView):
    def post(self, request, order_id):
        raise DomainError(
            "DISPENSE_GATE_REQUIRED_409",
            "部分发药必须经组合根资金闸门编排入口",
            409,
        )


class LongPlanBindingView(APIView):
    def post(self, request, order_id):
        actor = require_user(request)
        data = body(request)
        result = facade.bind_long_order_plan(
            order_id, data.get("plan_id"), actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)


class GeneratePlansView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.generate_execution_plans(
            data.get("order_id"), rule_type=data.get("rule_type"),
            start_at=data.get("start_at"), end_at=data.get("end_at"),
            timezone_name=data.get("timezone", data.get("timezone_name", "Asia/Shanghai")),
            fixed_times=data.get("fixed_times"), interval_hours=data.get("interval_hours"),
            max_doses=data.get("max_doses"), total_doses=data.get("total_doses"),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)


class OrderPlansView(APIView):
    def get(self, request, order_id):
        actor = require_user(request)
        return Response(facade.list_plans(order_id, actor=actor), status=200)

    def post(self, request, order_id):
        actor = require_user(request)
        data = body(request)
        result = facade.generate_execution_plans(
            order_id, rule_type=data.get("rule_type"), start_at=data.get("start_at"),
            end_at=data.get("end_at"),
            timezone_name=data.get("timezone", data.get("timezone_name", "Asia/Shanghai")),
            fixed_times=data.get("fixed_times"), interval_hours=data.get("interval_hours"),
            max_doses=data.get("max_doses"), total_doses=data.get("total_doses"),
            actor=actor, idempotency_key=idem_key(request, data),
        )
        return Response(result, status=201)


class PlanCollectionView(APIView):
    def get(self, request):
        actor = require_user(request)
        data = query_merged(request)
        return Response(facade.list_plans(data.get("order_id"), actor=actor), status=200)


class PlanDetailView(APIView):
    def get(self, request, plan_id):
        actor = require_user(request)
        return Response(facade.get_execution_plan(plan_id, actor=actor), status=200)


class PausePlanView(APIView):
    def post(self, request, plan_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.pause_plan(
            plan_id, reason=data.get("reason", ""), expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)


class ResumePlanView(APIView):
    def post(self, request, plan_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.resume_plan(
            plan_id, expected_version=if_match(request, data),
            resume_at=data.get("resume_at"), actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)


class CancelPlanView(APIView):
    def post(self, request, plan_id):
        actor = require_user(request)
        data = body(request)
        return Response(facade.cancel_plan(
            plan_id, reason=data.get("reason", ""), expected_version=if_match(request, data),
            actor=actor, idempotency_key=idem_key(request, data),
        ), status=200)


class PrnEligibilityView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        return Response(facade.check_prn_eligibility(
            data.get("order_id"), data.get("plan_id"), data.get("indication_code"),
            proposed_at=data.get("proposed_at"), actor=actor,
        ), status=200)
