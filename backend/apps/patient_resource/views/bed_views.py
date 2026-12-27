"""床位占用、入床转床离院与召回 REST 视图。"""

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, if_match, int_value, query_params, require_user


class ReserveBedView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.reserve_bed(
            data.get("bed_id"), data.get("patient_id"), data.get("encounter_id"),
            data.get("admission_ref", ""), data.get("expires_at"),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class OccupyBedView(APIView):
    def post(self, request, occupancy_id):
        actor = require_user(request)
        data = body(request)
        result = facade.occupy_bed(
            occupancy_id, if_match(request, data), data.get("admission_ref", ""),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class ReleaseBedView(APIView):
    def post(self, request, occupancy_id):
        actor = require_user(request)
        data = body(request)
        result = facade.release_bed(
            occupancy_id, data.get("release_type", ""), data.get("reason", ""),
            if_match(request, data), data.get("bed_status"), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class AdmitToBedView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.admit_to_bed(
            data.get("patient_id"), data.get("bed_id"), data.get("encounter_id") or None,
            data.get("encounter_mode", "INPATIENT"), data.get("department_code"),
            data.get("attending_id") or None, data.get("admission_ref", ""),
            data.get("admission_type"), data.get("expires_at"), actor=actor,
            idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class TransferBedView(APIView):
    def post(self, request, occupancy_id):
        actor = require_user(request)
        data = body(request)
        result = facade.transfer_bed(
            occupancy_id, data.get("target_bed_id") or data.get("new_bed_id"), data.get("reason", ""),
            if_match(request, data), data.get("bed_status"), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class DischargePatientView(APIView):
    def post(self, request, occupancy_id):
        actor = require_user(request)
        data = body(request)
        result = facade.discharge_patient(
            occupancy_id, data.get("disposition", "HOME"), data.get("discharged_at"),
            if_match(request, data), data.get("reason", ""), data.get("discharge_time"),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class CreateRecallView(APIView):
    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.create_discharge_recall(
            data.get("source_encounter_id") or data.get("encounter_id"), data.get("reason"),
            data.get("recall_type", "FOLLOW_UP"), data.get("department_code"), data.get("due_at"),
            data.get("window_days"), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)

    def get(self, request):
        actor = require_user(request)
        params = query_params(request)
        result = facade.list_recalls(
            patient_id=params.get("patient_id"),
            source_encounter_id=params.get("source_encounter_id") or params.get("encounter_id"),
            status=params.get("status"), department_code=params.get("department_code"),
            ward_code=params.get("ward_code"), limit=int_value(params.get("limit"), 100, field="查询上限"),
            actor=actor,
        )
        return Response({
            "results": result, "items": result, "recalls": result, "count": len(result),
        }, status=200)


class RecallAdmitView(APIView):
    def post(self, request, recall_id):
        actor = require_user(request)
        data = body(request)
        result = facade.recall_admit(
            recall_id, data.get("bed_id"), data.get("new_encounter_id") or data.get("encounter_id"),
            None, data.get("admission_ref", ""), data.get("encounter_mode", "INPATIENT"),
            data.get("department_code"), data.get("attending_id"),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class CancelRecallView(APIView):
    def post(self, request, recall_id):
        actor = require_user(request)
        data = body(request)
        result = facade.cancel_recall(
            recall_id, data.get("reason", ""), if_match(request, data),
            actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class ActiveOccupancyView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = query_params(request)
        result = facade.get_active_occupancy(
            patient_id=params.get("patient_id"), bed_id=params.get("bed_id"),
            encounter_id=params.get("encounter_id"), occupancy_id=params.get("occupancy_id"),
            actor=actor, department_code=params.get("department_code"),
            ward_code=params.get("ward_code"),
        )
        if isinstance(result, list):
            return Response({
                "occupancy": result[0] if result else None,
                "items": result, "count": len(result),
            }, status=200)
        return Response({"occupancy": result}, status=200)


class OccupancyHistoryView(APIView):
    def get(self, request):
        actor = require_user(request)
        params = query_params(request)
        return Response({"results": facade.list_occupancy_history(
            patient_id=params.get("patient_id"), encounter_id=params.get("encounter_id"),
            occupancy_id=params.get("occupancy_id"),
            limit=int_value(params.get("limit"), 100, field="查询上限"), actor=actor,
        )}, status=200)
