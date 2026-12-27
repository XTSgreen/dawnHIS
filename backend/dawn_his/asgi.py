"""ASGI 入口：供 uvicorn 承载 realtime SSE/长连接。"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dawn_his.settings")

_django_application = get_asgi_application()

from apps.realtime.asgi_views import RealtimeASGIApplication  # noqa: E402

application = RealtimeASGIApplication(_django_application)
