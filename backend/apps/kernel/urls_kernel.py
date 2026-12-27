"""内核路由：/api/v3/kernel/"""

from django.urls import path

from apps.kernel.views import (
    EventCommitView,
    EventsStreamView,
    StaffListView,
    StateAsOfView,
    WorkstationConfigView,
)

urlpatterns = [
    path("staff", StaffListView.as_view(), name="kernel-staff-list"),
    path("staff/", StaffListView.as_view(), name="kernel-staff-list-slash"),
    path(
        "workstations/<str:role>",
        WorkstationConfigView.as_view(),
        name="kernel-workstation-config",
    ),
    path(
        "workstations/<str:role>/",
        WorkstationConfigView.as_view(),
        name="kernel-workstation-config-slash",
    ),
    path("state/as-of", StateAsOfView.as_view(), name="kernel-state-as-of"),
    path("state/as-of/", StateAsOfView.as_view(), name="kernel-state-as-of-slash"),
    path("events/commit", EventCommitView.as_view(), name="kernel-events-commit"),
    path("events/commit/", EventCommitView.as_view(), name="kernel-events-commit-slash"),
    path(
        "events/streams/<str:stream_id>",
        EventsStreamView.as_view(),
        name="kernel-events-stream",
    ),
    path(
        "events/streams/<str:stream_id>/",
        EventsStreamView.as_view(),
        name="kernel-events-stream-slash",
    ),
]
