"""模块 04 电子病历会诊与质控唯一公开门面。"""

from __future__ import annotations

from dawn_his.exceptions import DomainError

from .services.amendments import amend_note, diff_note_versions
from .services.archive_service import (
    approve_unfreeze,
    freeze_after_window,
    freeze_archive,
    register_legal_hold,
    release_archive,
    release_legal_hold,
    request_unfreeze,
)
from .services.bi import (
    ALLOWED_BI_ROLES,
    BI_METRICS,
    director_bi_query,
    get_bi_export_job,
    process_bi_export_jobs,
    request_bi_export,
)
from .services.common import CONSULT_SCOPE_DEFAULT
from .services.consults import (
    authorize_consult_write,
    cancel_consult,
    complete_consult,
    expire_consult_timeouts,
    expire_consultations,
    expire_consults,
    get_consult,
    has_active_consult_grant,
    request_consult,
    respond_consult,
    revise_consult_note,
)
from .services.infection import (
    confirm_infection_report,
    dismiss_infection_alert,
    screen_infection,
)
from .services.notes import (
    get_note_version,
    list_note_versions,
    save_note_draft,
    sign_note,
    verify_note_snapshot,
)
from .services.quality import (
    appeal_defect,
    list_defects,
    rectify_defect,
    scan_emr_defects,
)

# 兼容语义别名（门面稳定命名）
compare_note_versions = diff_note_versions
create_legal_hold = register_legal_hold
place_legal_hold = register_legal_hold
freeze_medical_record_archive = freeze_archive
request_archive_unfreeze = request_unfreeze
refreeze_expired_windows = freeze_after_window
freeze_expired_unfreezes = freeze_after_window
write_consult_note = revise_consult_note
confirm_infection_alert = confirm_infection_report
screen_infections = screen_infection
scan_qc_defects = scan_emr_defects
review_defect = rectify_defect
bi_query = director_bi_query
export_bi = request_bi_export

__all__ = [
    "ALLOWED_BI_ROLES", "BI_METRICS", "CONSULT_SCOPE_DEFAULT", "DomainError",
    "amend_note", "appeal_defect", "approve_unfreeze", "authorize_consult_write",
    "bi_query", "cancel_consult", "compare_note_versions", "complete_consult",
    "confirm_infection_alert", "confirm_infection_report", "create_legal_hold",
    "diff_note_versions", "director_bi_query", "dismiss_infection_alert",
    "expire_consult_timeouts", "expire_consultations", "expire_consults", "export_bi",
    "freeze_after_window", "freeze_archive", "freeze_expired_unfreezes",
    "freeze_medical_record_archive", "get_bi_export_job", "get_consult", "get_note_version",
    "has_active_consult_grant", "list_defects", "list_note_versions", "place_legal_hold",
    "process_bi_export_jobs", "rectify_defect", "refreeze_expired_windows",
    "register_legal_hold", "release_archive", "release_legal_hold",
    "request_archive_unfreeze", "request_bi_export", "request_consult", "request_unfreeze",
    "respond_consult", "review_defect", "revise_consult_note", "save_note_draft",
    "scan_emr_defects", "scan_qc_defects", "screen_infection", "screen_infections",
    "sign_note", "verify_note_snapshot", "write_consult_note",

    "create_clinical_document", "get_clinical_doc_ref", "get_condition_refs", "map_to_fhir_condition", "map_to_fhir_document", "search_clinical_docs",]

from .services.interop_bridge import (  # noqa: E402,F401
    create_clinical_document, get_clinical_doc_ref, get_condition_refs,
    map_to_fhir_condition, map_to_fhir_document, search_clinical_docs,
)
