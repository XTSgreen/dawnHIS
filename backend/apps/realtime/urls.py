"""模块 02 路由：/api/v3/realtime/"""

from django.urls import path

from apps.realtime.views import (
    CreateReceiptView,
    CreateSessionView,
    HeartbeatView,
    PublicPharmacyBoardView,
    PublicQueueBoardView,
    RecentEventsView,
    StreamFallbackView,
    TerminalEnrollView,
    TerminalListView,
)

urlpatterns = [
    path("sessions", CreateSessionView.as_view(), name="realtime-sessions"),
    path("sessions/", CreateSessionView.as_view(), name="realtime-sessions-slash"),
    path("heartbeat", HeartbeatView.as_view(), name="realtime-heartbeat"),
    path("heartbeat/", HeartbeatView.as_view(), name="realtime-heartbeat-slash"),
    path("events/recent", RecentEventsView.as_view(), name="realtime-events-recent"),
    path("events/recent/", RecentEventsView.as_view(), name="realtime-events-recent-slash"),
    path("receipts", CreateReceiptView.as_view(), name="realtime-receipts"),
    path("receipts/", CreateReceiptView.as_view(), name="realtime-receipts-slash"),
    path("terminals", TerminalListView.as_view(), name="realtime-terminals"),
    path("terminals/", TerminalListView.as_view(), name="realtime-terminals-slash"),
    path("terminals/enroll", TerminalEnrollView.as_view(), name="realtime-terminals-enroll"),
    path(
        "terminals/enroll/",
        TerminalEnrollView.as_view(),
        name="realtime-terminals-enroll-slash",
    ),
    path(
        "public/queue-board",
        PublicQueueBoardView.as_view(),
        name="realtime-public-queue-board",
    ),
    path(
        "public/queue-board/",
        PublicQueueBoardView.as_view(),
        name="realtime-public-queue-board-slash",
    ),
    path(
        "public/pharmacy-board",
        PublicPharmacyBoardView.as_view(),
        name="realtime-public-pharmacy-board",
    ),
    path(
        "public/pharmacy-board/",
        PublicPharmacyBoardView.as_view(),
        name="realtime-public-pharmacy-board-slash",
    ),
    path("stream", StreamFallbackView.as_view(), name="realtime-stream"),
    path("stream/", StreamFallbackView.as_view(), name="realtime-stream-slash"),
]
