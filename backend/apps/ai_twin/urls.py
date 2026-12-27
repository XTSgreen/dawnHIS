"""模块 08 路由：/api/v3/ai/"""

from django.urls import path

from .views.ai_views import (
    CircuitDetailView, CircuitProbeCompleteView, CircuitProbeView, CircuitRecoverView,
    CircuitSignalView, GuardrailContextView, GuardrailPostCheckView,
    GuardrailPreCheckView, InvocationCollectionView, InvocationConfirmView,
    InvocationDetailView, InvocationEvaluateView, SlotActionView,
    SlotCollectionView, SlotDetailView,
)
from .views.plugin_views import (
    PluginCollectionView, PluginDetailView, PluginGenerateView,
    PluginPreviewView, PluginPromoteView, PluginRestoreView, PluginTripView,
)

urlpatterns = [
    path("slots", SlotCollectionView.as_view(), name="ai-slots"),
    path("slots/<str:slot_key>", SlotDetailView.as_view(), name="ai-slot-detail"),
    path("slots/<str:slot_key>/<str:action>", SlotActionView.as_view(),
         name="ai-slot-action"),
    path("invocations", InvocationCollectionView.as_view(), name="ai-invocations"),
    path("invocations/<uuid:invocation_id>", InvocationDetailView.as_view(),
         name="ai-invocation-detail"),
    path("invocations/<uuid:invocation_id>/confirm", InvocationConfirmView.as_view(),
         name="ai-invocation-confirm"),
    path("invocations/<uuid:invocation_id>/evaluate", InvocationEvaluateView.as_view(),
         name="ai-invocation-evaluate"),
    path("guardrails/pre-check", GuardrailPreCheckView.as_view(),
         name="ai-guardrail-pre-check"),
    path("guardrails/post-check", GuardrailPostCheckView.as_view(),
         name="ai-guardrail-post-check"),
    path("guardrails/context-check", GuardrailContextView.as_view(),
         name="ai-guardrail-context-check"),
    path("circuits/<str:slot_key>", CircuitDetailView.as_view(), name="ai-circuit-detail"),
    path("circuits/<str:slot_key>/signal", CircuitSignalView.as_view(),
         name="ai-circuit-signal"),
    path("circuits/<str:slot_key>/probe", CircuitProbeView.as_view(),
         name="ai-circuit-probe"),
    path("circuits/<str:slot_key>/probe/complete", CircuitProbeCompleteView.as_view(),
         name="ai-circuit-probe-complete"),
    path("circuits/<str:slot_key>/recover", CircuitRecoverView.as_view(),
         name="ai-circuit-recover"),
    path("plugins", PluginCollectionView.as_view(), name="ai-plugins"),
    path("plugins/generate", PluginGenerateView.as_view(),
         name="ai-plugin-generate"),
    path("plugins/<uuid:plugin_id>", PluginDetailView.as_view(),
         name="ai-plugin-detail"),
    path("plugins/<uuid:plugin_id>/preview", PluginPreviewView.as_view(),
         name="ai-plugin-preview"),
    path("plugins/<uuid:plugin_id>/promote", PluginPromoteView.as_view(),
         name="ai-plugin-promote"),
    path("plugins/<uuid:plugin_id>/trip", PluginTripView.as_view(),
         name="ai-plugin-trip"),
    path("plugins/<uuid:plugin_id>/restore", PluginRestoreView.as_view(),
         name="ai-plugin-restore"),
]
