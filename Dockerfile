# syntax=docker/dockerfile:1

# System packages for local OCR and PDF work, shared by the full and the lite image:
#   tesseract-ocr   – OCR engine used by pytesseract and ocrmypdf
#   ghostscript     – required by ocrmypdf for PDF/PS operations
#   poppler-utils   – provides pdfinfo/pdftoppm used by pdf2image
#   wget            – used by ocr_language_manager to download tessdata files
#   qpdf, pdfcrack  – used by UPPPDF to guess an unknown password for a locked PDF (off by default)
# unpaper is left out on purpose: only `ocrmypdf --clean` needs it, which the app
# never uses, and it pulls in about 120 MB of video libraries.
ARG OCR_PACKAGES="tesseract-ocr tesseract-ocr-deu tesseract-ocr-fra fonts-dejavu-core ghostscript poppler-utils wget qpdf pdfcrack"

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

# Drop files that no code path of the app opens:
#   - Google API descriptions, except Drive v3, the only Google API the app calls
#   - the admin UI and API doc pages of the LiteLLM proxy server (only the SDK is used)
#   - debug symbols of compiled modules (*.libs stay as they are: their layout was
#     patched by auditwheel and strip can break it)
# The checks at the end fail the build if an update moves something the app needs.
RUN cd "$(python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')" \
    && find googleapiclient/discovery_cache/documents -type f ! -name "drive.v3.json" -delete \
    && rm -rf litellm/proxy/_experimental/out litellm/proxy/swagger litellm/proxy/scalar \
    && find . -name "*.so" -not -path "*.libs/*" -exec strip --strip-unneeded {} + \
    && python -c "from googleapiclient.discovery_cache import get_static_doc; assert get_static_doc('drive', 'v3')" \
    && python -c "import aiohttp, cryptography.fernet, litellm, lxml.etree, ocrmypdf, pikepdf, PIL.Image, psycopg, tiktoken, uvloop, zxingcpp"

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

# OCR tools (see OCR_PACKAGES at the top) and the PostgreSQL client for database backups.
ARG OCR_PACKAGES
RUN apt-get -o Acquire::Retries=5 update --error-on=any \
    && apt-get install -y --no-install-recommends ${OCR_PACKAGES} postgresql-client \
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
# Web server, worker, beat and an internal Redis in one container, run by a
# process supervisor, with SQLite in /data. See docs/SingleContainer.md.
#
# The image is assembled from scratch with one layer each for the system, the
# Python packages and the app, ordered by how rarely they change. An update of the
# app alone then only downloads the small last layer.

# onnxruntime for local CPU embeddings (EMBEDDING_PROVIDER=local) and text recognition of photos; wheels exist for amd64 and arm64.
FROM builder AS lite-venv
COPY requirements-local-ai.txt /build/
RUN pip install --no-cache-dir --no-compile "supervisor==4.3.0" -r requirements-local-ai.txt \
    && find /opt/venv -type d -name "__pycache__" -prune -exec rm -rf {} +

# No postgresql-client here: lite stores its data in SQLite.
FROM python:3.13.18-slim AS lite-system
ARG OCR_PACKAGES
RUN apt-get -o Acquire::Retries=5 update --error-on=any \
    && apt-get install -y --no-install-recommends ${OCR_PACKAGES} redis-server \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && for lang in eng deu fra osd; do tesseract --list-langs | grep -Fxq "$lang" || exit 1; done \
    && groupadd --gid 1000 docuelevate \
    && useradd --uid 1000 --gid 1000 --home-dir /data --no-create-home --shell /usr/sbin/nologin docuelevate \
    && mkdir -p /data /workdir

# Everything that changes with a release, laid out as it ends up in the image.
FROM runtime AS lite-app
COPY ./docker/lite/supervisord.conf /out/etc/docuelevate/supervisord.conf
COPY --chmod=0755 ./docker/lite/entrypoint.sh /out/usr/local/bin/docuelevate-lite
RUN cp -a /app /out/app

FROM scratch AS lite
WORKDIR /app
COPY --from=lite-system / /
COPY --from=lite-venv /opt/venv /opt/venv
COPY --from=lite-app /out/ /

# "FROM scratch" starts without the environment of the Python base image.
ENV PATH="/opt/venv/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin" \
    LANG=C.UTF-8 \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DOCUELEVATE_DATA_DIR=/data

VOLUME ["/data"]
EXPOSE 8000
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/diagnostic/healthz/ready', timeout=4)"

ENTRYPOINT ["/usr/local/bin/docuelevate-lite"]
CMD []

# ── Final stage: full image (default target, unchanged behaviour) ───────────
FROM runtime AS full
