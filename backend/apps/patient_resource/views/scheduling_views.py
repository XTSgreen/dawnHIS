"""排班、号源、预占与挂号 REST 视图。"""

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, device_fingerprint, idem_key, if_match, int_value, query_params, require_user, resolve_actor


class ScheduleCollectionView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = query_params(request)
        return Response({"results": facade.list_schedules(
            department_code=params.get("department_code"), doctor_id=params.get("doctor_id"),
            status=params.get("status"), limit=int_value(params.get("limit"), 100, field="查询上限"),
            actor=actor,
        )}, status=200)

    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.publish_schedule(
            data.get("doctor_id"), data.get("department_code"), data.get("start_at"),
            data.get("end_at"), data.get("slots"), data.get("capacity"), data.get("room_id", ""),
            int_value(data.get("cancel_before_seconds"), 0, field="退号提前秒数"),
            bool(data.get("allow_deferred_payment", False)),
            if_match(request, data), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class ScheduleDetailView(APIView):
    def get(self, request, schedule_id):
        actor = require_user(request)
        return Response(facade.get_schedule(schedule_id, actor=actor), status=200)


class ScheduleCloseView(APIView):
    def post(self, request, schedule_id):
        actor = require_user(request)
        data = body(request)
        result = facade.close_schedule(
            schedule_id, if_match(request, data), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class AvailableSlotsView(APIView):
    def get(self, request, schedule_id=None):
        actor = resolve_actor(request, allow_identity=True)
        params = query_params(request)
        result = facade.list_available_slots(
            department_code=params.get("department_code"), doctor_id=params.get("doctor_id"),
            schedule_id=schedule_id or params.get("schedule_id"), slot_date=params.get("slot_date"),
            date_from=params.get("date_from"), date_to=params.get("date_to"),
            limit=int_value(params.get("limit"), 100, field="查询上限"), actor=actor,
        )
        return Response({"results": result}, status=200)


class SlotCapacityView(APIView):
    def post(self, request, slot_id):
        actor = require_user(request)
        data = body(request)
        result = facade.adjust_slot_capacity(
            slot_id, int_value(data.get("capacity"), field="容量"), if_match(request, data),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class SlotHoldView(APIView):
    def post(self, request, slot_id):
        data = body(request)
        actor = resolve_actor(request, data, allow_identity=True)
        result = facade.hold_slot(
            slot_id, data.get("patient_id"), data.get("channel"),
            int_value(data.get("hold_ttl_seconds"), 300, field="占位时长"),
            device_fingerprint(request, data), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class HoldCollectionView(APIView):
    def post(self, request):
        data = body(request)
        actor = resolve_actor(request, data, allow_identity=True)
        slot_id = data.get("slot_id")
        result = facade.hold_slot(
            slot_id, data.get("patient_id"), data.get("channel"),
            int_value(data.get("hold_ttl_seconds"), 300, field="占位时长"),
            device_fingerprint(request, data), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class BookRegistrationView(APIView):
    def post(self, request, hold_id=None):
        data = body(request)
        actor = resolve_actor(request, data, allow_identity=True)
        hold_id = hold_id or data.get("hold_id")
        result = facade.book_registration(
            hold_id, data.get("hold_token") or data.get("token"), None,
            data.get("encounter_mode", "OUTPATIENT"), data.get("payment_state"),
            data.get("encounter_id"), data.get("attending_id"), data.get("department_code"),
            data.get("admission_ref", ""), data.get("payment_receipt_ref", ""),
            data.get("green_grant_id"), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class CancelRegistrationView(APIView):
    def post(self, request, registration_id):
        data = body(request)
        actor = resolve_actor(request, data, allow_identity=True)
        result = facade.cancel_registration(
            registration_id, data.get("reason", ""), if_match(request, data),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)
