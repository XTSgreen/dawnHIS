"""认证路由：/api/v3/auth/"""

from django.urls import path

from apps.kernel.views import (
    DemoAccountsView,
    LoginView,
    LogoutView,
    MeView,
    RefreshView,
)

urlpatterns = [
    path("login", LoginView.as_view(), name="auth-login"),
    path("login/", LoginView.as_view(), name="auth-login-slash"),
    path("me", MeView.as_view(), name="auth-me"),
    path("me/", MeView.as_view(), name="auth-me-slash"),
    path("demo-accounts", DemoAccountsView.as_view(), name="auth-demo-accounts"),
    path("demo-accounts/", DemoAccountsView.as_view(), name="auth-demo-accounts-slash"),
    path("refresh", RefreshView.as_view(), name="auth-refresh"),
    path("refresh/", RefreshView.as_view(), name="auth-refresh-slash"),
    path("logout", LogoutView.as_view(), name="auth-logout"),
    path("logout/", LogoutView.as_view(), name="auth-logout-slash"),
]
