"""FHIR 受控写入白名单、幂等冲突与目标领域联动测试。"""

from __future__ import annotations

import pytest

from apps.interop_research import facade
from apps.interop_research.models import FHIRWriteMapping
from dawn_his.exceptions import DomainError

from .helpers import fhir_scope, make_user, setup_interop


@pytest.mark.django_db(transaction=True)
def test_fhir_write_whitelist_scope_and_authorization_denials():
    ctx = setup_interop("fw")
    doc = ctx["doc"]
    pid, eid = ctx["patient_id"], ctx["encounter_id"]
    scope = fhir_scope(doc)
    base_payload = {
        "patient_id": pid, "encounter_id": eid,
        "medicationCodeableConcept": {"coding": [{"code": ctx["drug_code"]}]},
        "dose": "5", "order_no": "FW-ORD-BASE",
    }

    # 资源类型/交互/负载字段白名单
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("Observation", "create", base_payload, scope=scope)
    assert exc.value.code == "FHIR_WRITE_FORBIDDEN" and exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationRequest", "delete", base_payload, scope=scope)
    assert exc.value.code == "FHIR_WRITE_FORBIDDEN"
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationRequest", "create",
                          {**base_payload, "status": "ACTIVE", "forced": True}, scope=scope)
    assert exc.value.code == "FHIR_WRITE_FORBIDDEN"
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationRequest", "create", {"idempotency_key": "x"}, scope=scope)
    assert exc.value.code == "FHIR_WRITE_FORBIDDEN"
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationRequest", "create", {"dose": "1"}, scope=scope)
    assert exc.value.code == "FHIR_WRITE_FORBIDDEN" and exc.value.status_code == 403

    # 角色权限与 scope 限制
    front = make_user("fw_front", "front_desk", ctx["ed"])
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationRequest", "create", base_payload, scope=fhir_scope(front))
    assert exc.value.code == "FHIR_SCOPE_INVALID" and exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationRequest", "create", base_payload,
                          scope=fhir_scope(ctx["researcher"], purpose="RESEARCH"))
    assert exc.value.code == "FHIR_SCOPE_INVALID" and exc.value.status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationRequest", "create", base_payload,
                          actor=doc, smart_scopes=["user/*.read"])
    assert exc.value.code == "FHIR_SCOPE_INVALID" and exc.value.status_code == 403

    # 非主管医生跨患者写入被统一策略拒绝
    cross = {**base_payload, "order_no": "FW-ORD-CROSS", "idempotency_key": "fw-cross-1"}
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationRequest", "create", cross, scope=fhir_scope(ctx["other_doc"]))
    assert exc.value.code == "FHIR_WRITE_FORBIDDEN" and exc.value.status_code == 403
    assert not FHIRWriteMapping.objects.filter(idempotency_key="fw-cross-1").exists()

    # 文书必须显式患者与就诊
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("DocumentReference", "create",
                          {"patient_id": pid, "content_json": {"text": "x"},
                           "idempotency_key": "fw-doc-missing-enc"}, scope=scope)
    assert exc.value.code == "FHIR_WRITE_FORBIDDEN" and exc.value.status_code == 403
    assert FHIRWriteMapping.objects.get(idempotency_key="fw-doc-missing-enc").status == "REJECTED"


@pytest.mark.django_db(transaction=True)
def test_fhir_write_medication_request_idempotent_replay_and_conflict():
    ctx = setup_interop("fwmr")
    doc = ctx["doc"]
    pid, eid = ctx["patient_id"], ctx["encounter_id"]
    scope = fhir_scope(doc)
    body = {
        "patient_id": pid, "encounter_id": eid,
        "medicationCodeableConcept": {"coding": [{"code": ctx["drug_code"]}]},
        "dose": "5", "dose_unit": "mg", "route": "PO", "freq_code": "QD",
        "order_no": "FW-MR-0001", "idempotency_key": "fw-mr-idem-1",
    }
    result = facade.fhir_write("MedicationRequest", "create", body, scope=scope)
    assert result["resourceType"] == "MedicationRequest"
    assert result["replayed"] is False and result["resource"]["id"] == result["id"]
    rid = result["id"]
    mapping = FHIRWriteMapping.objects.get(idempotency_key="fw-mr-idem-1")
    assert mapping.status == "APPLIED" and mapping.target_command_id == rid
    assert mapping.target_module == "orders_med"

    # 可经 FHIR 读取回映射后的医嘱
    fetched = facade.fhir_read("MedicationRequest", rid, scope=scope)
    assert fetched["id"] == rid and fetched["status"] == "draft"
    assert fetched["medicationCodeableConcept"]["coding"][0]["code"] == ctx["drug_code"]

    # 同键同摘要重放不重复创建
    replay = facade.fhir_write("MedicationRequest", "create", body, scope=scope)
    assert replay["replayed"] is True and replay["id"] == rid
    assert FHIRWriteMapping.objects.filter(idempotency_key="fw-mr-idem-1").count() == 1

    # 同键不同请求摘要 -> 409
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationRequest", "create", {**body, "dose": "9"}, scope=scope)
    assert exc.value.code == "FHIR_IDEMPOTENCY_CONFLICT" and exc.value.status_code == 409

    # 缺少映射药品代码 -> 写入被拒绝且映射标记失败
    bad = {
        "patient_id": pid, "encounter_id": eid, "order_no": "FW-MR-BAD",
        "idempotency_key": "fw-mr-idem-bad",
    }
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationRequest", "create", bad, scope=scope)
    assert exc.value.code == "FHIR_WRITE_FORBIDDEN" and exc.value.status_code == 403
    assert FHIRWriteMapping.objects.get(idempotency_key="fw-mr-idem-bad").status == "REJECTED"
    # 失败映射同键重放不可绕过
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationRequest", "create", bad, scope=scope)
    assert exc.value.code == "FHIR_IDEMPOTENCY_CONFLICT" and exc.value.status_code == 409


@pytest.mark.django_db(transaction=True)
def test_fhir_write_document_reference_and_administration_boundaries():
    ctx = setup_interop("fwdoc")
    doc = ctx["doc"]
    pid, eid = ctx["patient_id"], ctx["encounter_id"]
    scope = fhir_scope(doc)

    doc_body = {
        "patient_id": pid, "encounter_id": eid, "type": "PROGRESS",
        "content_json": {"text": "FHIR 受控文书"}, "title": "progress",
        "idempotency_key": "fw-doc-idem-1",
    }
    created = facade.fhir_write("DocumentReference", "create", doc_body, scope=scope)
    assert created["resourceType"] == "DocumentReference"
    assert created["subject"]["reference"] == f"Patient/{pid}"
    assert created["encounter"]["reference"] == f"Encounter/{eid}"
    doc_id = created["id"]
    assert FHIRWriteMapping.objects.get(idempotency_key="fw-doc-idem-1").status == "APPLIED"
    replay = facade.fhir_write("DocumentReference", "create", doc_body, scope=scope)
    assert replay["replayed"] is True and replay["id"] == doc_id

    # Composition 同一受控创建通路
    comp = facade.fhir_write(
        "Composition", "create",
        {**doc_body, "type": "DISCHARGE", "content_json": {"text": "出院小结"},
         "idempotency_key": "fw-comp-idem-1"},
        scope=scope,
    )
    assert comp["resourceType"] == "Composition"
    assert FHIRWriteMapping.objects.get(idempotency_key="fw-comp-idem-1").status == "APPLIED"

    # 不当资源操作与不存在医嘱给药拒绝
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("MedicationAdministration", "update",
                          {"patient_id": pid, "order_id": ctx["order_id"]}, scope=scope)
    assert exc.value.code == "FHIR_WRITE_FORBIDDEN"
    with pytest.raises(DomainError) as exc:
        facade.fhir_write("DocumentReference", "update", doc_body, scope=fhir_scope(doc))
    assert exc.value.code == "FHIR_WRITE_FORBIDDEN"
