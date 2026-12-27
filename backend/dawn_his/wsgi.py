"""WSGI 入口：供 gunicorn 承载业务 API。"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dawn_his.settings")

application = get_wsgi_application()
