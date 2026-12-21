# syntax=docker/dockerfile:1

# ── Stage 1: Python dependency builder ──────────────────────────────────────
# Use the same slim variant as the runtime to keep Python versions in sync.
# build-essential + libffi-dev cover the few packages (e.g. cryptography) that
# need a C compiler; they are discarded after this stage.
FROM python:3.13.18-slim AS builder

WORKDIR /build

RUN apt-get -o Acquire::Retries=5 update --error-on=any \
    && apt-get install -y --no-install-recommends \
        build-essential \
        libffi-dev \
    && rm -rf /var/lib/apt/lists/*

# Create an isolated virtual environment so only installed packages are copied
# to the runtime image (no pip, setuptools, or other builder artefacts).
RUN python -m venv /opt/venv

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

COPY requirements.txt /build/
# Keep dependency failures fatal and verify the entry points used by Kubernetes.
# Only cache cleanup is best-effort.
RUN pip install --no-cache-dir -r requirements.txt \
    && command -v uvicorn \
    && command -v celery \
    && find /opt/venv -type f -name "*.pyc" -delete \
    && (find /opt/venv -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true)

# ── Stage 2: Frontend asset builder ─────────────────────────────────────────
# Compiles Tailwind CSS (a devDependency) into the minified styles.css.
# npm ci installs ALL deps (including devDependencies) so the tailwindcss CLI
# is available; using --omit=dev would cause 'tailwindcss: not found'.
# Static output, so it is built once on the build machine, not per platform.
FROM --platform=$BUILDPLATFORM node:22.23.5-slim AS frontend-builder

# A clean installation must tolerate short registry/network interruptions.
# Limiting sockets also avoids overwhelming small self-hosted Docker hosts.
ENV NPM_CONFIG_FETCH_RETRIES=5 \
    NPM_CONFIG_FETCH_RETRY_MINTIMEOUT=10000 \
    NPM_CONFIG_FETCH_RETRY_MAXTIMEOUT=120000 \
    NPM_CONFIG_MAXSOCKETS=5

WORKDIR /frontend

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY frontend/ ./
RUN npm run build

# ── Stage 4: Documentation builder ──────────────────────────────────────────
FROM --platform=$BUILDPLATFORM python:3.13.18-slim AS docs-builder

WORKDIR /docs

# Install MkDocs Material and its dependencies
COPY docs/requirements.txt /docs/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Copy documentation sources
COPY docs /docs/docs
COPY mkdocs.yml /docs/mkdocs.yml

# Build the static documentation site
RUN mkdocs build --config-file /docs/mkdocs.yml --site-dir /docs/docs_build

# ── Stage 5: Runtime image ───────────────────────────────────────────────────
FROM python:3.13.18-slim AS runtime

WORKDIR /app

# Copy only the pre-built virtual environment from the builder
COPY --from=builder /opt/venv /opt/venv

# Install system-level OCR tools required for local OCR workflows:
#   tesseract-ocr   – OCR engine used by pytesseract and ocrmypdf
#   ghostscript     – required by ocrmypdf for PDF/PS operations
#   poppler-utils   – provides pdfinfo/pdftoppm used by pdf2image
#   unpaper         – optional deskewing pre-processor used by ocrmypdf
#   wget            – used by ocr_language_manager to download tessdata files
RUN apt-get -o Acquire::Retries=5 update --error-on=any \
    && apt-get install -y --no-install-recommends \
        tesseract-ocr \
        tesseract-ocr-deu \
        tesseract-ocr-fra \
        fonts-dejavu-core \
        ghostscript \
        poppler-utils \
        postgresql-client \
        unpaper \
        wget \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Workers need these languages before any API startup downloads can run.
RUN for lang in eng deu fra osd; do tesseract --list-langs | grep -Fxq "$lang" || exit 1; done

# Copy application code
COPY ./app /app/app
COPY ./frontend /app/frontend
COPY ./migrations /app/migrations
COPY ./alembic.ini /app/alembic.ini
COPY ./LICENSE /app/LICENSE
COPY ./docker/compose-entrypoint.sh /usr/local/bin/docuelevate-compose-entrypoint

# Copy build metadata files (generated at build time)
COPY ./VERSION /app/VERSION
COPY ./BUILD_DATE /app/BUILD_DATE
COPY ./GIT_SHA /app/GIT_SHA
COPY ./RUNTIME_INFO /app/RUNTIME_INFO

# Copy the pre-built MkDocs documentation site (served at /help)
COPY --from=docs-builder /docs/docs_build /app/docs_build

# Copy the compiled Tailwind CSS (built in the frontend-builder stage)
COPY --from=frontend-builder /frontend/static/styles.css /app/frontend/static/styles.css

# Create necessary runtime directories in a single layer
RUN mkdir -p /app/runtime_info /workdir \
    && chmod 0755 /usr/local/bin/docuelevate-compose-entrypoint

# Set environment variables
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Expose the port the app runs on
EXPOSE 8000

# Default command
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

# ── Stage 6: Lite image (one container) ─────────────────────────────────────
# Build with: docker build --target lite -t docuelevate:lite .
# Adds an internal Redis and a process supervisor to the runtime image so that
# web server, worker and beat run in one container with SQLite in /data.
# See docs/SingleContainer.md.
FROM runtime AS lite

# onnxruntime for local CPU embeddings (EMBEDDING_PROVIDER=local); wheels exist for amd64 and arm64.
COPY requirements-local-ai.txt /tmp/requirements-local-ai.txt
RUN apt-get -o Acquire::Retries=5 update --error-on=any \
    && apt-get install -y --no-install-recommends redis-server \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir "supervisor==4.3.0" \
    && pip install --no-cache-dir -r /tmp/requirements-local-ai.txt \
    && rm /tmp/requirements-local-ai.txt \
    && groupadd --gid 1000 docuelevate \
    && useradd --uid 1000 --gid 1000 --home-dir /data --no-create-home --shell /usr/sbin/nologin docuelevate \
    && mkdir -p /etc/docuelevate /data

COPY ./docker/lite/supervisord.conf /etc/docuelevate/supervisord.conf
COPY --chmod=0755 ./docker/lite/entrypoint.sh /usr/local/bin/docuelevate-lite

ENV DOCUELEVATE_DATA_DIR=/data

VOLUME ["/data"]
EXPOSE 8000
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/diagnostic/healthz/ready', timeout=4)"

ENTRYPOINT ["/usr/local/bin/docuelevate-lite"]
CMD []

# ── Final stage: full image (default target, unchanged behaviour) ───────────
FROM runtime AS full
