"""
Dawn HIS v3.0 根路由（洁净脚手架）。

当前提供：
  - /api/v3/health       健康检查（含数据库连通探针）
  - /api/v3/schema/      OpenAPI schema（drf-spectacular）
  - /api/v3/docs/        Swagger UI
后续模块按放行顺序挂载 /api/v3/... 与 /fhir/...
"""

from django.db import connection
from django.http import JsonResponse
from django.urls import include, path
from django.views.decorators.http import require_GET
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from dawn_his import __version__
from apps.gateway.views import (
    OrderDispenseWithBillingGateView, OrderPartialDispenseWithBillingGateView,
)


@require_GET
def health(request):
    """健康检查：执行 SELECT 1 验证数据库连通性。"""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        return JsonResponse(
            {
                "status": "ok",
                "service": "dawn-his",
                "version": __version__,
                "database": "ok",
            },
            status=200,
        )
    except Exception:
        return JsonResponse(
            {
                "status": "error",
                "service": "dawn-his",
                "version": __version__,
                "database": "unavailable",
            },
            status=503,
        )


urlpatterns = [
    path("api/v3/health", health, name="health"),
    path("api/v3/auth/", include("apps.kernel.urls_auth")),
    path("api/v3/meta/", include("apps.kernel.urls_meta")),
    path("api/v3/security/", include("apps.kernel.urls_security")),
    path("api/v3/kernel/", include("apps.kernel.urls_kernel")),
    path("api/v3/realtime/", include("apps.realtime.urls")),
    path("api/v3/patient-resource/", include("apps.patient_resource.urls")),
    path("api/v3/emr/", include("apps.emr.urls")),
    path(
        "api/v3/orders-med/orders/<uuid:order_id>/dispense",
        OrderDispenseWithBillingGateView.as_view(),
    ),
    path(
        "api/v3/orders-med/orders/<uuid:order_id>/partial-dispense",
        OrderPartialDispenseWithBillingGateView.as_view(),
    ),
    path("api/v3/orders-med/", include("apps.orders_med.urls")),
    path("api/v3/diagnostics/", include("apps.diagnostics.urls")),
    path("api/v3/billing/", include("apps.billing.urls")),
    path("api/v3/ai/", include("apps.ai_twin.urls")),
    path("api/v3/twin/", include("apps.ai_twin.urls_twin")),
    path("api/v3/research/", include("apps.interop_research.urls")),
    path("fhir/r4/", include("apps.interop_research.urls_fhir")),
    path("api/v3/hl7/", include("apps.interop_research.urls_hl7")),
    path("api/v3/gateway/", include("apps.gateway.urls")),
    path("api/v3/schema/", SpectacularAPIView.as_view(), name="schema"),
    path(
        "api/v3/docs/",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
]
