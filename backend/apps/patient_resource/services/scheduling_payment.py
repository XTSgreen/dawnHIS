"""挂号支付状态受信任裁决：禁止客户端自报 VERIFIED/WAIVED。"""

from ..models import GreenChannelGrant
from .common import db_now, error, uuid_value


def _assert_valid_waiver(grant_id, patient, encounter):
    if not grant_id:
        error("PAYMENT_STATE_FORBIDDEN_403", "免付状态需要有效绿通授权")
    grant = GreenChannelGrant.objects.filter(pk=uuid_value(grant_id)).first()
    if grant is None:
        error("PAYMENT_STATE_FORBIDDEN_403", "绿通授权无效")
    now = db_now()
    if grant.status != "ACTIVE" or now < grant.granted_at or now >= grant.expires_at:
        error("PAYMENT_STATE_FORBIDDEN_403", "绿通授权未激活或已失效")
    if "registration" not in (grant.scope or []):
        error("PAYMENT_STATE_FORBIDDEN_403", "绿通授权不含挂号范围")
    if encounter is None or encounter.patient_id != patient.pk:
        error("PAYMENT_STATE_FORBIDDEN_403", "绿通授权患者不匹配")
    if grant.encounter_id != encounter.pk and grant.encounter.patient_id != patient.pk:
        error("PAYMENT_STATE_FORBIDDEN_403", "绿通授权与患者/就诊不匹配")
    return True


def resolve_payment_state(ctx, requested, *, schedule, patient, encounter, payment_receipt_ref="",
                          green_grant_id=None):
    state = None if requested is None else str(requested).strip().upper()
    if state == "":
        state = None
    if state is not None and state not in ("PENDING", "WAIVED", "VERIFIED", "DEFERRED"):
        error("INVALID_REQUEST_422", "支付状态无效")
    receipt = str(payment_receipt_ref or "").strip()
    if state == "VERIFIED":
        if not ctx.system or not receipt:
            error("PAYMENT_STATE_FORBIDDEN_403", "仅受信支付回调可确认已支付")
        return "VERIFIED"
    if state == "WAIVED":
        _assert_valid_waiver(green_grant_id, patient, encounter)
        return "WAIVED"
    if state is None and green_grant_id:
        _assert_valid_waiver(green_grant_id, patient, encounter)
        return "WAIVED"
    if state == "DEFERRED":
        if not schedule.allow_deferred_payment:
            error("DEFERRED_PAYMENT_NOT_ALLOWED_409", "排班不允许先挂号后补费")
        return "DEFERRED"
    if state == "PENDING":
        return "PENDING"
    return "DEFERRED" if schedule.allow_deferred_payment else "PENDING"
