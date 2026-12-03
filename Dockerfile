# syntax=docker/dockerfile:1
FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ITHUB_DATABASE_URL=sqlite:////data/ithub.db

WORKDIR /app

RUN groupadd --system ithub \
    && useradd --system --gid ithub --home-dir /app --shell /usr/sbin/nologin ithub \
    && mkdir -p /data \
    && chown ithub:ithub /data

# Install the package (templates and static files ship as package data).
COPY pyproject.toml README.md LICENSE MANIFEST.in ./
COPY src ./src
RUN pip install . && rm -rf src

# Migrations run from /app on every start (see docker-entrypoint.sh).
COPY alembic.ini ./
COPY migrations ./migrations
COPY --chmod=755 docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

USER ithub
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]

ENTRYPOINT ["docker-entrypoint.sh"]
# One worker: SQLite has a single writer and the outbox dispatcher runs in-process.
# Access logs are off because they record client IPs and query strings (PII).
CMD ["uvicorn", "ithub.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
