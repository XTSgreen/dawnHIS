"""模块 01 HTTP API 视图（/api/v3/auth、/api/v3/security、/api/v3/kernel）。"""

from __future__ import annotations

from datetime import datetime

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.kernel import facade, registry
from apps.kernel.authentication import decode_token
from apps.kernel.services.auth import list_demo_accounts, me
from apps.kernel.services.events import CommitEventsCmd, NewEvent, StateUpdate
from dawn_his.exceptions import DomainError


def _require_user(request):
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        raise DomainError("AUTH_REQUIRED", "未认证", 401)
    return request.user


def _parse_dt(value, default=None):
    if not value:
        return default
    parsed = parse_datetime(str(value))
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError as exc:
            raise DomainError("VALIDATION_ERROR", "时间格式非法", 422) from exc
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


class LoginView(APIView):
    authentication_classes: list = []
    permission_classes: list = []

    def post(self, request):
        data = request.data or {}
        dto = facade.authenticate(
            username=data.get("username"),
            password=data.get("password"),
            ip_address=request.META.get("REMOTE_ADDR"),
        )
        payload = dto.to_dict()
        payload["access"] = payload["access_token"]
        payload["token"] = payload["access_token"]
        payload["user"] = {
            "id": dto.user_id, "username": dto.username,
            "role": dto.role, "permissions": dto.workstation.get("permissions", []),
        }
        return Response(payload, status=200)


class MeView(APIView):
    def get(self, request):
        user = _require_user(request)
        return Response(me(user), status=200)


class DemoAccountsView(APIView):
    authentication_classes: list = []
    permission_classes: list = []

    def get(self, request):
        return Response({"demo_mode": True, "accounts": list_demo_accounts()}, status=200)


class RefreshView(APIView):
    authentication_classes: list = []
    permission_classes: list = []

    def post(self, request):
        token = (request.data or {}).get("refresh_token", "")
        dto = facade.refresh_token(str(token))
        return Response(dto.to_dict(), status=200)


class LogoutView(APIView):
    def post(self, request):
        user = _require_user(request)
        facade.logout(user, all_devices=True)
        return Response({"status": "ok"}, status=200)


class AuditVerifyView(APIView):
    def get(self, request):
        user = _require_user(request)
        facade.require_permission(user, "audit.verify")
        chain_id = request.query_params.get("chain_id", "DEFAULT")
        from_seq = int(request.query_params.get("from_seq", 1))
        to_seq_raw = request.query_params.get("to_seq")
        dto = facade.verify_audit_chain(
            chain_id,
            from_seq=from_seq,
            to_seq=int(to_seq_raw) if to_seq_raw else None,
        )
        return Response(dto.to_dict(), status=200)


class AuditChainHeadView(APIView):
    def get(self, request):
        user = _require_user(request)
        facade.require_permission(user, "audit.read")
        chain_id = request.query_params.get("chain_id", "DEFAULT")
        return Response(facade.audit_chain_head(chain_id), status=200)


class BreakGlassOpenView(APIView):
    def post(self, request):
        user = _require_user(request)
        data = request.data or {}
        dto = facade.open_break_glass(
            actor=user,
            patient_ref=str(data.get("patient_ref") or data.get("patient_id") or ""),
            reason=str(data.get("reason") or ""),
            ttl_minutes=int(data.get("ttl_minutes", data.get("expires_minutes", 30))),
            ip_address=request.META.get("REMOTE_ADDR"),
            idempotency_key=str(
                request.headers.get("Idempotency-Key")
                or data.get("idempotency_key")
                or ""
            ),
        )
        return Response(dto.to_dict(), status=201)


class BreakGlassActiveView(APIView):
    def get(self, request):
        user = _require_user(request)
        allowed_roles = facade.BREAK_GLASS_ROLES | {"sec_auditor", "sys_admin"}
        facade.require_roles(user, allowed_roles)
        patient_ref = request.query_params.get("patient_ref", "")
        from apps.kernel.models import BreakGlassGrant

        qs = BreakGlassGrant.objects.filter(status=BreakGlassGrant.STATUS_ACTIVE)
        if user.role not in {"sec_auditor", "sys_admin"}:
            qs = qs.filter(actor=user)
        qs = qs.order_by("-created_at")
        if patient_ref:
            qs = qs.filter(patient_ref=patient_ref)
        return Response(
            {
                "grants": [
                    facade.BreakGlassGrantDTO(
                        session_id=str(g.id),
                        grant_no=g.grant_no,
                        actor_id=str(g.actor_id),
                        patient_ref=g.patient_ref,
                        reason=g.reason,
                        scope=g.scope,
                        status=g.status,
                        expires_at=g.expires_at.isoformat(),
                        revoked_at=g.revoked_at.isoformat() if g.revoked_at else None,
                        audit_seq=g.audit_seq,
                        created_at=g.created_at.isoformat(),
                    )
                    for g in qs
                ]
            },
            status=200,
        )


class BreakGlassRevokeView(APIView):
    def post(self, request, grant_id):
        user = _require_user(request)
        reason = str((request.data or {}).get("reason") or "")
        grant = facade.revoke_break_glass(user, grant_id, reason=reason)
        return Response(facade.grant_to_dto(grant).to_dict(), status=200)


class WorkstationConfigView(APIView):
    def get(self, request, role):
        _require_user(request)
        return Response(facade.get_workstation_config(role).to_dict(), status=200)


class ContractsView(APIView):
    """只读版本化契约快照（登录员工可读）。"""

    def get(self, request):
        _require_user(request)
        return Response(registry.get_contracts_snapshot(), status=200)


class StaffListView(APIView):
    """受控分页只读员工目录，仅系统管理员/安全审计员/运营总监可读。"""

    def get(self, request):
        from apps.kernel.models import StaffUser

        user = _require_user(request)
        facade.require_roles(user, {"sys_admin", "sec_auditor", "ops_director"})
        params = request.query_params
        qs = StaffUser.objects.select_related("department").order_by("username")
        role = str(params.get("role") or "").strip()
        department_code = str(params.get("department_code") or "").strip()
        keyword = str(params.get("q") or params.get("search") or "").strip()
        if role:
            qs = qs.filter(role=role)
        if department_code:
            qs = qs.filter(department__code=department_code)
        if keyword:
            from django.db.models import Q

            qs = qs.filter(
                Q(username__icontains=keyword)
                | Q(display_name__icontains=keyword)
                | Q(staff_no__icontains=keyword)
            )
        active_raw = str(params.get("is_active") or "").strip().lower()
        if active_raw in {"true", "1", "yes"}:
            qs = qs.filter(is_active=True)
        elif active_raw in {"false", "0", "no"}:
            qs = qs.filter(is_active=False)
        elif active_raw:
            raise DomainError("VALIDATION_ERROR", "is_active 参数无效", 422)
        try:
            limit = max(1, min(int(params.get("limit") or 50), 200))
            offset = max(0, int(params.get("offset") or 0))
        except (TypeError, ValueError) as exc:
            raise DomainError("VALIDATION_ERROR", "分页参数无效", 422) from exc
        total = qs.count()
        rows = list(qs[offset:offset + limit])
        items = [
            {
                "id": str(row.id),
                "username": row.username,
                "display_name": row.display_name,
                "role": row.role,
                "department_code": row.department.code if row.department else "",
                "is_active": bool(row.is_active),
                "license_no": row.license_no or "",
            }
            for row in rows
        ]
        return Response(
            {"count": total, "limit": limit, "offset": offset, "items": items},
            status=200,
        )


class StateAsOfView(APIView):
    def get(self, request):
        user = _require_user(request)
        if user.role not in {"sys_admin", "sec_auditor", "ops_director"}:
            try:
                facade.require_permission(user, "audit.read")
            except DomainError as exc:
                raise DomainError(
                    "PERMISSION_DENIED", "无权读取历史时态切片", 403
                ) from exc
        entity_type = request.query_params.get("entity_type", "")
        entity_id = request.query_params.get("entity_id", "")
        valid_at = _parse_dt(request.query_params.get("valid_at"))
        as_of = _parse_dt(request.query_params.get("as_of") or request.query_params.get("known_at"))
        if not entity_type or not entity_id or valid_at is None:
            raise DomainError("VALIDATION_ERROR", "缺少必填查询参数", 422)
        dto = facade.state_as_of(entity_type, entity_id, valid_at, as_of)
        return Response({"slice": dto.to_dict() if dto else None}, status=200)


class EventCommitView(APIView):
    def post(self, request):
        user = _require_user(request)
        facade.require_roles(user, ["sys_admin"])
        data = request.data or {}
        events = [
            NewEvent(
                event_type=str(item.get("event_type", "")),
                payload=item.get("payload") or {},
                valid_at=_parse_dt(item.get("valid_at")) or timezone.now(),
            )
            for item in data.get("events", [])
        ]
        states = [
            StateUpdate(
                entity_type=str(item.get("entity_type", "")),
                entity_id=str(item.get("entity_id", "")),
                state_json=item.get("state_json") or item.get("state") or {},
                valid_from=_parse_dt(item.get("valid_from")),
                valid_to=_parse_dt(item.get("valid_to")),
            )
            for item in data.get("state_updates", [])
        ]
        cmd = CommitEventsCmd(
            idempotency_key=str(
                request.headers.get("Idempotency-Key")
                or data.get("idempotency_key")
                or ""
            ),
            stream_type=str(data.get("stream_type", "")),
            stream_id=str(data.get("stream_id", "")),
            events=events,
            state_updates=states,
            expected_version=data.get("expected_version"),
        )
        result = facade.commit_domain_events(user, cmd)
        return Response(result.to_dict(), status=201)


class EventsStreamView(APIView):
    def get(self, request, stream_id):
        user = _require_user(request)
        facade.require_roles(user, ["sys_admin"])
        after = int(request.query_params.get("after_seq", 0))
        limit = int(request.query_params.get("limit", 200))
        return Response(
            facade.load_stream(stream_id, after_seq=after, limit=limit), status=200
        )
