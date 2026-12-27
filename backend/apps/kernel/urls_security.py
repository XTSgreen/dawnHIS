"""等保安全路由：/api/v3/security/"""

from django.urls import path

from apps.kernel.views import (
    AuditChainHeadView,
    AuditVerifyView,
    BreakGlassActiveView,
    BreakGlassOpenView,
    BreakGlassRevokeView,
)

urlpatterns = [
    path("audit/verify", AuditVerifyView.as_view(), name="audit-verify"),
    path("audit/verify/", AuditVerifyView.as_view(), name="audit-verify-slash"),
    path("audit/head", AuditChainHeadView.as_view(), name="audit-head"),
    path("audit/head/", AuditChainHeadView.as_view(), name="audit-head-slash"),
    path("break-glass", BreakGlassOpenView.as_view(), name="break-glass-open"),
    path("break-glass/", BreakGlassOpenView.as_view(), name="break-glass-open-slash"),
    path("break-glass/active", BreakGlassActiveView.as_view(), name="break-glass-active"),
    path(
        "break-glass/active/",
        BreakGlassActiveView.as_view(),
        name="break-glass-active-slash",
    ),
    path(
        "break-glass/<uuid:grant_id>/revoke",
        BreakGlassRevokeView.as_view(),
        name="break-glass-revoke",
    ),
    path(
        "break-glass/<uuid:grant_id>/revoke/",
        BreakGlassRevokeView.as_view(),
        name="break-glass-revoke-slash",
    ),
]
