"""EMPI 多标识匹配、建档、合并与别名解析测试。"""

import pytest
from django.db import IntegrityError, transaction
from django.test import override_settings

from apps.kernel import facade as kernel
from apps.patient_resource import facade
from apps.patient_resource.models import EmpiMergeRequest, Patient, PatientAlias, PatientIdentifier
from .helpers import STRONG, make_department, make_identity_context, make_user, register_patient


@pytest.mark.django_db(transaction=True)
def test_empi_match_register_idempotency_and_normalization():
    dep = make_department("ED")
    admin = make_user("empi_admin", "sys_admin", dep)
    first = register_patient(admin, "  e-ab 12345678 ", name="张三", key="empi-key-1")
    assert first["match"] == "created"
    same = register_patient(admin, "EAB12345678", name="张三", key="empi-key-2")
    assert same["patient_id"] == first["patient_id"] and same["match"] == "matched"
    replay = register_patient(admin, "  e-ab 12345678 ", name="张三", key="empi-key-1")
    assert replay["patient_id"] == first["patient_id"]
    with pytest.raises(kernel.DomainError) as exc:
        facade.match_or_register_patient(
            [{"id_type": "PASSPORT", "issuer": "CN", "value": "DIFFERENT"}], "张三", "1990-01-01",
            "M", channel="STAFF", actor=admin, department_code="ED", idempotency_key="empi-key-1",
        )
    assert exc.value.code == "IDEMPOTENCY_MISMATCH_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.match_or_register_patient(
            [{"id_type": "PASSPORT", "issuer": "CN", "value": "EAB12345678"}], "李四", "1990-01-01",
            "M", channel="STAFF", actor=admin, department_code="ED", idempotency_key="empi-key-4",
        )
    assert exc.value.code in {"EMPI_DEMOGRAPHIC_CONFLICT_409", "EMPI_DUPLICATE_409"}
    assert Patient.objects.count() == 1
    # 明文证件不得出现在患者 DTO / 标识查询结果
    detail = facade.get_patient(first["patient_id"], actor=admin)
    assert "AB12345678" not in str(detail).upper()
    identifiers = facade.find_identifiers(first["patient_id"], actor=admin)
    assert len(identifiers) == 1 and "value" not in identifiers[0]


@pytest.mark.django_db(transaction=True)
def test_empi_multi_identifier_conflict_requires_merge():
    dep = make_department("ED")
    admin = make_user("empi_admin2", "sys_admin", dep)
    a = register_patient(admin, "PA11111111", name="甲", key="multi-1")
    b = register_patient(admin, "PB22222222", name="乙", key="multi-2")
    # 手工把同一标识加给另一患者会触发唯一约束/触发器拒绝
    from uuid import uuid4
    from apps.patient_resource.models import PatientIdentifier
    kind, issuer, normalized = facade.normalize_identifier("PASSPORT", "PA11111111", "CN")
    with pytest.raises((IntegrityError, Exception)):
        with transaction.atomic():
            PatientIdentifier.objects.create(
                patient=Patient.objects.get(pk=b["patient_id"]), id_type=kind, issuer=issuer,
                normalized_hash=facade.identifier_hash(kind, issuer, normalized), value_enc=b"x",
            )
    # 同批不同标识域分别命中两个患者 -> 冲突
    # 先为两个患者补充不同标识域：a 增加 PHONE，b 增加 PASSPORT US
    b2 = register_patient(admin, "PB22222222", name="乙", key="multi-2")
    assert b2["patient_id"] == b["patient_id"]
    with pytest.raises(kernel.DomainError) as exc:
        facade.match_or_register_patient(
            [{"id_type": "PASSPORT", "issuer": "CN", "value": "PA11111111"},
             {"id_type": "PASSPORT", "issuer": "CN", "value": "PB22222222"}],
            "丙", "1990-01-01", "M", channel="STAFF", actor=admin, department_code="ED",
            idempotency_key="multi-3",
        )
    assert exc.value.code == "EMPI_INVALID_IDENTIFIER_422"
    # 不同标识域分别命中两个患者 -> EMPI_MERGE_REQUIRED_409
    b_patient = Patient.objects.get(pk=b["patient_id"])
    from apps.patient_resource.models import PatientIdentifier
    from uuid import uuid4
    kind, issuer, normalized = facade.normalize_identifier("PASSPORT", "PB22222222", "US")
    PatientIdentifier.objects.create(
        patient=b_patient, id_type=kind, issuer=issuer,
        normalized_hash=facade.identifier_hash(kind, issuer, normalized), value_enc=b"x",
    )
    with pytest.raises(kernel.DomainError) as exc:
        facade.match_or_register_patient(
            [{"id_type": "PASSPORT", "issuer": "CN", "value": "PA11111111"},
             {"id_type": "PASSPORT", "issuer": "US", "value": "PB22222222"}],
            "丙", "1990-01-01", "M", channel="STAFF", actor=admin, department_code="ED",
            idempotency_key="multi-4",
        )
    assert exc.value.code == "EMPI_MERGE_REQUIRED_409"
    assert a["patient_id"] != b["patient_id"]


@pytest.mark.django_db(transaction=True)
def test_empi_self_service_requires_verified_token(monkeypatch):
    dep = make_department("ED")
    admin = make_user("empi_ss_admin", "sys_admin", dep)
    with pytest.raises(kernel.DomainError) as exc:
        facade.match_or_register_patient(
            [{"id_type": "PASSPORT", "issuer": "CN", "value": "SELF00001"}], "自助", "1992-03-04", "F",
            channel="SELF_SERVICE", actor=None, idempotency_key="self-1",
        )
    assert exc.value.code == "EMPI_IDENTITY_UNVERIFIED_403"
    identity = make_identity_context(monkeypatch, identifier="SELF00002", name="自助", birth_date="1992-03-04",
                                     sex="F")
    actor = facade.verify_identity_token(identity["token"], identity["fingerprint"])
    created = facade.match_or_register_patient(
        [{"id_type": "PASSPORT", "issuer": "CN", "value": "SELF00002"}], "自助", "1992-03-04", "F",
        channel="SELF_SERVICE", actor=actor, idempotency_key="self-2",
    )
    assert created["match"] == "created"
    # 缺少设备指纹时令牌不可验证
    with pytest.raises(kernel.DomainError) as exc:
        facade.verify_identity_token(identity["token"], "wrong-device")
    assert exc.value.code == "EMPI_IDENTITY_UNVERIFIED_403"


@pytest.mark.django_db(transaction=True)
def test_empi_merge_dual_review_and_alias_redirect():
    dep = make_department("ED")
    requester = make_user("mra_admin", "sys_admin", dep)
    reviewer = make_user("mpi_reviewer_user", "sys_admin", dep)
    admin = requester
    source = register_patient(admin, "SRC1111111", name="源患者", key="merge-src")
    # 源患者改用不同标识域，避免同域冲突
    src_patient = Patient.objects.get(pk=source["patient_id"])
    PatientIdentifier.objects.filter(patient=src_patient).delete()
    kind, issuer, normalized = facade.normalize_identifier("PHONE", "13800011111", "")
    PatientIdentifier.objects.create(
        patient=src_patient, id_type=kind, issuer=issuer,
        normalized_hash=facade.identifier_hash(kind, issuer, normalized), value_enc=b"x",
    )
    target = register_patient(admin, "TGT2222222", name="目标患者", key="merge-tgt")
    with override_settings(PATIENT_MEDICAL_RECORDS_ADMINS=[str(requester.pk)],
                           PATIENT_MPI_REVIEWERS=[str(reviewer.pk)]):
        with pytest.raises(kernel.DomainError) as exc:
            facade.request_merge(source["patient_id"], source["patient_id"], "自合并", actor=requester,
                                 idempotency_key="merge-self")
        assert exc.value.code == "EMPI_MERGE_SELF_422"
        req = facade.request_merge(source["patient_id"], target["patient_id"], "同人重复建档",
                                   {"reason": "same-person"}, actor=requester, idempotency_key="merge-req-1")
        with pytest.raises(kernel.DomainError) as exc:
            facade.approve_merge(req["merge_request_id"], STRONG, actor=requester, idempotency_key="merge-app-1")
        assert exc.value.code == "EMPI_DUAL_REVIEW_REQUIRED_403"
        with pytest.raises(kernel.DomainError) as exc:
            facade.approve_merge(req["merge_request_id"], "wrong-password", actor=reviewer,
                                 idempotency_key="merge-app-2")
        assert exc.value.code == "EMPI_DUAL_REVIEW_REQUIRED_403"
        applied = facade.approve_merge(req["merge_request_id"], STRONG, expected_version=0, actor=reviewer,
                                       idempotency_key="merge-app-3")
        assert applied["status"] == "APPLIED"
    source_patient = Patient.objects.get(pk=source["patient_id"])
    assert source_patient.status == "MERGED_REDIRECT"
    # MRN 旧标识解析重定向至主索引
    resolved = facade.resolve_identifier("MRN", source_patient.mrn, actor=admin)
    assert resolved["patient_id"] == target["patient_id"]
    # 别名表不可修改/删除
    alias = PatientAlias.objects.get(alias_mrn=source_patient.mrn)
    alias.canonical_patient = source_patient
    with pytest.raises(Exception):
        with transaction.atomic():
            alias.save()
    with pytest.raises(Exception):
        with transaction.atomic():
            alias.delete()
    # 合并请求终态不可重放旧版本
    with override_settings(PATIENT_MEDICAL_RECORDS_ADMINS=[str(requester.pk)],
                           PATIENT_MPI_REVIEWERS=[str(reviewer.pk)]):
        with pytest.raises(kernel.DomainError) as exc:
            facade.approve_merge(req["merge_request_id"], STRONG, expected_version=applied["version"],
                                 actor=reviewer, idempotency_key="merge-app-4")
        assert exc.value.code in {"EMPI_MERGE_STALE_409", "IDEMPOTENCY_MISMATCH_409"}
