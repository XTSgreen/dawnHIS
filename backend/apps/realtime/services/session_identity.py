"""员工会话身份快照与吊销。"""

from django.utils import timezone

from apps.kernel import facade
from apps.realtime.models import WorkstationSession, WorkstationTerminal
from dawn_his.exceptions import DomainError


def staff_department_code(identity: dict, terminal: WorkstationTerminal) -> str:
    code = identity["department_code"] or ""
    if identity["role"] == "sys_admin" and not code:
        return terminal.department_code
    return code


def assert_session_identity_fresh(session: WorkstationSession) -> None:
    if session.staff_id is None:
        return
    identity = facade.get_staff_identity_snapshot(session.staff_id, include_department_code=True)
    if (
        identity is not None
        and identity["is_active"]
        and identity["role"] == session.staff_role
        and identity["department_id"] == session.department_id
        and identity["token_version"] == session.token_version
        and staff_department_code(identity, session.terminal) == session.department_code
    ):
        return
    WorkstationSession.objects.filter(pk=session.pk, revoked_at__isnull=True).update(
        revoked_at=timezone.now(), revoked_reason="STAFF_IDENTITY_CHANGED",
    )
    raise DomainError("SESSION_REVOKED", "员工身份已变更，请重新绑定终端", 401)
