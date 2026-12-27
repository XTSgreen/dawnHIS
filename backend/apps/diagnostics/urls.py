"""模块 06 路由：/api/v3/diagnostics/"""

from django.urls import path

from .views.access_views import (
    AccessEvaluateView, DispatchCollectionView, EncounterLabTrendsView,
    FhirDetailView, FhirResourceView, FhirWriteView, ObjectCollectionView,
    ObjectDetailView, TrendView,
)
from .views.critical_views import (
    CriticalAckView, CriticalCloseView, CriticalCollectionView, CriticalDeliverView,
    CriticalEscalateView, CriticalIdentifyView, CriticalOverdueView,
)
from .views.external_views import (
    ExternalIngestView, ExternalSenderCollectionView, LisIngestView, PacsIngestView,
    StopFailureView, StopPropagationView, StopReceiptView,
)
from .views.report_views import (
    ImagingReportActionView, ImagingReportCollectionView, ImagingReportDetailView,
    LabReportActionView, LabReportCollectionView, LabReportDetailView,
)
from .views.specimen_views import (
    SpecimenActionView, SpecimenCollectionView, SpecimenDetailView,
)

urlpatterns = [
    # 标本与派发
    path("specimens", SpecimenCollectionView.as_view(), name="diag-specimens"),
    path("specimens/<uuid:specimen_id>", SpecimenDetailView.as_view(), name="diag-specimen-detail"),
    path("specimens/<uuid:specimen_id>/<str:action>", SpecimenActionView.as_view(),
         name="diag-specimen-action"),
    path("dispatch", DispatchCollectionView.as_view(), name="diag-dispatch"),
    # 报告
    path("reports/lab", LabReportCollectionView.as_view(), name="diag-lab-reports"),
    path("reports/lab/<uuid:report_id>", LabReportDetailView.as_view(), name="diag-lab-detail"),
    path("reports/lab/<uuid:report_id>/<str:action>", LabReportActionView.as_view(),
         name="diag-lab-action"),
    path("reports/imaging", ImagingReportCollectionView.as_view(), name="diag-imaging-reports"),
    path("reports/imaging/<uuid:report_id>", ImagingReportDetailView.as_view(),
         name="diag-imaging-detail"),
    path("reports/imaging/<uuid:report_id>/<str:action>", ImagingReportActionView.as_view(),
         name="diag-imaging-action"),
    # 外部 LIS/PACS 入站与停嘱传播
    path("external/senders", ExternalSenderCollectionView.as_view(), name="diag-ext-senders"),
    path("external/ingest", ExternalIngestView.as_view(), name="diag-ext-ingest"),
    path("external/lis/ingest", LisIngestView.as_view(), name="diag-lis-ingest"),
    path("external/pacs/ingest", PacsIngestView.as_view(), name="diag-pacs-ingest"),
    path("stop-propagations", StopPropagationView.as_view(), name="diag-stop-propagations"),
    path("stop-propagations/receipt", StopReceiptView.as_view(), name="diag-stop-receipt"),
    path("stop-propagations/failure", StopFailureView.as_view(), name="diag-stop-failure"),
    path("stop-propagations/<uuid:stop_id>/receipt", StopReceiptView.as_view(),
         name="diag-stop-receipt-id"),
    path("stop-propagations/<uuid:stop_id>/failure", StopFailureView.as_view(),
         name="diag-stop-failure-id"),
    # 危急值
    path("critical-values/identify", CriticalIdentifyView.as_view(), name="diag-critical-identify"),
    path("critical-values/escalate-overdue", CriticalOverdueView.as_view(),
         name="diag-critical-overdue"),
    path("critical-values", CriticalCollectionView.as_view(), name="diag-critical-list"),
    path("critical-values/<uuid:delivery_id>/deliver", CriticalDeliverView.as_view(),
         name="diag-critical-deliver"),
    path("critical-values/<uuid:delivery_id>/acknowledge", CriticalAckView.as_view(),
         name="diag-critical-ack"),
    path("critical-values/<uuid:delivery_id>/ack", CriticalAckView.as_view(),
         name="diag-critical-ack-alias"),
    path("critical-values/<uuid:delivery_id>/escalate", CriticalEscalateView.as_view(),
         name="diag-critical-escalate"),
    path("critical-values/<uuid:delivery_id>/close", CriticalCloseView.as_view(),
         name="diag-critical-close"),
    # 统一对象访问（REST 六入口）
    path("objects", ObjectCollectionView.as_view(), name="diag-objects"),
    path("objects/<str:resource_type>/<str:object_id>", ObjectDetailView.as_view(),
         name="diag-object-detail"),
    path("trend", TrendView.as_view(), name="diag-trend"),
    path("access/evaluate", AccessEvaluateView.as_view(), name="diag-access-evaluate"),
    # 检验趋势只读接口
    path("encounters/<uuid:encounter_id>/lab-trends",
         EncounterLabTrendsView.as_view(), name="diag-encounter-lab-trends"),
    # FHIR 适配读写
    path("fhir/write", FhirWriteView.as_view(), name="diag-fhir-write"),
    path("fhir/<str:resource_type>", FhirResourceView.as_view(), name="diag-fhir-resource"),
    path("fhir/<str:resource_type>/<str:resource_id>", FhirDetailView.as_view(),
         name="diag-fhir-detail"),
]
