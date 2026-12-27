"""电子病历会诊与质控路由：/api/v3/emr/"""

from django.urls import path

from .views.archive_views import (
    ApproveUnfreezeView, FreezeArchiveView, LegalHoldCollectionView, LegalHoldReleaseView,
    ReleaseArchiveView, RequestUnfreezeView,
)
from .views.bi_views import BIExportJobDetailView, BIExportView, DirectorBIQueryView
from .views.consult_views import (
    CancelConsultView, CompleteConsultView, ConsultCollectionView, ConsultDetailView,
    RespondConsultView, ReviseConsultNoteView,
)
from .views.notes_views import (
    AmendNoteView, ListNoteVersionsView, NoteDetailView, NoteDiffView, NoteVersionByIdView,
    NoteVersionView, SaveNoteDraftView, SignNoteView, VerifySnapshotView,
)
from .views.quality_views import (
    ConfirmInfectionView, DefectAppealView, DefectCollectionView, DefectRectifyView,
    DismissInfectionView, ScanDefectsView, ScreenInfectionView,
)

urlpatterns = [
    # 病历草稿 / 签署 / 修订 / 版本 / 验签
    path("notes", SaveNoteDraftView.as_view(), name="emr-notes"),
    path("notes/drafts", SaveNoteDraftView.as_view(), name="emr-note-draft"),
    path("notes/drafts/", SaveNoteDraftView.as_view()),
    path("notes/draft", SaveNoteDraftView.as_view()),
    path("notes/draft/", SaveNoteDraftView.as_view()),
    path("notes/verify", VerifySnapshotView.as_view(), name="emr-note-verify"),
    path("notes/verify/", VerifySnapshotView.as_view()),
    path("notes/<uuid:note_id>", NoteDetailView.as_view(), name="emr-note-detail"),
    path("notes/<uuid:note_id>/", NoteDetailView.as_view()),
    path("notes/<uuid:note_id>/sign", SignNoteView.as_view(), name="emr-note-sign"),
    path("notes/<uuid:note_id>/amend", AmendNoteView.as_view(), name="emr-note-amend"),
    path("notes/<uuid:note_id>/verify", VerifySnapshotView.as_view(), name="emr-note-verify-by-id"),
    path("notes/<uuid:note_id>/diff", NoteDiffView.as_view(), name="emr-note-diff"),
    path("notes/<uuid:note_id>/versions", ListNoteVersionsView.as_view(), name="emr-note-versions"),
    path("notes/<uuid:note_id>/versions/<str:version_ref>", NoteVersionView.as_view(), name="emr-note-version"),
    path("note-versions/verify", VerifySnapshotView.as_view()),
    path("note-versions/<uuid:version_id>", NoteVersionByIdView.as_view(), name="emr-note-version-by-id"),
    path("note-versions/<uuid:version_id>/verify", VerifySnapshotView.as_view()),
    # 归档冻结 / 双审解冻 / 法律留置
    path("archives/freeze", FreezeArchiveView.as_view(), name="emr-archive-freeze"),
    path("archives/freeze/", FreezeArchiveView.as_view()),
    path("encounters/<uuid:encounter_id>/freeze", FreezeArchiveView.as_view()),
    path("archives/<uuid:archive_id>/unfreeze-requests", RequestUnfreezeView.as_view()),
    path("unfreeze-requests", RequestUnfreezeView.as_view(), name="emr-unfreeze-request"),
    path("unfreeze-requests/", RequestUnfreezeView.as_view()),
    path("archives/unfreeze-requests", RequestUnfreezeView.as_view()),
    path("unfreeze-requests/<uuid:request_id>/approve", ApproveUnfreezeView.as_view(),
         name="emr-unfreeze-approve"),
    path("archives/<uuid:archive_id>/release", ReleaseArchiveView.as_view(), name="emr-archive-release"),
    path("archives/release", ReleaseArchiveView.as_view()),
    path("legal-holds", LegalHoldCollectionView.as_view(), name="emr-legal-holds"),
    path("legal-holds/", LegalHoldCollectionView.as_view()),
    path("legal-holds/<uuid:hold_id>/release", LegalHoldReleaseView.as_view(), name="emr-legal-hold-release"),
    # 会诊协作
    path("consults", ConsultCollectionView.as_view(), name="emr-consults"),
    path("consults/", ConsultCollectionView.as_view()),
    path("consults/request", ConsultCollectionView.as_view()),
    path("consults/request/", ConsultCollectionView.as_view()),
    path("consults/<uuid:consult_id>", ConsultDetailView.as_view(), name="emr-consult-detail"),
    path("consults/<uuid:consult_id>/", ConsultDetailView.as_view()),
    path("consults/<uuid:consult_id>/respond", RespondConsultView.as_view(), name="emr-consult-respond"),
    path("consults/<uuid:consult_id>/revise-note", ReviseConsultNoteView.as_view(),
         name="emr-consult-revise-note"),
    path("consults/<uuid:consult_id>/notes/revise", ReviseConsultNoteView.as_view()),
    path("consults/<uuid:consult_id>/complete", CompleteConsultView.as_view(), name="emr-consult-complete"),
    path("consults/<uuid:consult_id>/cancel", CancelConsultView.as_view(), name="emr-consult-cancel"),
    # 质控 / 院感
    path("qc/scan", ScanDefectsView.as_view(), name="emr-qc-scan"),
    path("qc/defects", DefectCollectionView.as_view(), name="emr-qc-defects"),
    path("qc/defects/<uuid:defect_id>/rectify", DefectRectifyView.as_view(), name="emr-qc-rectify"),
    path("qc/defects/<uuid:defect_id>/review", DefectRectifyView.as_view()),
    path("qc/defects/<uuid:defect_id>/appeal", DefectAppealView.as_view(), name="emr-qc-appeal"),
    path("infection/screen", ScreenInfectionView.as_view(), name="emr-infection-screen"),
    path("infection/alerts/<uuid:alert_id>/confirm", ConfirmInfectionView.as_view(),
         name="emr-infection-confirm"),
    path("infection/alerts/<uuid:alert_id>/dismiss", DismissInfectionView.as_view()),
    # 院长 BI
    path("bi/query", DirectorBIQueryView.as_view(), name="emr-bi-query"),
    path("bi/query/", DirectorBIQueryView.as_view()),
    path("bi/export", BIExportView.as_view(), name="emr-bi-export"),
    path("bi/export/", BIExportView.as_view()),
    path("bi/exports", BIExportView.as_view()),
    path("bi/exports/<uuid:job_id>", BIExportJobDetailView.as_view(), name="emr-bi-export-detail"),
]
