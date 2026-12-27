"""EMPI 匹配建档与就诊 REST 视图。"""

from rest_framework.response import Response
from rest_framework.views import APIView

from .. import facade
from .common import body, idem_key, if_match, int_value, query_params, require_user, resolve_actor


class DemoCardTokenView(APIView):
    """演示模式模拟读卡器：签发绑定设备指纹的短期身份令牌，生产模式硬拒绝。"""

    def post(self, request):
        data = body(request)
        result = facade.issue_demo_card_token(
            data.get("device_fingerprint") or request.headers.get("X-Device-Fingerprint"),
            data.get("name"),
            data.get("id_no") or data.get("national_id"),
            id_type=data.get("id_type") or "NATIONAL_ID",
            issuer=data.get("issuer", "CN"),
            birth_date=data.get("birth_date") or "1990-01-01",
            sex=data.get("sex") or "M",
            ttl_seconds=data.get("ttl_seconds") or 300,
        )
        return Response(result, status=200)


class MatchOrRegisterPatientView(APIView):
    def post(self, request):
        data = body(request)
        channel = str(data.get("channel") or "").upper()
        token = request.headers.get("X-Identity-Token") or data.get("identity_token")
        fingerprint = request.headers.get("X-Device-Fingerprint") or data.get("device_fingerprint") or ""
        user = getattr(request, "user", None)
        staff_authed = bool(user and getattr(user, "is_authenticated", False))
        if channel == "SELF_SERVICE" or (token and not staff_authed):
            channel = "SELF_SERVICE"
            if not token:
                raise facade.DomainError("EMPI_IDENTITY_UNVERIFIED_403", "需要已验证身份凭证", 403)
            actor = facade.verify_identity_token(str(token), str(fingerprint))
        else:
            channel = "STAFF"
            actor = require_user(request)
        result = facade.match_or_register_patient(
            data.get("identifiers") or [], data.get("name"), data.get("birth_date"),
            data.get("sex", ""), channel=channel, actor=actor,
            department_code=data.get("department_code", ""), idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class PatientDetailView(APIView):
    def get(self, request, patient_id):
        actor = resolve_actor(request, allow_identity=True)
        return Response(facade.get_patient(patient_id, actor=actor), status=200)


class EncounterCollectionView(APIView):
    def get(self, request):
        actor = resolve_actor(request, allow_identity=True)
        params = query_params(request)
        result = facade.list_encounters(
            patient_id=params.get("patient_id"), encounter_id=params.get("encounter_id"),
            department_code=params.get("department_code"), status=params.get("status"),
            limit=int_value(params.get("limit"), 100, field="查询上限"),
            offset=int_value(params.get("offset"), 0, field="偏移量"), actor=actor,
        )
        return Response(result, status=200)

    def post(self, request):
        actor = require_user(request)
        data = body(request)
        result = facade.create_encounter(
            data.get("patient_id"), data.get("department_code"), data.get("mode", "OUTPATIENT"),
            data.get("status", "ACTIVE"), data.get("attending_id"), data.get("started_at"),
            data.get("previous_encounter_id"), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=201)


class EncounterDetailView(APIView):
    def get(self, request, encounter_id):
        actor = resolve_actor(request, allow_identity=True)
        return Response(facade.get_encounter(encounter_id, actor=actor), status=200)


class EncounterCloseView(APIView):
    def post(self, request, encounter_id):
        actor = require_user(request)
        data = body(request)
        result = facade.close_encounter(
            encounter_id, data.get("status", "CLOSED"), data.get("ended_at"), data.get("reason", ""),
            if_match(request, data), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class EncounterStartView(APIView):
    def post(self, request, encounter_id):
        actor = require_user(request)
        data = body(request)
        result = facade.start_encounter(
            encounter_id, if_match(request, data), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)


class EncounterAttendingView(APIView):
    def post(self, request, encounter_id):
        actor = require_user(request)
        data = body(request)
        result = facade.bind_attending(
            encounter_id=encounter_id, attending_id=data.get("attending_id"),
            expected_version=if_match(request, data), actor=actor, idempotency_key=idem_key(request),
        )
        return Response(result, status=200)
