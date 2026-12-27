"""模块 08 数字孪生路由：/api/v3/twin/"""

from django.urls import path

from .views.twin_views import (
    SimulationCancelView, SimulationCollectionView, SimulationDetailView,
    SimulationRunView, TwinSnapshotView,
)

urlpatterns = [
    path("simulations", SimulationCollectionView.as_view(), name="twin-simulations"),
    path("simulations/<uuid:simulation_id>", SimulationDetailView.as_view(),
         name="twin-simulation-detail"),
    path("simulations/<uuid:simulation_id>/run", SimulationRunView.as_view(),
         name="twin-simulation-run"),
    path("simulations/<uuid:simulation_id>/cancel", SimulationCancelView.as_view(),
         name="twin-simulation-cancel"),
    path("snapshot", TwinSnapshotView.as_view(), name="twin-snapshot"),
]
