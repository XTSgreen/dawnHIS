"""模块 09 路由：科研队列/导出、FHIR R4 与 HL7 v2.5.1。"""

from __future__ import annotations

from django.urls import path

from .views.fhir_views import (
    FhirActionView, FhirCreateView, FhirEverythingView, FhirResourceView,
    FhirSearchView,
)
from .views.hl7_views import (
    HL7AckView, HL7IngestView, HL7MessageCollectionView, HL7MessageDetailView,
    HL7QuarantineReviewView, HL7RawView, HL7RetryView,
)
from .views.research_views import (
    CohortActionView, CohortCollectionView, CohortDetailView, CohortPreviewView,
    ExportApproveView, ExportCollectionView, ExportDetailView, ExportDownloadView,
    ExportExecuteView, ExportPurgeView, ExportTokenView,
)

urlpatterns = [
    path("cohorts", CohortCollectionView.as_view(), name="research-cohorts"),
    path("cohorts/", CohortCollectionView.as_view()),
    path("cohorts/<uuid:cohort_id>", CohortDetailView.as_view(), name="research-cohort-detail"),
    path("cohorts/<uuid:cohort_id>/", CohortDetailView.as_view()),
    path("cohorts/<uuid:cohort_id>/<str:action>", CohortActionView.as_view(),
         name="research-cohort-action"),
    path("cohorts/<uuid:cohort_id>/<str:action>/", CohortActionView.as_view()),
    path("cohorts/<uuid:cohort_id>/preview", CohortPreviewView.as_view(),
         name="research-cohort-preview"),
    path("cohorts/<uuid:cohort_id>/preview/", CohortPreviewView.as_view()),
    path("preview", CohortPreviewView.as_view(), name="research-preview"),
    path("preview/", CohortPreviewView.as_view()),
    path("cohorts/build", CohortCollectionView.as_view()),
    path("exports", ExportCollectionView.as_view(), name="research-exports"),
    path("exports/", ExportCollectionView.as_view()),
    path("exports/<uuid:export_id>", ExportDetailView.as_view(), name="research-export-detail"),
    path("exports/<uuid:export_id>/", ExportDetailView.as_view()),
    path("exports/<uuid:export_id>/approve", ExportApproveView.as_view(),
         name="research-export-approve"),
    path("exports/<uuid:export_id>/approve/", ExportApproveView.as_view()),
    path("exports/<uuid:export_id>/execute", ExportExecuteView.as_view(),
         name="research-export-execute"),
    path("exports/<uuid:export_id>/execute/", ExportExecuteView.as_view()),
    path("exports/<uuid:export_id>/download", ExportDownloadView.as_view(),
         name="research-export-download"),
    path("exports/<uuid:export_id>/download/", ExportDownloadView.as_view()),
    path("exports/<uuid:export_id>/token", ExportTokenView.as_view(),
         name="research-export-token"),
    path("exports/<uuid:export_id>/download-token", ExportTokenView.as_view(),
         name="research-export-download-token"),
    path("exports/<uuid:export_id>/purge", ExportPurgeView.as_view(),
         name="research-export-purge"),
    path("exports/<uuid:export_id>/purge/", ExportPurgeView.as_view()),
    path("exports/purge", ExportPurgeView.as_view(), name="research-export-purge-expired"),
    path("exports/purge/", ExportPurgeView.as_view()),
]

fhir_urlpatterns = [
    path("<str:resource_type>", FhirSearchView.as_view(), name="fhir-search"),
    path("<str:resource_type>/", FhirSearchView.as_view()),
    path("<str:resource_type>/<str:resource_id>", FhirResourceView.as_view(),
         name="fhir-resource"),
    path("<str:resource_type>/<str:resource_id>/", FhirResourceView.as_view()),
    path("<str:resource_type>/<str:resource_id>/<str:action>", FhirActionView.as_view(),
         name="fhir-action"),
    path("<str:resource_type>/<str:resource_id>/<str:action>/", FhirActionView.as_view()),
]

hl7_urlpatterns = [
    path("messages", HL7IngestView.as_view(), name="hl7-messages"),
    path("messages/", HL7IngestView.as_view()),
    path("ingest", HL7IngestView.as_view(), name="hl7-ingest"),
    path("ingest/", HL7IngestView.as_view()),
    path("receive", HL7IngestView.as_view(), name="hl7-receive"),
    path("receive/", HL7IngestView.as_view()),
    path("inbox", HL7MessageCollectionView.as_view(), name="hl7-inbox"),
    path("inbox/", HL7MessageCollectionView.as_view()),
    path("inbox/<uuid:inbox_id>", HL7MessageDetailView.as_view(), name="hl7-inbox-detail"),
    path("inbox/<uuid:inbox_id>/", HL7MessageDetailView.as_view()),
    path("inbox/<uuid:inbox_id>/raw", HL7RawView.as_view(), name="hl7-inbox-raw"),
    path("inbox/<uuid:inbox_id>/raw/", HL7RawView.as_view()),
    path("inbox/<uuid:inbox_id>/retry", HL7RetryView.as_view(), name="hl7-inbox-retry"),
    path("inbox/<uuid:inbox_id>/retry/", HL7RetryView.as_view()),
    path("inbox/<uuid:inbox_id>/review", HL7QuarantineReviewView.as_view(),
         name="hl7-inbox-review"),
    path("inbox/<uuid:inbox_id>/review/", HL7QuarantineReviewView.as_view()),
    path("inbox/<uuid:inbox_id>/ack", HL7AckView.as_view(), name="hl7-inbox-ack"),
    path("inbox/<uuid:inbox_id>/ack/", HL7AckView.as_view()),
]
