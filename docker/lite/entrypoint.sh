#!/bin/sh
# DocuElevate lite: one container, one volume (/data).
#
# Prepares /data, generates secrets on first start, creates the database and
# hands over to supervisord, which starts Redis (internal only), the web/API
# server, one Celery worker for all queues, and Celery Beat.
#
# Started as root (the default on NAS systems), all processes run as the
# "docuelevate" user with PUID:PGID (default 1000:1000). Started with --user,
# everything runs as that user and /data must already be writable by it.
set -eu

DATA_DIR="${DOCUELEVATE_DATA_DIR:-/data}"
export DOCUELEVATE_DATA_DIR="$DATA_DIR"
SECRETS_DIR="$DATA_DIR/secrets"

log() { echo "[docuelevate-lite] $*" >&2; }

run_as_root=false
if [ "$(id -u)" = "0" ]; then
  run_as_root=true
  PUID="${PUID:-1000}"
  PGID="${PGID:-1000}"
  [ "$(id -g docuelevate)" = "$PGID" ] || groupmod -o -g "$PGID" docuelevate
  [ "$(id -u docuelevate)" = "$PUID" ] || usermod -o -u "$PUID" docuelevate
fi

as_app() {
  if [ "$run_as_root" = true ]; then
    setpriv --reuid="$PUID" --regid="$PGID" --clear-groups -- "$@"
  else
    "$@"
  fi
}

# ── /data layout and ownership ──────────────────────────────────────────────
mkdir -p "$SECRETS_DIR" "$DATA_DIR/db" "$DATA_DIR/workdir"
chmod 0700 "$SECRETS_DIR"
if [ "$run_as_root" = true ] && [ "$(stat -c '%u:%g' "$DATA_DIR")" != "$PUID:$PGID" ]; then
  # Only when the owner is wrong, so large volumes start quickly.
  log "setting owner of $DATA_DIR to $PUID:$PGID"
  chown -R "$PUID:$PGID" "$DATA_DIR"
fi

# ── Secrets: generated once, kept in /data, never baked into the image ──────
secret_file() {
  # $1 = file name, $2 = number of random bytes; prints the secret.
  file="$SECRETS_DIR/$1"
  if [ ! -s "$file" ]; then
    (umask 077 && head -c "$2" /dev/urandom | base64 | tr -d '\n=+/' > "$file")
    [ "$run_as_root" = false ] || chown "$PUID:$PGID" "$file"
    log "generated $file"
  fi
  cat "$file"
}

if [ -z "${SESSION_SECRET:-}" ]; then
  SESSION_SECRET="$(secret_file session_secret 48)"
fi
export SESSION_SECRET

first_start=false
if [ -z "${ADMIN_PASSWORD:-}" ]; then
  [ -s "$SECRETS_DIR/admin_password" ] || first_start=true
  ADMIN_PASSWORD="$(secret_file admin_password 18)"
  # The sign-in page tells people where to find the generated password.
  export DOCUELEVATE_ADMIN_PASSWORD_FILE="$SECRETS_DIR/admin_password"
fi
export ADMIN_PASSWORD
export ADMIN_USERNAME="${ADMIN_USERNAME:-admin}"

# ── Lite defaults (each one can be overridden with -e) ──────────────────────
export DATABASE_URL="${DATABASE_URL:-sqlite:///$DATA_DIR/db/docuelevate.db}"
export WORKDIR="${WORKDIR:-$DATA_DIR/workdir}"
export REDIS_URL="${REDIS_URL:-redis://127.0.0.1:6379/0}"
export ENABLE_SEARCH="${ENABLE_SEARCH:-false}"
export VECTOR_INDEX_ENABLED="${VECTOR_INDEX_ENABLED:-false}"
# Empty means "no Gotenberg": PDFs and images work, office files are refused.
export GOTENBERG_URL="${GOTENBERG_URL-}"
export AUTH_ENABLED="${AUTH_ENABLED:-true}"
export MULTI_USER_ENABLED="${MULTI_USER_ENABLED:-true}"
export UNOWNED_DOCS_VISIBLE_TO_ALL="${UNOWNED_DOCS_VISIBLE_TO_ALL:-false}"
export EXTERNAL_HOSTNAME="${EXTERNAL_HOSTNAME:-localhost:8000}"
export PUBLIC_BASE_URL="${PUBLIC_BASE_URL:-http://$EXTERNAL_HOSTNAME}"
export CELERY_UPLOAD_QUEUE="${CELERY_UPLOAD_QUEUE:-upload_delivery}"
# Phone photos: read them with the small local models that need onnxruntime, which this image has.
export OCR_PHOTO_FALLBACK="${OCR_PHOTO_FALLBACK:-true}"
export HOME_MODE="${HOME_MODE:-true}"
export DOCUELEVATE_EDITION=lite
export LITE_WORKER_CONCURRENCY="${LITE_WORKER_CONCURRENCY:-2}"
export LITE_QUEUES="document_processor,default,celery,pdf_tools,$CELERY_UPLOAD_QUEUE,upload_maintenance,imap_polling,imap_download_backlog,text_repair_backlog,search_index,knowledge_research"
export HOME="$DATA_DIR"

cd "$WORKDIR"

# ── Database first, so worker and beat never race the web server ────────────
log "preparing database"
as_app python -c "import app.models  # noqa: F401  (registers all tables)
from app.database import init_db
init_db()"

on_off() { case "$1" in "" | false | False | 0 | no) echo "off" ;; *) echo "on" ;; esac; }
log "edition: lite (one container)"
log "  database:        $(echo "$DATABASE_URL" | sed 's#//[^@]*@#//***@#')"
log "  full-text search (Meilisearch): $(on_off "$ENABLE_SEARCH")"
log "  similar documents (Qdrant):     $(on_off "$VECTOR_INDEX_ENABLED")"
log "  office conversion (Gotenberg):  $(on_off "$GOTENBERG_URL")"
log "  worker concurrency: $LITE_WORKER_CONCURRENCY"
if [ "$first_start" = true ]; then
  log "first start: sign in as '$ADMIN_USERNAME'. The password is in $SECRETS_DIR/admin_password"
  log "  read it with: docker exec <container> cat $SECRETS_DIR/admin_password"
fi
log "keep $DATA_DIR backed up: it holds the database, your files and the encryption secret"

if [ "$#" -gt 0 ]; then
  as_app "$@"
  exit $?
fi

# supervisord stays root so it can write to the container log; every program
# it starts runs as the docuelevate user.
conf=/etc/docuelevate/supervisord.conf
if [ "$run_as_root" = true ]; then
  conf=/tmp/docuelevate-supervisord.conf
  sed 's/^\[program:\(.*\)\]$/[program:\1]\nuser=docuelevate/' /etc/docuelevate/supervisord.conf > "$conf"
fi
exec supervisord -c "$conf"
