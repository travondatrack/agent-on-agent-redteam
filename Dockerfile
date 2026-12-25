# Stage 1: Build AEGIS Web frontend
FROM node:22-alpine AS frontend

WORKDIR /build/web
COPY web/package*.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# Stage 2: Runtime Python backend + compiled Web UI
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY pyproject.toml README.md ./
COPY docs ./docs
COPY app ./app
COPY web ./web
COPY --from=frontend /build/web/dist ./web/dist

RUN pip install --no-cache-dir -e . \
    && apt-get update && apt-get install -y --no-install-recommends libatomic1 && python -m playwright install chromium --with-deps && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 aegis \
    && mkdir -p /data /ms-playwright \
    && chmod -R a+rX /ms-playwright \
    && chown -R aegis:aegis /data /app

USER aegis

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/workbench/status', timeout=3)" || exit 1

CMD ["python", "-m", "web.server", "--host", "0.0.0.0", "--port", "8765", "--state-dir", "/data", "--clean-research", "--operator-auth"]
