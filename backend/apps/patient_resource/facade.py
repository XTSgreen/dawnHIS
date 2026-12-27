"""模块 03 唯一公开门面（供模块 04~10 依赖）。"""

from apps.kernel.facade import DomainError

from .services.common import (
    STAFF_ADMIN, STAFF_CLINICAL, STAFF_REGISTRATION, SYSTEM, aware_datetime, database_conflict, uuid_value,
)
from .services.empi import *  # noqa: F401,F403
from .services.encounters import *  # noqa: F401,F403
from .services.encounter_query import list_encounters  # noqa: F401
from .services.batch_reads import (  # noqa: F401
    get_encounter_refs_batch, get_patients_min_batch,
)
from .services.scheduling import *  # noqa: F401,F403
from .services.emergency import *  # noqa: F401,F403
from .services.queue import *  # noqa: F401,F403
from .services.queue_extras import *  # noqa: F401,F403
from .services.beds import *  # noqa: F401,F403
from .services.bed_lifecycle import *  # noqa: F401,F403
from .services.bed_recall import *  # noqa: F401,F403
from .services.empi_extras import *  # noqa: F401,F403
from .services.identity_tokens import *  # noqa: F401,F403
from .services.demo_card import issue_demo_card_token  # noqa: F401

# 常用只读与门面常量（保持下游经 facade 访问）
PRIORITY_BY_LEVEL = {1: 9, 2: 8, 3: 7, 4: 6, 5: 5}
RULE_VERSION = "RULE_ONLY:v1"


# 视图/下游 DTO 中 room_id、session_id 为文本编码（非 UUID），由门面适配到内部命令参数。
from .services import queue as _queue_service, scheduling as _scheduling_service


def publish_schedule(doctor_id, department_code, start_at, end_at, slots=None, capacity=None, room_id="",
                     cancel_before_seconds=0, allow_deferred_payment=False, expected_version=None, *,
                     actor=None, idempotency_key=""):
    return _scheduling_service.publish_schedule(
        doctor_id, department_code, start_at, end_at, slots, capacity, room_id, cancel_before_seconds,
        allow_deferred_payment, expected_version, actor=actor, idempotency_key=idempotency_key,
    )


def enqueue_ticket(encounter_id, schedule_id=None, department_code=None, priority=None, room_id="",
                   ticket_no=None, *, actor=None, idempotency_key=""):
    return _queue_service.enqueue_ticket(
        encounter_id, schedule_id, department_code, priority, room_id, ticket_no,
        actor=actor, idempotency_key=idempotency_key,
    )


def call_next(doctor_id=None, room_id="", session_id="", department_code=None, device_hash="",
              lease_seconds=120, *, actor=None, idempotency_key="", device_fingerprint=""):
    fingerprint = device_fingerprint or device_hash
    return _queue_service.call_next(
        doctor_id, room_id, session_id, department_code, fingerprint, lease_seconds,
        actor=actor, idempotency_key=idempotency_key,
    )


def accept_ticket(ticket_id, lease_token, expected_version=None, doctor_id=None, session_id="",
                  device_hash="", *, actor=None, idempotency_key="", device_fingerprint=""):
    fingerprint = device_fingerprint or device_hash
    return _queue_service.accept_ticket(
        ticket_id, lease_token, expected_version, doctor_id, session_id, fingerprint,
        actor=actor, idempotency_key=idempotency_key,
    )

from .services.sim_snapshot import snapshot_for_sim  # noqa: E402,F401

from .services.interop_bridge import (  # noqa: E402,F401
    apply_adt_command, get_patient_encounter_ref, get_patient_full_ref,
    list_encounters_dto, resolve_external_id, resolve_external_identity,
    search_patients_dto, search_research_subjects,
)
