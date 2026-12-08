# Official Playwright image: Python + Chromium + system deps (multi-arch: amd64 / arm64).
# Keep the tag in sync with the playwright version pinned in pyproject.toml.
FROM mcr.microsoft.com/playwright/python:v1.65.3-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    ETIMAD_HOME=/app

WORKDIR /app

COPY pyproject.toml README.md ./
COPY etimad_monitor ./etimad_monitor
RUN pip install -e ".[dev]"

COPY config ./config
COPY tests ./tests

# Runtime data lives in mounted volumes (see docker-compose.yml), never in the image.
RUN mkdir -p data logs

# Chromium is used only to read the public tender details page (it answers 403 to plain HTTP clients).
ENTRYPOINT ["python", "-m", "etimad_monitor.web.app", "--host", "0.0.0.0", "--port", "8000"]
