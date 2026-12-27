"""统一契约路由：/api/v3/meta/"""

from django.urls import path

from apps.kernel.views import ContractsView

urlpatterns = [
    path("contracts", ContractsView.as_view(), name="meta-contracts"),
    path("contracts/", ContractsView.as_view(), name="meta-contracts-slash"),
]
