"""住院占床/召回病区工作集与演示读卡器令牌边界回归测试。"""

from __future__ import annotations

import pytest
from django.test import override_settings
from rest_framework.test import APIClient

from apps.patient_resource import facade
from .helpers import (
    make_bed, make_department, make_encounter, make_user, register_patient,
)


@pytest.mark.django_db(transaction=True)
def test_active_occupancy_and_recall_lists_are_ward_scoped():
    resp, card = make_department("RESP", "呼吸内科"), make_department("CARD", "心内科")
    admin = make_user("b2_admin", "sys_admin", resp)
    resp_doc = make_user("b2_resp_doc", "inpatient_doc", resp)
    card_doc = make_user("b2_card_doc", "inpatient_doc", card)
    resp_nurse = make_user("b2_resp_nurse", "nurse", resp)
    p_resp = register_patient(admin, "B2RESP001", "呼吸患者", department_code="RESP")
    p_card = register_patient(admin, "B2CARD001", "心内患者", department_code="CARD")
    enc_resp = make_encounter(
        admin, p_resp["patient_id"], "RESP", mode="INPATIENT", key="b2-enc-resp",
        attending_id=resp_doc.pk,
    )
    enc_card = make_encounter(
        admin, p_card["patient_id"], "CARD", mode="INPATIENT", key="b2-enc-card",
        attending_id=card_doc.pk,
    )
    bed_resp, bed_card = make_bed("RESP", "B2R1"), make_bed("CARD", "B2C1")
    occ_resp = facade.admit_to_bed(
        p_resp["patient_id"], bed_resp.pk, enc_resp["encounter_id"], actor=resp_doc,
        idempotency_key="b2-adm-resp",
    )
    occ_card = facade.admit_to_bed(
        p_card["patient_id"], bed_card.pk, enc_card["encounter_id"], actor=card_doc,
        idempotency_key="b2-adm-card",
    )

    def client(user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    listed = client(resp_doc).get("/api/v3/patient-resource/active-occupancy")
    assert listed.status_code == 200
    body = listed.json()
    ids = {item["occupancy_id"] for item in body["items"]}
    assert occ_resp["occupancy_id"] in ids and occ_card["occupancy_id"] not in ids
    assert body["count"] == len(body["items"]) >= 1
    assert body["occupancy"]["occupancy_id"] == occ_resp["occupancy_id"]

    nurse_list = client(resp_nurse).get("/api/v3/patient-resource/active-occupancy")
    assert nurse_list.status_code == 200
    assert occ_resp["occupancy_id"] in {i["occupancy_id"] for i in nurse_list.json()["items"]}
    assert client(resp_doc).get(
        "/api/v3/patient-resource/active-occupancy?department_code=CARD",
    ).status_code == 403
    admin_list = client(admin).get("/api/v3/patient-resource/active-occupancy")
    assert admin_list.status_code == 200
    assert {occ_resp["occupancy_id"], occ_card["occupancy_id"]} <= {
        i["occupancy_id"] for i in admin_list.json()["items"]
    }
    exact = client(resp_doc).get(
        f"/api/v3/patient-resource/active-occupancy?patient_id={p_resp['patient_id']}",
    )
    assert exact.status_code == 200
    assert exact.json()["occupancy"]["occupancy_id"] == occ_resp["occupancy_id"]
    assert "items" not in exact.json()

    facade.discharge_patient(
        occ_resp["occupancy_id"], "HOME", expected_version=occ_resp["version"],
        actor=resp_doc, idempotency_key="b2-dis-resp",
    )
    facade.discharge_patient(
        occ_card["occupancy_id"], "HOME", expected_version=occ_card["version"],
        actor=card_doc, idempotency_key="b2-dis-card",
    )
    recall_resp = facade.create_discharge_recall(
        enc_resp["encounter_id"], "呼吸复诊", actor=resp_doc, idempotency_key="b2-rec-resp",
    )
    recall_card = facade.create_discharge_recall(
        enc_card["encounter_id"], "心内复诊", actor=card_doc, idempotency_key="b2-rec-card",
    )
    recalls = client(resp_doc).get("/api/v3/patient-resource/recalls")
    assert recalls.status_code == 200
    recall_ids = {i["recall_id"] for i in recalls.json()["results"]}
    assert recall_resp["recall_id"] in recall_ids
    assert recall_card["recall_id"] not in recall_ids
    assert client(resp_doc).get(
        "/api/v3/patient-resource/recalls?department_code=CARD",
    ).status_code == 403
    nurse_recalls = client(resp_nurse).get("/api/v3/patient-resource/recalls")
    assert nurse_recalls.status_code == 200
    assert recall_resp["recall_id"] in {i["recall_id"] for i in nurse_recalls.json()["results"]}
    admin_recalls = client(admin).get("/api/v3/patient-resource/recalls")
    assert {recall_resp["recall_id"], recall_card["recall_id"]} <= {
        i["recall_id"] for i in admin_recalls.json()["results"]
    }


@pytest.mark.django_db(transaction=True)
def test_demo_card_token_issues_verifiable_token_and_is_forbidden_in_prod():
    anon = APIClient()
    payload = {
        "device_fingerprint": "kiosk-demo-fp-01", "name": "演示自助患者",
        "id_no": "DEMO00001", "id_type": "PASSPORT", "issuer": "CN",
        "birth_date": "1990-01-01", "sex": "M",
    }
    with override_settings(DAWN_DEMO_MODE=True):
        issued = anon.post(
            "/api/v3/patient-resource/identity/demo-card-token", payload, format="json",
        )
        assert issued.status_code == 200, issued.content
        data = issued.json()
        token = data["identity_token"]
        identity = facade.verify_identity_token(token, payload["device_fingerprint"])
        assert identity.identifier_hashes
        created = facade.match_or_register_patient(
            [{"id_type": "PASSPORT", "issuer": "CN", "value": payload["id_no"]}],
            payload["name"], payload["birth_date"], payload["sex"],
            channel="SELF_SERVICE", actor=identity, idempotency_key="b2-demo-register",
        )
        assert created["match"] == "created" and created["patient_id"]
    with override_settings(DAWN_DEMO_MODE=False):
        denied = anon.post(
            "/api/v3/patient-resource/identity/demo-card-token", payload, format="json",
        )
        assert denied.status_code == 403
        assert denied.json()["code"] == "DEMO_MODE_ONLY_403"
