# ============================================================
# Dawn HIS v3.0 后端镜像
# 轻量 python:3.13-slim，非 root 用户 dawn，同时兼容：
#   - gunicorn 承载业务 API（dawn_his.wsgi:application，8000）
#   - uvicorn 承载 realtime ASGI/SSE（dawn_his.asgi:application，8001）
# ============================================================

FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv/app

COPY requirements.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN addgroup --system dawn \
    && adduser --system --ingroup dawn --no-create-home dawn \
    && chown -R dawn:dawn /srv/app
USER dawn

EXPOSE 8000 8001

CMD ["gunicorn", "dawn_his.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--timeout", "60", "--no-control-socket"]
