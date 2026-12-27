"""跨科协同岗位/取药大屏 SSE 路由放行，临床医生与护士保持同科室隔离回归测试。"""

from __future__ import annotations

from types import SimpleNamespace

from apps.realtime.services.routing import event_matches_session


def _session(role="", terminal="CASHIER", dept="FIN", *, staff=True, is_public=False):
    return SimpleNamespace(
        id="s1", session_id="s1", terminal_code="T-01", terminal_type=terminal,
        staff_id="u1" if staff else None, staff_role=role, department_code=dept,
        is_public=is_public,
    )


def _event(event_type, dept, roles=None, terminal_types=None, *, public_safe=False):
    return SimpleNamespace(
        event_type=event_type, department_code=dept, target_roles=roles or [],
        target_terminal_types=terminal_types or [], target_staff_ids=[],
        target_departments=[], is_public_safe=public_safe, priority="ROUTINE",
    )


def test_cross_department_collab_roles_and_pharmacy_screen_receive_targeted_events():
    front = _session("front_desk", "CASHIER", "FIN")
    assert event_matches_session(
        _event("ORDER_ACTIVATED", "ED", roles=["outpatient_doc", "front_desk"]), front,
    )
    assert event_matches_session(
        _event("CHARGE_CREATED", "CARD", roles=["pharmacist"]), front,
    ) is False

    pharmacist = _session("pharmacist", "PHARMACY", "OPD_PHARM")
    assert event_matches_session(
        _event("CHARGE_SETTLED", "ED", roles=["front_desk", "pharmacist"]), pharmacist,
    )
    assert event_matches_session(
        _event("ORDER_REVIEWED", "CARD", roles=["pharmacist"]), pharmacist,
    )
    assert event_matches_session(
        _event("MEDICATION_DISPENSED", "ED", terminal_types=["PHARMACY"]), pharmacist,
    )

    technician = _session("technician", "LIS_TECH", "LAB")
    assert event_matches_session(
        _event("SPECIMEN_COLLECTED", "ED", roles=["technician"]), technician,
    )
    assert event_matches_session(
        _event("SPECIMEN_REQUESTED", "ED", terminal_types=["LIS_TECH"]), technician,
    )

    screen = _session("", "PHARMACY_SCREEN", "OPD_PHARM", staff=False, is_public=True)
    assert event_matches_session(
        _event("PHARMACY_CALLED", "ED", terminal_types=["PHARMACY_SCREEN"]), screen,
    )
    assert event_matches_session(
        _event("MEDICATION_DISPENSED", "ED", terminal_types=["PHARMACY_SCREEN"]), screen,
    )


def test_clinical_doctor_and_nurse_remain_strictly_same_department():
    doctor = _session("outpatient_doc", "OPD_DOC", "CARD")
    nurse = _session("nurse", "NURSE_STATION", "ED")
    assert event_matches_session(
        _event("ORDER_ACTIVATED", "ED", roles=["outpatient_doc", "front_desk"]), doctor,
    ) is False
    assert event_matches_session(
        _event("CRITICAL_VALUE_CREATED", "CARD", roles=["nurse"]), nurse,
    ) is False
    assert event_matches_session(
        _event("CRITICAL_VALUE_CREATED", "CARD", roles=["outpatient_doc"]), doctor,
    )
    assert event_matches_session(
        _event("ORDER_ACTIVATED", "ED", roles=["nurse"]), nurse,
    )


def test_report_released_cross_department_only_for_technician_terminals():
    tech = _session("technician", "LIS_TECH", "LAB")
    pacs = _session("technician", "PACS_TECH", "PACS")
    doctor = _session("outpatient_doc", "OPD_DOC", "CARD")
    nurse = _session("nurse", "NURSE_STATION", "ED")
    by_role = _event("REPORT_RELEASED", "ED", roles=["technician"])
    assert event_matches_session(by_role, tech) is True
    assert event_matches_session(
        _event("REPORT_RELEASED", "ED", terminal_types=["LIS_TECH"]), tech,
    ) is True
    assert event_matches_session(
        _event("REPORT_RELEASED", "ED", terminal_types=["PACS_TECH"]), pacs,
    ) is True
    assert event_matches_session(by_role, doctor) is False
    assert event_matches_session(by_role, nurse) is False
    assert event_matches_session(
        _event("REPORT_RELEASED", "CARD", roles=["outpatient_doc"]), doctor,
    ) is True
    assert event_matches_session(
        _event("REPORT_RELEASED", "ED", roles=["nurse"]), nurse,
    ) is True
