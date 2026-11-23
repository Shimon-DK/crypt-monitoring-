FROM python:3.12-slim AS wheels
RUN apt-get update && apt-get install -y --no-install-recommends build-essential libpq-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY requirements.txt .
RUN pip wheel --no-cache-dir --wheel-dir=/wheels -r requirements.txt

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# Control socket не нужен HTTP-серверу и требует записи в read-only HOME.
ENV GUNICORN_CMD_ARGS=--no-control-socket
RUN apt-get update && apt-get install -y --no-install-recommends libpq5 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 app
WORKDIR /app
COPY --from=wheels /wheels /wheels
COPY requirements.txt .
RUN pip install --no-cache-dir --no-index --find-links=/wheels -r requirements.txt \
    && rm -rf /wheels
# Explicit source allowlist: .env, Git metadata and local environments stay outside.
COPY *.py ./
COPY config/ ./config/
COPY crypto/ ./crypto/
RUN mkdir staticfiles && chown app:app staticfiles
# Каталог расписания копируется в новый named volume с правами пользователя app.
RUN install -d -o app -g app -m 0750 /var/lib/celery
USER app
# Build-only placeholders satisfy settings validation; no runtime credentials needed.
# No database, Redis or external API can be reached during static collection.
RUN --network=none DJANGO_SECRET_KEY=static-build-unused \
    DJANGO_DEBUG=False EXCHANGE_PROVIDER=coingecko \
    POSTGRES_DB=unused POSTGRES_USER=unused POSTGRES_PASSWORD=unused \
    POSTGRES_HOST=127.0.0.1 POSTGRES_PORT=1 \
    CELERY_BROKER_URL=redis://127.0.0.1:1/0 \
    CELERY_RESULT_BACKEND=redis://127.0.0.1:1/1 \
    CELERY_SNAPSHOT_LOCK_URL=redis://127.0.0.1:1/2 \
    DJANGO_THROTTLE_CACHE_URL=redis://127.0.0.1:1/3 \
    python -B manage.py collectstatic --noinput --verbosity 0
EXPOSE 8000
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--access-logfile", "-", "--logger-class", "config.gunicorn_logging.SafeAccessLogger", "--access-logformat", "%(m)s %(U)s %(s)s %(B)s"]
