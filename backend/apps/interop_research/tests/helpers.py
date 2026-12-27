"""模块 09 测试公共构建器。"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from django.utils import timezone

from apps.diagnostics.tests.helpers import (
    STRONG, key, make_received, make_released_lab, make_user, setup_diag,
)
from apps.interop_research.models import FHIRClient, HL7Sender


def setup_interop(prefix="ir", **kwargs):
    ctx = setup_diag(prefix, **kwargs)
    ctx["auditor"] = make_user(f"{prefix}_auditor", "sec_auditor", ctx["ed"])
    ctx["privacy"] = make_user(f"{prefix}_privacy", "sec_auditor", ctx["ed"])
    ctx["STRONG"] = STRONG
    return ctx


def make_cohort(ctx, criteria=None, name="测试队列", **kwargs):
    from apps.interop_research import facade

    criteria = criteria or {
        "logic": "AND",
        "conditions": [{"field": "age", "op": "gte", "value": 18}],
    }
    return facade.build_cohort(
        {"name": name, "purpose": "RESEARCH", "criteria": criteria},
        actor=ctx["researcher"], tenant_id=kwargs.pop("tenant_id", "default"), **kwargs,
    )


def make_approved_export(ctx, fields=None, fmt="CSV", criteria=None):
    from apps.interop_research import facade

    cohort = make_cohort(ctx, criteria=criteria)
    facade.activate_cohort(cohort["cohort_id"], actor=ctx["researcher"])
    fields = fields or ["subject_id", "sex", "age", "diagnosis"]
    export = facade.request_export(
        cohort["cohort_id"], fields=fields, format=fmt, purpose="RESEARCH",
        idempotency_key=key("exp"), actor=ctx["researcher"], tenant_id="default",
    )
    facade.approve_export(
        export["export_id"], decision="APPROVE", actor=ctx["auditor"], password=STRONG,
    )
    approved = facade.approve_export(
        export["export_id"], decision="APPROVE", actor=ctx["admin"], password=STRONG,
    )
    return cohort, approved, fields


def make_sender(ctx, code="LIS01", fingerprint=None, **extra):
    return HL7Sender.objects.create(
        tenant_id=extra.pop("tenant_id", "default"),
        sender_code=code,
        facility=extra.pop("facility", "LAB"),
        app=extra.pop("app", "LIS"),
        cert_fingerprint=fingerprint or f"fp-{uuid4().hex}",
        allowed_message_types=extra.pop("allowed_message_types", [
            "ADT^A01", "ADT^A04", "ADT^A08", "ADT^A02", "ORM^O01", "ORU^R01",
        ]),
        **extra,
    )


def make_fhir_client(client_id=None, *, tenant="default", scopes=None, mode="OAUTH2_SMART",
                     fingerprint=None, **extra):
    client_id = client_id or f"client-{uuid4().hex[:10]}"
    return FHIRClient.objects.create(
        client_id=client_id, tenant_id=tenant, display_name=client_id,
        auth_mode=mode, cert_fingerprint=fingerprint,
        smart_scopes=scopes or ["user/*.read", "user/*.write"],
        purpose_default=extra.pop("purpose_default", "CLINICAL"), **extra,
    )


def hl7_msg(msg_type="ADT^A08", control=None, *, pid_segments=None, extra_segments=None,
            version="2.5.1", charset="", timestamp=None, sending_app="LIS",
            sending_facility="LAB"):
    control = control or f"CTRL-{uuid4().hex[:12]}"
    stamp = timestamp or timezone.now().strftime("%Y%m%d%H%M%S")
    msh = (f"MSH|^~\\&|{sending_app}|{sending_facility}|DAWN|HIS|{stamp}||{msg_type}|"
           f"{control}|P|{version}" + (("|" * 6 + charset) if charset else ""))
    parts = [msh]
    if pid_segments:
        parts.extend(pid_segments if isinstance(pid_segments, (list, tuple)) else [pid_segments])
    if extra_segments:
        parts.extend(extra_segments if isinstance(extra_segments, (list, tuple)) else [extra_segments])
    return "\r".join(parts) + "\r"


def pid_segment(ctx, *, pid3=None, name="患者^测试", birth="19900101", sex="M"):
    mrn = pid3 if pid3 is not None else ctx.get("mrn")
    return f"PID|1||{mrn}||{name}||{birth}|{sex}"


def fhir_scope(actor, *, scopes=None, tenant="default", purpose="CLINICAL"):
    return {
        "actor": actor,
        "tenant": tenant,
        "purpose": purpose,
        "smart_scopes": scopes or ["user/*.read", "user/*.write"],
    }


def now_minus(minutes):
    return timezone.now() - timedelta(minutes=minutes)
