"""组合根路由：/api/v3/gateway/"""

from django.urls import path

from .views import (
    AiInvokeView,
    DispenseWithBillingGateView,
    GatewayPluginApplyDraftView,
    GatewayPluginRunView,
    PatientContextView,
    ResearchNlCohortView,
    WorkerTickView,
    WorkstationSummaryView,
)

urlpatterns = [
    path("dispense-with-billing-gate", DispenseWithBillingGateView.as_view(),
         name="gateway-dispense-with-billing-gate"),
    path("dispense-with-billing-gate/", DispenseWithBillingGateView.as_view(),
         name="gateway-dispense-with-billing-gate-slash"),
    path("ai-invoke", AiInvokeView.as_view(), name="gateway-ai-invoke"),
    path("ai-invoke/", AiInvokeView.as_view(), name="gateway-ai-invoke-slash"),
    path("research-nl-cohort", ResearchNlCohortView.as_view(),
         name="gateway-research-nl-cohort"),
    path("research-nl-cohort/", ResearchNlCohortView.as_view(),
         name="gateway-research-nl-cohort-slash"),
    path("patient-context", PatientContextView.as_view(),
         name="gateway-patient-context"),
    path("patient-context/", PatientContextView.as_view(),
         name="gateway-patient-context-slash"),
    path("workstation-summary", WorkstationSummaryView.as_view(),
         name="gateway-workstation-summary"),
    path("workstation-summary/", WorkstationSummaryView.as_view(),
         name="gateway-workstation-summary-slash"),
    path("worker/tick", WorkerTickView.as_view(), name="gateway-worker-tick"),
    path("worker/tick/", WorkerTickView.as_view(), name="gateway-worker-tick-slash"),
    path("plugins/<uuid:plugin_id>/run", GatewayPluginRunView.as_view(),
         name="gateway-plugin-run"),
    path("plugins/<uuid:plugin_id>/run/", GatewayPluginRunView.as_view(),
         name="gateway-plugin-run-slash"),
    path("plugins/<uuid:plugin_id>/apply-draft", GatewayPluginApplyDraftView.as_view(),
         name="gateway-plugin-apply-draft"),
    path("plugins/<uuid:plugin_id>/apply-draft/", GatewayPluginApplyDraftView.as_view(),
         name="gateway-plugin-apply-draft-slash"),
]
