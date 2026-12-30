#!/usr/bin/env python3
import base64
import binascii
import email
import hashlib
import imaplib
import json
import logging
import os
import quopri
import re
import shutil
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header

import redis
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import and_, func, or_

from app.config import settings
from app.tasks.convert_to_pdf import convert_to_pdf  # new conversion task
from app.tasks.imap_intake import reconcile_imap_intakes
from app.tasks.process_document import process_document  # Updated import
from app.utils.allowed_types import (
    ALL_CATEGORIES,
    DEFAULT_CATEGORIES,
    get_allowed_types_for_categories,
)
from app.utils.einvoice import syntax_of
from app.utils.einvoice_pdf import embed_invoice_xml, is_xml, pair_mail_parts, pdf_has_invoice
from app.utils.imap import IMAP_SOCKET_TIMEOUT_SECONDS, _shutdown_imap_connection
from app.utils.imap_bodystructure import bodystructure_proves_no_named_attachment, metadata_uid_and_structure
from app.utils.junk_attachments import is_excluded_attachment
from app.utils.mail_collect import (
    MailRules,
    accepted_type,
    category_keys,
    rules_for,
    sent_by_owner,
    since_criteria,
    skip_reason,
    start_uid,
)
from app.utils.mail_oauth import account_secret, imap_login, sign_in_expired
from app.utils.network import is_private_ip
from app.utils.tribe_subscriptions import closed_reason

# Database session for per-user IMAP accounts (imported lazily to avoid circular imports)
_db_session_factory = None

# Maximum length to store as last_error to prevent DB bloat
_MAX_ERROR_LENGTH = 500


def _get_db_session():
    """Return a new SQLAlchemy session (lazy import to avoid startup issues)."""
    global _db_session_factory  # noqa: PLW0603
    if _db_session_factory is None:
        from app.database import SessionLocal

        _db_session_factory = SessionLocal
    return _db_session_factory()


logger = logging.getLogger(__name__)

# Initialize Redis connection using Celery's Redis settings
redis_client = redis.StrictRedis.from_url(
    settings.redis_url, decode_responses=True, socket_connect_timeout=5, socket_timeout=5
)


def _decrypt_imap_password(password: str | None) -> str | None:
    """Decrypt an IMAP account password stored in the database.

    Passwords are stored encrypted (Fernet, ``enc:`` prefix) for new records;
    legacy plaintext records are returned unchanged so existing accounts
    continue to work until they are next updated via the API.
    """
    from app.utils.encryption import decrypt_value

    return decrypt_value(password)


def _resolve_categories_for_profile(profile_id: int | None) -> list[str]:
    """Return the list of allowed categories for a profile ID.

    Loads the profile from the database.  If ``profile_id`` is ``None`` or the
    profile is not found, falls back to the global ``settings.imap_attachment_filter``
    string (``'documents_only'`` → default categories; ``'all'`` → all categories).
    """
    if profile_id is not None:
        try:
            from app.models import ImapIngestionProfile

            db = _get_db_session()
            try:
                profile = db.query(ImapIngestionProfile).filter(ImapIngestionProfile.id == profile_id).first()
                if profile:
                    return json.loads(profile.allowed_categories)
            finally:
                db.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not load IMAP ingestion profile %d (%s: %s) — using global default",
                profile_id,
                type(exc).__name__,
                exc,
            )

    # Fall back to global setting
    if settings.imap_attachment_filter == "all":
        return ALL_CATEGORIES
    return DEFAULT_CATEGORIES


LOCK_KEY = "imap_lock"  # Unique key for locking
LOCK_EXPIRE = 300  # Lock expires in 5 minutes
POLL_BATCH_SIZE = 50
BODYSTRUCTURE_BATCH_SIZE = 200
MAX_UNFINISHED_IMAP_INTAKES = 500
MAX_DOCUMENT_QUEUE_DEPTH = 2000
MIN_WORKDIR_FREE_BYTES = 5 * 1024**3
# Never ask an IMAP server for an unbounded UID SEARCH response.  Gmail can
# have millions of messages and imaplib cannot parse responses larger than its
# line buffer.  The durable cursor makes these windows resumable.
UID_SCAN_WINDOW = 1000
POLL_BUDGET_SECONDS = 240
POLL_CHECKPOINT_TTL_SECONDS = 24 * 60 * 60
POLL_CHECKPOINT_PREFIX = "docuelevate:imap:last_success:"
# A malformed message must remain durable and retryable, but must not consume
# every poll while the historical cursor is trying to advance.  The ledger's
# updated_at is the durable retry timestamp, so no schema change is needed.
RETRY_BACKOFF_BASE_SECONDS = 60
RETRY_BACKOFF_MAX_SECONDS = 60 * 60

# Local cache file for tracking processed emails
CACHE_FILE = os.path.join(settings.workdir, "processed_mails.json")


def _historical_payload_admission_available() -> bool:
    """Bound historical payload admission before creating ledger/cursor state."""
    try:
        from app.models import DocumentIntake

        db = _get_db_session()
        try:
            unfinished = (
                db.query(DocumentIntake)
                .filter(
                    DocumentIntake.source == "imap",
                    DocumentIntake.state.in_(("pending", "dispatched", "processing")),
                )
                .limit(MAX_UNFINISHED_IMAP_INTAKES + 1)
                .all()
            )
            if len(unfinished) >= MAX_UNFINISHED_IMAP_INTAKES:
                return False
            failed = (
                db.query(DocumentIntake)
                .filter(DocumentIntake.source == "imap", DocumentIntake.state == "failed")
                .filter(
                    or_(
                        DocumentIntake.metadata_json.is_(None),
                        and_(
                            ~DocumentIntake.metadata_json.like('%"suppress_automatic_retry": true%'),
                            ~DocumentIntake.metadata_json.like('%"suppress_automatic_retry":true%'),
                        ),
                    )
                )
                .order_by(DocumentIntake.updated_at, DocumentIntake.id)
                .limit(MAX_UNFINISHED_IMAP_INTAKES + 1)
                .all()
            )
            retryable = 0
            for row in failed:
                try:
                    metadata = json.loads(row.metadata_json or "{}")
                except (TypeError, ValueError):
                    return False
                if not metadata.get("suppress_automatic_retry"):
                    retryable += 1
            if len(unfinished) + retryable >= MAX_UNFINISHED_IMAP_INTAKES:
                return False
        finally:
            db.close()

        broker = redis.StrictRedis.from_url(
            settings.effective_celery_broker_url,
            socket_connect_timeout=2,
            socket_timeout=2,
            decode_responses=True,
        )
        try:
            queue_bases = dict.fromkeys(("document_processor", settings.celery_upload_queue))
            queue_names = []
            for queue_name in queue_bases:
                queue_names.append(queue_name)
                queue_names.extend(f"{queue_name}\x06\x16{priority}" for priority in range(1, 10))
            with broker.pipeline(transaction=False) as pipeline:
                for queue_name in queue_names:
                    pipeline.llen(queue_name)
                queue_lengths = pipeline.execute()
            queue_depth = sum(int(length) for length in queue_lengths)
            if queue_depth >= MAX_DOCUMENT_QUEUE_DEPTH:
                return False
        finally:
            close = getattr(broker, "close", None)
            if close:
                close()

        _total, _used, free = shutil.disk_usage(settings.workdir)
        return free >= MIN_WORKDIR_FREE_BYTES
    except Exception:  # noqa: BLE001
        logger.warning("Historical IMAP payload admission unavailable; blocking payload admission")
        return False


def record_poll_success(mailbox_key: str, *, now: datetime | None = None) -> None:
    """Record the epoch time of a successful mailbox poll, including empty polls."""
    observed_at = now or datetime.now(timezone.utc)
    redis_client.set(
        f"{POLL_CHECKPOINT_PREFIX}{mailbox_key}",
        str(int(observed_at.timestamp())),
        ex=POLL_CHECKPOINT_TTL_SECONDS,
    )


def acquire_lock():
    """Acquire an expiring owner-token lock atomically.

    The old implementation could leave a permanent ``locked`` key between
    SETNX and EXPIRE.  Such a legacy key is removed once and replaced with a
    tokenised lease; current owners can only be released by their token.
    """
    token = str(uuid.uuid4())
    try:
        if redis_client.set(LOCK_KEY, token, nx=True, ex=LOCK_EXPIRE):
            logger.info("Lock acquired for IMAP processing.")
            return token
        if redis_client.ttl(LOCK_KEY) == -1:
            # Atomically replace only the exact pre-token sentinel.
            script = "if redis.call('get', KEYS[1]) == 'locked' and redis.call('ttl', KEYS[1]) == -1 then redis.call('set', KEYS[1], ARGV[1], 'EX', ARGV[2]) return 1 end return 0"
            if redis_client.eval(script, 1, LOCK_KEY, token, LOCK_EXPIRE):
                logger.warning("Recovered legacy IMAP lock without a TTL.")
                return token
    except Exception:  # noqa: BLE001
        logger.exception("Unable to acquire IMAP lock")
    logger.warning("Lock already held. Skipping this cycle.")
    return None


def release_lock(token=None):
    """Release only our own lease (compare-and-delete)."""
    if not token:
        return
    script = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
    redis_client.eval(script, 1, LOCK_KEY, token)
    logger.info("Lock released.")


def load_processed_emails():
    """Load the list of already processed emails from a local JSON file."""
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r") as f:
                processed_emails = json.load(f)
                processed_emails = cleanup_old_entries(processed_emails)
                return processed_emails
        except json.JSONDecodeError:
            logger.warning("Failed to decode JSON, resetting processed emails cache.")
            return {}
    return {}


def save_processed_emails(processed_emails):
    """Save the processed email IDs to a local JSON file."""
    with open(CACHE_FILE, "w") as f:
        json.dump(processed_emails, f, indent=4)


def cleanup_old_entries(processed_emails):
    """Remove entries older than 7 days from the cache to avoid infinite growth."""
    seven_days_ago = datetime.now(timezone.utc) - timedelta(days=7)
    valid_emails = {}
    for msg_id, date_str in processed_emails.items():
        naive_dt = datetime.strptime(date_str, "%Y-%m-%dT%H:%M:%S")
        aware_dt = naive_dt.replace(tzinfo=timezone.utc)
        if aware_dt > seven_days_ago:
            valid_emails[msg_id] = date_str
    return valid_emails


@shared_task(soft_time_limit=240, time_limit=270)
def pull_all_inboxes():
    """
    Periodic Celery task that checks all configured IMAP mailboxes
    and fetches attachments from new emails.
    Ensures only one instance runs at a time using Redis-based locking.

    Processes:
    1. System-level mailboxes configured via environment variables (IMAP1, IMAP2).
    2. Per-user IMAP accounts stored in the ``user_imap_accounts`` database table.
    """
    lock_token = acquire_lock()
    if not lock_token:
        logger.info("Skipping execution: Another instance is running.")
        return

    try:
        logger.info("Starting pull_all_inboxes")

        # Legacy instance-level mailboxes are optional. A completely empty
        # slot is the normal fresh-install state and must not emit a warning on
        # every beat interval. Partially configured slots still flow through
        # validation so operators get an actionable warning.
        deadline = time.monotonic() + POLL_BUDGET_SECONDS
        reconcile_imap_intakes(limit=POLL_BATCH_SIZE)
        legacy_deadline = min(deadline, time.monotonic() + 60)
        for mailbox in (
            {
                "mailbox_key": "imap1",
                "host": settings.imap1_host,
                "port": settings.imap1_port,
                "username": settings.imap1_username,
                "password": settings.imap1_password,
                "use_ssl": settings.imap1_ssl,
                "delete_after_process": settings.imap1_delete_after_process,
            },
            {
                "mailbox_key": "imap2",
                "host": settings.imap2_host,
                "port": settings.imap2_port,
                "username": settings.imap2_username,
                "password": settings.imap2_password,
                "use_ssl": settings.imap2_ssl,
                "delete_after_process": settings.imap2_delete_after_process,
            },
        ):
            if any(mailbox[field] for field in ("host", "username", "password")):
                if _legacy_mailbox_has_owned_integration(mailbox["host"], mailbox["port"], mailbox["username"]):
                    logger.info(
                        "Skipping legacy mailbox %s; an owned IMAP integration covers it.", mailbox["mailbox_key"]
                    )
                    continue
                try:
                    check_and_pull_mailbox(**mailbox, deadline=min(legacy_deadline, time.monotonic() + 30))
                except SoftTimeLimitExceeded:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.error("Error polling mailbox %s: %s", mailbox["mailbox_key"], type(exc).__name__)
            else:
                logger.debug("Mailbox %s is not configured; skipping silently.", mailbox["mailbox_key"])

        # Per-user IMAP accounts from the database
        _pull_user_imap_accounts(deadline=min(deadline, time.monotonic() + 60))

        # Per-user IMAP integrations from the UserIntegration model
        _pull_user_integration_imap(deadline=deadline)

        logger.info("Finished pull_all_inboxes")

    finally:
        release_lock(lock_token)


def _rotate_accounts(accounts, kind):
    """Persistently rotate the first account so a slow source cannot starve peers."""
    if len(accounts) < 2:
        return accounts
    offset = (int(redis_client.incr(f"docuelevate:imap:rotation:{kind}")) - 1) % len(accounts)
    return accounts[offset:] + accounts[:offset]


def _account_identity(host, port, username):
    return (str(host or "").strip().lower().rstrip("."), int(port or 993), str(username or "").strip())


def _pull_user_imap_accounts(*, deadline=None) -> None:
    """Iterate over all active per-user IMAP accounts and pull their inboxes."""
    try:
        from app.models import UserImapAccount

        db = _get_db_session()
        try:
            accounts = db.query(UserImapAccount).filter(UserImapAccount.is_active.is_(True)).all()
            logger.info("Processing %d per-user IMAP account(s)", len(accounts))
            for acct in _rotate_accounts(accounts, "accounts"):
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if _legacy_mailbox_has_owned_integration(acct.host, acct.port, acct.username, owner_id=acct.owner_id):
                    continue
                if closed_reason(acct.owner_id, db=db):
                    continue  # the plan ended: the mails stay in the mailbox until it runs again (#1504)
                if sign_in_expired(acct):
                    continue  # only a new sign-in helps; asking the provider every minute does not
                # Use a descriptive identifier for logging and processed-email cache keys
                account_identifier = f"user_{acct.owner_id}_{acct.id}"
                try:
                    poll_ok = pull_inbox(
                        mailbox_key=account_identifier,
                        host=acct.host,
                        port=acct.port,
                        username=acct.username,
                        password=account_secret(acct, db),
                        use_ssl=acct.use_ssl,
                        delete_after_process=acct.delete_after_process,
                        owner_id=acct.owner_id,
                        allowed_categories=category_keys(acct) or _resolve_categories_for_profile(acct.profile_id),
                        deadline=min(deadline, time.monotonic() + 45) if deadline else None,
                        rules=rules_for(acct),
                        **({"keep_mails": True} if acct.keep_mails is True else {}),
                    )
                    if poll_ok is not True:
                        raise RuntimeError("IMAP poll did not complete successfully")
                    # Record successful poll
                    acct.last_checked_at = datetime.now(timezone.utc)
                    acct.last_error = None
                    db.commit()
                    record_poll_success(account_identifier)
                except SoftTimeLimitExceeded:
                    raise
                except Exception as exc:  # noqa: BLE001
                    error_msg = str(exc)[:_MAX_ERROR_LENGTH]
                    logger.error(
                        "Error pulling user IMAP account %d (%s@%s): %s",
                        acct.id,
                        acct.username,
                        acct.host,
                        error_msg,
                    )
                    try:
                        acct.last_checked_at = datetime.now(timezone.utc)
                        acct.last_error = error_msg
                        db.commit()
                    except Exception:  # noqa: BLE001
                        db.rollback()
        finally:
            db.close()
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to process per-user IMAP accounts: %s", exc)


def _legacy_mailbox_has_owned_integration(host, port, username, owner_id=None) -> bool:
    """Prevent legacy env mailboxes from ingesting the same account as owner None."""
    try:
        from app.models import IntegrationDirection, IntegrationType, UserImapAccount, UserIntegration

        db = _get_db_session()
        try:
            for integ in (
                db.query(UserIntegration)
                .filter(
                    UserIntegration.integration_type == IntegrationType.IMAP,
                    UserIntegration.direction == IntegrationDirection.SOURCE,
                    UserIntegration.is_active.is_(True),
                )
                .all()
            ):
                if owner_id is not None and integ.owner_id != owner_id:
                    continue
                try:
                    cfg = json.loads(integ.config) if integ.config else {}
                    if _account_identity(cfg.get("host"), cfg.get("port"), cfg.get("username")) == _account_identity(
                        host, port, username
                    ):
                        return True
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
            if owner_id is None:
                for acct in db.query(UserImapAccount).filter(UserImapAccount.is_active.is_(True)).all():
                    if _account_identity(acct.host, acct.port, acct.username) == _account_identity(
                        host, port, username
                    ):
                        return True
        finally:
            db.close()
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not check legacy IMAP ownership: %s", exc)
        # Do not fall back to ownerless ingestion when the ownership check fails.
        raise
    return False


def _pull_user_integration_imap(*, deadline=None) -> None:
    """Iterate over all active IMAP UserIntegrations and pull their inboxes.

    This polls the ``user_integrations`` table for records with
    ``integration_type='IMAP'``, ``direction='SOURCE'``, and ``is_active=True``.
    Each integration's config/credentials are decoded and passed to
    :func:`pull_inbox` with the owning user's ``owner_id`` so that ingested
    documents are correctly attributed.

    Individual connection failures are caught and recorded on the integration
    without crashing the polling loop.
    """
    try:
        import json as _json

        from app.models import IntegrationDirection, IntegrationType, UserIntegration
        from app.utils.encryption import decrypt_value

        db = _get_db_session()
        try:
            integrations = (
                db.query(UserIntegration)
                .filter(
                    UserIntegration.integration_type == IntegrationType.IMAP,
                    UserIntegration.direction == IntegrationDirection.SOURCE,
                    UserIntegration.is_active.is_(True),
                )
                .all()
            )
            logger.info("Processing %d IMAP UserIntegration(s)", len(integrations))
            for integ in _rotate_accounts(integrations, "integrations"):
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if closed_reason(integ.owner_id, integ.id, db):
                    continue  # the plan ended: the mails stay in the mailbox until it runs again (#1504)
                account_identifier = f"integration_{integ.owner_id}_{integ.id}"
                try:
                    cfg = _json.loads(integ.config) if integ.config else {}
                    raw_creds = decrypt_value(integ.credentials) if integ.credentials else None
                    creds = _json.loads(raw_creds) if raw_creds else {}

                    host = cfg.get("host")
                    port = int(cfg.get("port", 993))
                    username = cfg.get("username")
                    password = creds.get("password")
                    use_ssl = cfg.get("use_ssl", True)
                    delete_after = cfg.get("delete_after_process", False)
                    gmail_labels = cfg.get("gmail_apply_labels", True)
                    # Integrations can store a profile_id in config; fall back to global default
                    profile_id = cfg.get("profile_id")
                    allowed_categories = _resolve_categories_for_profile(profile_id)

                    if not (host and username and password):
                        logger.warning(
                            "IMAP integration %d (owner %s) has incomplete config — skipping.",
                            integ.id,
                            integ.owner_id,
                        )
                        continue

                    poll_ok = pull_inbox(
                        mailbox_key=account_identifier,
                        host=host,
                        port=port,
                        username=username,
                        password=password,
                        use_ssl=use_ssl,
                        delete_after_process=delete_after,
                        owner_id=integ.owner_id,
                        source_integration_id=integ.id,
                        gmail_apply_labels=gmail_labels,
                        allowed_categories=allowed_categories,
                        **({"keep_mails": True} if cfg.get("keep_mails") is True else {}),
                        # Gmail All Mail can take several seconds to select and
                        # search even with bounded commands.  Give one owned
                        # integration enough time to reach its metadata/payload
                        # budget while preserving the task-wide deadline.
                        deadline=min(deadline, time.monotonic() + 90) if deadline else None,
                    )
                    if poll_ok is not True:
                        raise RuntimeError("IMAP poll did not complete successfully")
                    integ.last_used_at = datetime.now(timezone.utc)
                    integ.last_error = None
                    db.commit()
                    record_poll_success(account_identifier)
                except SoftTimeLimitExceeded:
                    raise
                except Exception as exc:  # noqa: BLE001
                    error_msg = str(exc)[:_MAX_ERROR_LENGTH]
                    logger.error(
                        "Error pulling IMAP integration %d (owner %s): %s",
                        integ.id,
                        integ.owner_id,
                        error_msg,
                    )
                    try:
                        integ.last_used_at = datetime.now(timezone.utc)
                        integ.last_error = error_msg
                        db.commit()
                    except Exception:  # noqa: BLE001
                        db.rollback()
        finally:
            db.close()
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to process IMAP UserIntegrations: %s", exc)


def check_and_pull_mailbox(
    mailbox_key: str,
    host: str | None,
    port: int | None,
    username: str | None,
    password: str | None,
    use_ssl: bool,
    delete_after_process: bool,
    deadline: float | None = None,
):
    """Validates config and invokes pulling from the mailbox if valid."""
    if not (host and port and username and password):
        logger.warning(f"Mailbox {mailbox_key} is missing config, skipping.")
        return False

    logger.info(f"Checking mailbox: {mailbox_key}")
    succeeded = pull_inbox(
        mailbox_key=mailbox_key,
        host=host,
        port=port,
        username=username,
        password=password,
        use_ssl=use_ssl,
        delete_after_process=delete_after_process,
        deadline=deadline,
    )
    if succeeded is True:
        record_poll_success(mailbox_key)
    return succeeded


def _ledger_get_or_create(owner_key, mailbox_key, uidvalidity, uid):
    from app.models import ImapMessageLedger

    db = _get_db_session()
    try:
        row = (
            db.query(ImapMessageLedger)
            .filter_by(
                owner_key=owner_key,
                mailbox_key=mailbox_key,
                uidvalidity=str(uidvalidity),
                uid=int(uid),
            )
            .first()
        )
        if row is None:
            row = ImapMessageLedger(
                owner_key=owner_key,
                mailbox_key=mailbox_key,
                uidvalidity=str(uidvalidity),
                uid=int(uid),
                state="pending",
            )
            db.add(row)
            db.flush()
        if row.state == "completed":
            return None
        row.attempts = (row.attempts or 0) + 1
        row.state = "processing"
        row.last_error = None
        db.commit()
        ledger_id = row.id
        return ledger_id
    finally:
        db.close()


def _ledger_is_completed(owner_key, mailbox_key, uidvalidity, uid):
    from app.models import ImapMessageLedger

    db = _get_db_session()
    try:
        return (
            db.query(ImapMessageLedger.id)
            .filter_by(
                owner_key=owner_key,
                mailbox_key=mailbox_key,
                uidvalidity=str(uidvalidity),
                uid=int(uid),
                state="completed",
            )
            .first()
            is not None
        )
    finally:
        db.close()


def _ledger_finish(ledger_id, *, state, message_id=None, error=None):
    from app.models import ImapMessageLedger

    db = _get_db_session()
    try:
        row = db.query(ImapMessageLedger).filter(ImapMessageLedger.id == ledger_id).first()
        if row:
            row.state = state
            if message_id:
                row.message_id = message_id[:998]
            row.last_error = str(error)[:_MAX_ERROR_LENGTH] if error else None
            db.commit()
    finally:
        db.close()


def _extract_uidvalidity(mail, select_data=None) -> str:
    """Read UIDVALIDITY; refuse ingestion when a server omits it."""

    def valid_value(value):
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, bytes):
            try:
                value = value.decode("ascii")
            except UnicodeDecodeError:
                return None
        if isinstance(value, int):
            number = value
        else:
            value = str(value).strip()
            if not value or any(char not in "0123456789" for char in value):
                return None
            number = int(value)
        if number <= 0 or number > 4_294_967_295:
            return None
        return str(number)

    try:
        response = mail.response("UIDVALIDITY")
        values = response[1] if response and len(response) > 1 else []
        if isinstance(values, (bytes, str)):
            values = [values]
        if values:
            value = valid_value(values[0])
            if value is not None:
                return value
    except SoftTimeLimitExceeded:
        raise
    except Exception:  # noqa: BLE001
        logger.warning("Could not read IMAP UIDVALIDITY response")
    if select_data and isinstance(select_data, dict):
        for key in (b"UIDVALIDITY", "UIDVALIDITY"):
            if key in select_data:
                value = select_data[key]
                if isinstance(value, (list, tuple)):
                    if not value:
                        continue
                    value = value[0]
                value = valid_value(value)
                if value is not None:
                    return value
    return "unknown"


def _extract_uidnext(mail, select_data=None) -> int | None:
    """Read UIDNEXT so a scan window never advances into future UIDs."""

    def valid_value(value):
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, bytes):
            try:
                value = value.decode("ascii")
            except UnicodeDecodeError:
                return None
        if isinstance(value, int):
            number = value
        else:
            value = str(value)
            if not value or any(char not in "0123456789" for char in value):
                return None
            number = int(value)
        return number if 1 <= number <= 4_294_967_296 else None

    try:
        response = mail.response("UIDNEXT")
        if response and response[0] not in ("UIDNEXT", b"UIDNEXT"):
            response = None
        values = response[1] if response and len(response) > 1 else []
        if isinstance(values, (bytes, str, int)):
            values = [values]
        if values:
            value = valid_value(values[0])
            if value is not None:
                return value
    except (TypeError, ValueError, IndexError):
        pass
    except SoftTimeLimitExceeded:
        raise
    except Exception:  # noqa: BLE001
        logger.debug("Could not read IMAP UIDNEXT response")
    if isinstance(select_data, dict):
        value = select_data.get("UIDNEXT", select_data.get(b"UIDNEXT"))
        if isinstance(value, (list, tuple)):
            value = value[0] if value else None
        try:
            value = valid_value(value)
            if value is not None:
                return value
        except (TypeError, ValueError):
            pass
    return None


def _fair_poll_batch(new_uids, retry_uids, *, batch_size, retry_first):
    """Interleave new work and retries, preserving progress under short polls.

    The caller derives ``retry_first`` from the durable attempt ledger.  Thus a
    poll which gets time for only its first message still alternates between new
    messages and retries on the next successful attempt, without adding cursor
    state or relying on wall-clock precision.
    """
    if not new_uids:
        return retry_uids[:batch_size]
    if not retry_uids:
        return new_uids[:batch_size]

    first, second = (retry_uids, new_uids) if retry_first else (new_uids, retry_uids)
    selected = []
    indexes = [0, 0]
    while len(selected) < batch_size and (indexes[0] < len(first) or indexes[1] < len(second)):
        for position, uids in enumerate((first, second)):
            if len(selected) >= batch_size:
                break
            if indexes[position] < len(uids):
                selected.append(uids[indexes[position]])
                indexes[position] += 1
    return selected


def _fair_poll_batch_with_tail(historical_uids, tail_uids, retry_uids, *, batch_size, rotation):
    """Round-robin history, frozen live tail, and retries without new state.

    ``rotation`` is derived from durable ledger attempts. Consequently, a
    short poll which reaches only one message still advances its leading class
    on the next poll. The live tail is deliberately separate from historical
    scanning: selecting a tail UID must never advance the historical cursor.
    """
    queues = [historical_uids, tail_uids, retry_uids]
    indexes = [0, 0, 0]
    selected = []
    position = rotation % len(queues)
    while len(selected) < batch_size:
        if indexes[position] < len(queues[position]):
            selected.append(queues[position][indexes[position]])
            indexes[position] += 1
        if not any(indexes[index] < len(queue) for index, queue in enumerate(queues)):
            break
        position = (position + 1) % len(queues)
    return selected


def _uid_search_confirms_absent(search_data, _uid) -> bool:
    """Return true only for a well-formed empty exact-UID search response."""
    if not isinstance(search_data, (list, tuple)) or len(search_data) != 1:
        return False
    payload = search_data[0]
    if not isinstance(payload, bytes):
        return False
    values = payload.split()
    if not values:
        return True
    # For an exact ``UID n:n`` query, every non-empty reply either proves the
    # message remains present or is unexpected. Both cases must be retryable.
    return False


def _historical_cursor_target(historical_uids, durable_uids, cursor):
    """Return the furthest returned historical UID safe to checkpoint.

    UID gaps are safe because the bounded search proved them absent. A returned
    UID is safe only after it already has a durable ledger row, preventing a
    retry or live-tail selection from leaping over newly discovered history.
    """
    target = cursor
    for uid in historical_uids:
        if uid <= cursor:
            continue
        if uid not in durable_uids:
            break
        target = uid
    return target


def _pump_pipeline_account(account_ref):
    """Reconcile durable downloads independently of mailbox connectivity."""
    from app.imap_pipeline import publish_candidate_batches

    for lane in ("new", "backlog"):
        try:
            publish_candidate_batches(account_ref, lane)
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:
            logger.warning("IMAP candidate publication deferred lane=%s: %s", lane, type(exc).__name__)


def pull_inbox(
    mailbox_key,
    host,
    port,
    username,
    password,
    use_ssl,
    delete_after_process,
    owner_id=None,
    source_integration_id=None,
    gmail_apply_labels=True,
    allowed_categories=None,
    deadline=None,
    rules: MailRules | None = None,
    keep_mails: bool = False,
):
    """
    Connects to the configured mailbox and fetches all messages incrementally,
    and processes attachments while preserving the original unread status.

    Gmail uses the localized All Mail folder, other servers use INBOX.
    Both use ALL UIDs, independent of message dates and read flags.

    Args:
        owner_id: Optional user identifier. When provided, ingested documents are
                  attributed to this user via ``process_document`` / ``convert_to_pdf``.
        gmail_apply_labels: Whether to apply Gmail-specific labels and stars to
                  processed emails. Only relevant for Gmail hosts. Defaults to True.
        allowed_categories: List of file-type category keys to ingest (e.g.
                  ``["pdf", "office", "images"]``).  ``None`` falls back to the
                  global ``settings.imap_attachment_filter`` mapping.
        rules: Set for a mailbox somebody connected by signing in (#1536): only mails since the
                  given day, a careful choice of attachments, and nothing in the mailbox is changed.
        keep_mails: Also keep every whole mail that brings a document (#2118).
    """
    if rules is not None:
        delete_after_process = gmail_apply_labels = False
    account_ref = str(mailbox_key)
    pipeline_enabled = settings.imap_pipeline_enabled is True
    if pipeline_enabled:
        _pump_pipeline_account(account_ref)
    if allowed_categories is None:
        allowed_categories = _resolve_categories_for_profile(None)
    poll_started = time.monotonic()
    deadline = deadline or (poll_started + POLL_BUDGET_SECONDS)
    if time.monotonic() >= deadline:
        logger.warning("IMAP poll budget exhausted before connecting to %s", mailbox_key)
        return False

    effective_mime_types, effective_extensions = get_allowed_types_for_categories(allowed_categories)
    logger.info(
        "Connecting to %s at %s:%s (SSL=%s) — categories: %s",
        mailbox_key,
        host,
        port,
        use_ssl,
        allowed_categories,
    )
    # Security: Prevent SSRF by blocking connections to internal IPs
    if is_private_ip(host):
        logger.warning("SSRF blocked: Attempt to pull mailbox from private IP %s", host)
        return

    mail = None
    completed = False
    try:
        mail = (
            imaplib.IMAP4_SSL(host, port, timeout=IMAP_SOCKET_TIMEOUT_SECONDS)
            if use_ssl
            else imaplib.IMAP4(host, port, timeout=IMAP_SOCKET_TIMEOUT_SECONDS)
        )
        imap_login(mail, username, password)

        is_gmail_host = "gmail" in host.lower()
        if is_gmail_host:
            # For Gmail, try to select the localized All Mail folder.
            all_mail_folder = find_all_mail_folder(mail)
            if all_mail_folder:
                logger.info("Using Gmail All Mail folder: %s", all_mail_folder)
                selected_folder = all_mail_folder
                select_status, select_data = mail.select(
                    f'"{all_mail_folder}"',
                    readonly=pipeline_enabled
                    or settings.imap_readonly_mode
                    or not (delete_after_process or gmail_apply_labels),
                )
            else:
                logger.warning("Gmail All Mail folder not found, falling back to INBOX.")
                selected_folder = "INBOX"
                select_status, select_data = mail.select(
                    "INBOX",
                    readonly=pipeline_enabled
                    or settings.imap_readonly_mode
                    or not (delete_after_process or gmail_apply_labels),
                )
            if select_status != "OK":
                logger.warning("Mailbox %s select failed. Status=%s", mailbox_key, select_status)
                return False
            status, search_data = ("OK", [b""])
        else:
            # Read-only INBOX/ALL scan: do not depend on Seen state or dates.
            selected_folder = "INBOX"
            select_status, select_data = mail.select(
                "INBOX", readonly=pipeline_enabled or settings.imap_readonly_mode or not delete_after_process
            )
            if select_status != "OK":
                logger.warning("Mailbox %s select failed. Status=%s", mailbox_key, select_status)
                return False
            status, search_data = ("OK", [b""])

        if status != "OK":
            logger.warning("Search failed on mailbox %s. Status=%s", mailbox_key, status)
            mail.close()
            mail.logout()
            return False

        uidvalidity = _extract_uidvalidity(mail, select_data)
        if uidvalidity == "unknown":
            logger.error("Mailbox %s did not provide UIDVALIDITY; refusing unsafe scan", mailbox_key)
            return False
        identity = json.dumps(
            [str(owner_id or ""), host.strip().lower().rstrip("."), int(port), username.strip(), selected_folder],
            ensure_ascii=False,
        )
        account_hash = hashlib.sha256(identity.encode()).hexdigest()
        owner_key = str(owner_id or "legacy")
        mailbox_key = account_hash
        from app.models import ImapScanCursor

        db = _get_db_session()
        try:
            scan_cursor = (
                db.query(ImapScanCursor).filter_by(mailbox_key=account_hash, uidvalidity=str(uidvalidity)).first()
            )
            cursor = scan_cursor.last_uid if scan_cursor else 0
            if rules is not None and scan_cursor is None:
                first_uidnext = _extract_uidnext(mail, select_data)
                if first_uidnext is not None:
                    # Start at the first mail of the chosen period and remember it, so this search runs once.
                    cursor = max(0, min(start_uid(mail, rules, first_uidnext), first_uidnext) - 1)
                    db.add(ImapScanCursor(mailbox_key=account_hash, uidvalidity=str(uidvalidity), last_uid=cursor))
                    db.commit()
        finally:
            db.close()
        # Search only a bounded UID window.  A full ``UID SEARCH ALL`` is not
        # safe for large Gmail All Mail folders: the server response can exceed
        # imaplib's maximum line length before the durable ledger is consulted.
        window_start = max(cursor + 1, 1)
        uidnext = _extract_uidnext(mail, select_data)
        if uidnext is None:
            logger.warning("Mailbox %s did not provide a valid UIDNEXT snapshot; refusing scan", mailbox_key)
            mail.close()
            mail.logout()
            return False
        if pipeline_enabled:
            from app.imap_pipeline import recover_legacy_candidates, scan_lane_windows

            pipeline_result = scan_lane_windows(
                mail,
                account_ref=account_ref,
                owner_key=owner_key,
                mailbox_key=mailbox_key,
                uidvalidity=uidvalidity,
                folder=selected_folder,
                deadline=deadline,
                legacy_last_uid=int(cursor or 0),
                uidnext=uidnext,
                **({"criteria": since_criteria(rules)} if rules else {}),
            )
            recover_legacy_candidates(account_ref, owner_key, mailbox_key, uidvalidity)
            logger.info("IMAP pipeline metadata scan %s: %s", mailbox_key, pipeline_result)
            try:
                mail.close()
            finally:
                mail.logout()
            completed = True
            return True
        window_end = min(window_start + UID_SCAN_WINDOW - 1, 4294967295)
        window_end = min(window_end, uidnext - 1)
        if window_start > window_end:
            historical_ordered = []
            status, search_data = "OK", [b""]
        else:
            status, search_data = mail.uid(
                "search", None, "UID", f"{window_start}:{window_end}", *since_criteria(rules)
            )
        if status != "OK":
            logger.warning("Bounded UID search failed on mailbox %s. Status=%s", mailbox_key, status)
            mail.close()
            mail.logout()
            return False
        historical_ordered = sorted(
            int(value) for value in search_data[0].split() if window_start <= int(value) <= window_end
        )
        # A frozen UIDNEXT snapshot lets new mail arrive promptly during a
        # large historical catch-up without asking IMAP for an unbounded
        # response.  Tail work never moves ``scan_cursor`` below.
        tail_start = max(1, uidnext - UID_SCAN_WINDOW)
        tail_end = uidnext - 1
        if (tail_start, tail_end) == (window_start, window_end):
            tail_ordered = historical_ordered
        else:
            status, tail_search_data = mail.uid(
                "search", None, "UID", f"{tail_start}:{tail_end}", *since_criteria(rules)
            )
            if status != "OK":
                logger.warning("Live-tail UID search failed on mailbox %s. Status=%s", mailbox_key, status)
                mail.close()
                mail.logout()
                return False
            tail_ordered = sorted(
                int(value) for value in tail_search_data[0].split() if tail_start <= int(value) <= tail_end
            )
        from app.models import ImapMessageLedger

        candidate_uids = set(historical_ordered) | set(tail_ordered)
        db = _get_db_session()
        try:
            ledger_query = db.query(ImapMessageLedger.uid).filter_by(
                owner_key=owner_key, mailbox_key=mailbox_key, uidvalidity=str(uidvalidity)
            )
            if candidate_uids:
                ledger_query = ledger_query.filter(ImapMessageLedger.uid.in_(candidate_uids))
            else:
                ledger_query = ledger_query.filter(ImapMessageLedger.uid == -1)
            durable_uids = {row[0] for row in ledger_query.all()}
            retry_rows = (
                db.query(ImapMessageLedger.uid, ImapMessageLedger.attempts, ImapMessageLedger.updated_at)
                .filter_by(owner_key=owner_key, mailbox_key=mailbox_key, uidvalidity=str(uidvalidity))
                .filter(~ImapMessageLedger.state.in_(("completed", "vanished")))
                .order_by(ImapMessageLedger.attempts.asc(), ImapMessageLedger.uid.asc())
                .limit(POLL_BATCH_SIZE * 4)
                .all()
            )
            total_attempts = (
                db.query(func.coalesce(func.sum(ImapMessageLedger.attempts), 0))
                .filter_by(owner_key=owner_key, mailbox_key=mailbox_key, uidvalidity=str(uidvalidity))
                .scalar()
                or 0
            )
        finally:
            db.close()
        # Retries come from the durable ledger and therefore remain eligible
        # even when they are below the current historical cursor.
        historical_new_uids = [uid for uid in historical_ordered if uid not in durable_uids and uid > cursor]
        tail_new_uids = [
            uid
            for uid in reversed(tail_ordered)
            if uid not in durable_uids and uid > cursor and uid not in historical_new_uids
        ]
        retry_now = datetime.now(timezone.utc)
        retry_candidates = []
        for row in retry_rows:
            # Keep compatibility with lightweight query fakes used by callers
            # which still return the pre-backoff two-column shape.
            uid, attempts = row[0], row[1]
            updated_at = row[2] if len(row) > 2 else None
            if _retry_backoff_ready(attempts, updated_at, now=retry_now):
                retry_candidates.append((uid, attempts))
        retry_uids = [uid for uid, _attempts in retry_candidates]
        retry_attempts = {uid: attempts or 0 for uid, attempts in retry_candidates}
        # Lowest-attempt failures lead so permanent failures rotate rather than
        # repeatedly consuming the retry share ahead of their peers.
        retry_uids.sort(key=lambda uid: (retry_attempts.get(uid, 0), uid))
        if tail_new_uids:
            selected_uids = _fair_poll_batch_with_tail(
                historical_new_uids,
                tail_new_uids,
                retry_uids,
                batch_size=POLL_BATCH_SIZE,
                # Each fetched message increments this durable total. Rotating
                # the leading class prevents history, fresh tail mail, and
                # retries from starving when a deadline permits one attempt.
                rotation=total_attempts % 3,
            )
        else:
            # Preserve the established two-class fair rotation when the tail
            # overlaps the history window (or is already complete).
            selected_uids = _fair_poll_batch(
                historical_new_uids,
                retry_uids,
                batch_size=POLL_BATCH_SIZE,
                retry_first=(total_attempts % 2 == 0),
            )
        selected_uids = list(dict.fromkeys(selected_uids))
        # Once a successful bounded search contains no unclaimed UID, the
        # entire window is known to be safe to skip.  This prevents sparse UID
        # gaps from pinning a mailbox forever while never skipping a returned
        # message that still needs an attempt.
        if not historical_new_uids and window_end > cursor:
            db = _get_db_session()
            try:
                scan_cursor = (
                    db.query(ImapScanCursor).filter_by(mailbox_key=account_hash, uidvalidity=str(uidvalidity)).first()
                )
                if scan_cursor is None:
                    scan_cursor = ImapScanCursor(mailbox_key=account_hash, uidvalidity=str(uidvalidity))
                    db.add(scan_cursor)
                scan_cursor.last_uid = max(scan_cursor.last_uid or 0, window_end)
                db.commit()
                cursor = max(cursor, window_end)
            finally:
                db.close()
        metadata_safe_uids = set()
        metadata_candidates = list(dict.fromkeys(selected_uids + historical_new_uids + tail_new_uids + retry_uids))
        # Only accepted attachments trigger labels/deletion below. Proven
        # nameless text has no accepted attachment and needs no mailbox mutation,
        # even when those options are enabled for attachment-bearing messages.
        metadata_uids = metadata_candidates[:BODYSTRUCTURE_BATCH_SIZE]
        if metadata_uids:
            try:
                metadata_set = ",".join(str(uid) for uid in metadata_uids)
                metadata_status, metadata_data = mail.uid("fetch", metadata_set, "(UID BODYSTRUCTURE)")
                if metadata_status == "OK":
                    for item in metadata_data or []:
                        metadata_uid, structure = metadata_uid_and_structure(item)
                        if (
                            metadata_uid in metadata_uids
                            and structure is not None
                            and bodystructure_proves_no_named_attachment(structure)
                        ):
                            metadata_safe_uids.add(metadata_uid)
                else:
                    logger.warning("BODYSTRUCTURE fetch failed for %s; falling back to full payloads", mailbox_key)
            except SoftTimeLimitExceeded:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "BODYSTRUCTURE fetch unavailable for %s (%s); using full payloads", mailbox_key, type(exc).__name__
                )

        # Complete proven document-free UIDs before any BODY.PEEK work. A slow
        # payload retry must not consume the bounded poll before these cheap,
        # durable cursor/ledger advances are recorded. The remaining payload
        # order is unchanged, preserving the history/tail/retry fair rotation.
        selected_uids = list(metadata_safe_uids) + [uid for uid in selected_uids if uid not in metadata_safe_uids]
        msg_numbers = [str(uid).encode() for uid in selected_uids]
        had_failure = False
        deleted_any = False
        full_payload_attempts = 0
        deferred_payloads = 0
        metadata_completed = 0
        deadline_exhausted = False
        historical_payload_uids = {
            uid
            for uid in historical_new_uids
            if uid not in metadata_safe_uids and uid not in set(tail_ordered) and uid not in set(retry_uids)
        }
        historical_admission = None

        for num in msg_numbers:
            if time.monotonic() >= deadline:
                deadline_exhausted = True
                break
            uid = int(num)
            if uid in metadata_safe_uids:
                ledger_id = _ledger_get_or_create(owner_key, mailbox_key, uidvalidity, uid)
                if ledger_id is None:
                    continue
                if uid in historical_ordered:
                    durable_uids.add(uid)
                cursor_target = _historical_cursor_target(historical_ordered, durable_uids, cursor)
                if cursor_target > cursor:
                    db = _get_db_session()
                    try:
                        scan_cursor = (
                            db.query(ImapScanCursor)
                            .filter_by(mailbox_key=account_hash, uidvalidity=str(uidvalidity))
                            .first()
                        )
                        if scan_cursor is None:
                            scan_cursor = ImapScanCursor(mailbox_key=account_hash, uidvalidity=str(uidvalidity))
                            db.add(scan_cursor)
                        scan_cursor.last_uid = cursor_target
                        db.commit()
                        cursor = cursor_target
                    finally:
                        db.close()
                _ledger_finish(ledger_id, state="completed", message_id=f"<imap-uid-{uidvalidity}-{uid}@{mailbox_key}>")
                metadata_completed += 1
                continue
            if uid in historical_payload_uids:
                if historical_admission is None:
                    historical_admission = _historical_payload_admission_available()
                if not historical_admission:
                    logger.info("Historical IMAP payload admission blocked UID %s", uid)
                    deferred_payloads += 1
                    continue
            if full_payload_attempts >= POLL_BATCH_SIZE:
                continue
            full_payload_attempts += 1
            # The ledger is committed first. If process creation fails or the
            # worker dies, a historical UID cannot be advanced beyond an
            # unrecorded message; the next poll will rediscover/retry it.
            ledger_id = _ledger_get_or_create(owner_key, mailbox_key, uidvalidity, uid)
            if ledger_id is None:
                continue
            if uid in historical_ordered:
                durable_uids.add(uid)
            cursor_target = _historical_cursor_target(historical_ordered, durable_uids, cursor)
            if cursor_target > cursor:
                db = _get_db_session()
                try:
                    scan_cursor = (
                        db.query(ImapScanCursor)
                        .filter_by(mailbox_key=account_hash, uidvalidity=str(uidvalidity))
                        .first()
                    )
                    if scan_cursor is None:
                        scan_cursor = ImapScanCursor(mailbox_key=account_hash, uidvalidity=str(uidvalidity))
                        db.add(scan_cursor)
                    scan_cursor.last_uid = cursor_target
                    db.commit()
                    cursor = cursor_target
                finally:
                    db.close()
            status, msg_data = mail.uid("fetch", num, "(BODY.PEEK[])")
            if status != "OK":
                logger.warning("Failed to fetch message %s in %s. Status=%s", num, mailbox_key, status)
                had_failure = True
                _ledger_finish(ledger_id, state="failed", error=f"fetch status {status}")
                continue

            raw_email = next((item[1] for item in msg_data if isinstance(item, tuple) and len(item) > 1), None)
            if not raw_email:
                absence_status, absence_data = mail.uid("search", None, "UID", f"{uid}:{uid}")
                absent = absence_status == "OK" and _uid_search_confirms_absent(absence_data, uid)
                if absent:
                    _ledger_finish(ledger_id, state="vanished", error="UID absent after empty fetch response")
                else:
                    had_failure = True
                    _ledger_finish(ledger_id, state="failed", error="empty fetch response")
                continue
            email_message = email.message_from_bytes(raw_email)
            msg_id = email_message.get("Message-ID")

            if not msg_id:
                msg_id = f"<imap-uid-{uidvalidity}-{uid}@{mailbox_key}>"
                logger.info("Message %s has no Message-ID; using UID identity", uid)

            # Process attachments using the resolved mime types / extensions.
            try:
                accepted = fetch_attachments_and_enqueue(
                    email_message,
                    owner_id=owner_id,
                    source_integration_id=source_integration_id,
                    effective_mime_types=effective_mime_types,
                    effective_extensions=effective_extensions,
                    ingestion_prefix=f"{owner_key}:{mailbox_key}:{uidvalidity}:{uid}",
                    background=uid not in tail_ordered,
                    **({"rules": rules} if rules else {}),
                    **({"keep_raw": raw_email} if keep_mails else {}),
                )
                _ledger_finish(ledger_id, state="completed", message_id=msg_id)
            except SoftTimeLimitExceeded:
                raise
            except Exception as exc:  # noqa: BLE001
                had_failure = True
                logger.exception("Attachment handoff failed for %s", msg_id)
                _ledger_finish(ledger_id, state="failed", message_id=msg_id, error=exc)
                continue

            if not accepted:
                _ledger_finish(ledger_id, state="completed", message_id=msg_id)
                continue

            if settings.imap_readonly_mode:
                logger.info("Readonly mode: skipping mailbox modifications for %s in %s", msg_id, mailbox_key)
            else:
                if is_gmail_host and gmail_apply_labels:
                    mark_as_processed_with_star(mail, num)
                    mark_as_processed_with_label(mail, num, label="Ingested")

                if delete_after_process:
                    logger.info("Deleting message %s from %s", num.decode(), mailbox_key)
                    # Deletion remains an explicit mailbox setting.  Normal
                    # ingestion never changes Seen state (BODY.PEEK above).
                    delete_status, _ = mail.uid("store", num, "+FLAGS", "\\Deleted")
                    if delete_status == "OK":
                        deleted_any = True

        if not settings.imap_readonly_mode and delete_after_process and deleted_any:
            mail.expunge()

        mail.close()
        mail.logout()
        completed = True
        logger.info(
            "IMAP poll summary mailbox=%s selected=%d metadata_completed=%d payload_attempts=%d "
            "payload_deferred=%d cursor=%d deadline_exhausted=%s elapsed_seconds=%.1f",
            mailbox_key,
            len(selected_uids),
            metadata_completed,
            full_payload_attempts,
            deferred_payloads,
            cursor,
            deadline_exhausted,
            time.monotonic() - poll_started,
        )
        logger.info("Finished processing mailbox %s", mailbox_key)
        return not had_failure

    except SoftTimeLimitExceeded:
        raise
    except Exception as e:
        logger.exception("Error pulling mailbox %s: %s", mailbox_key, e)
        return False
    finally:
        if mail is not None and not completed:
            _shutdown_imap_connection(mail)
        if pipeline_enabled:
            _pump_pipeline_account(account_ref)


def fetch_attachments_and_enqueue(
    email_message,
    owner_id: str | None = None,
    source_integration_id: int | None = None,
    effective_mime_types: frozenset[str] | None = None,
    effective_extensions: frozenset[str] | None = None,
    ingestion_prefix: str | None = None,
    background: bool = False,
    inbound_mail_id: int | None = None,
    rules: MailRules | None = None,
    keep_raw: bytes | None = None,
):
    """
    Extracts attachments from the email and processes only allowed file types.

    The caller is responsible for computing ``effective_mime_types`` and
    ``effective_extensions`` from the relevant :class:`ImapIngestionProfile` (or
    the global default) via :func:`app.utils.allowed_types.get_allowed_types_for_categories`
    before calling this function.  ``pull_inbox`` does this automatically.

    If either set is ``None`` the function falls back to the default category list
    so the function still works correctly when called directly in tests or from
    other contexts.

    If the attachment is a PDF (by extension or MIME type), it is enqueued for upload;
    any other allowed file is enqueued for conversion to PDF.

    Args:
        email_message: The parsed email message to extract attachments from.
        owner_id: Optional user identifier forwarded to ``process_document`` /
                  ``convert_to_pdf`` for multi-tenant attribution.
        effective_mime_types: Pre-computed frozenset of allowed MIME type strings.
        effective_extensions: Pre-computed frozenset of allowed file extension strings.
        inbound_mail_id: The stored mail the documents belong to (#1557), for mails that came over HTTP.
        rules: Set for a mailbox somebody connected by signing in; leaves out logos, machine-made text and sent mail.
        keep_raw: The mail as received, when its owner wants whole mails kept (#2118). Stored only if it brings a
                  document; needs ``ingestion_prefix`` and an owner.

    Returns True if at least one allowed attachment was processed.
    """
    if effective_mime_types is None or effective_extensions is None:
        effective_mime_types, effective_extensions = get_allowed_types_for_categories(DEFAULT_CATEGORIES)

    if rules is not None and sent_by_owner(email_message, rules.own_address):
        return False

    candidates: list[dict] = []
    for part_index, part in enumerate(email_message.walk()):
        if part.get_content_maintype() == "multipart":
            continue

        filename = _decode_attachment_filename(part)
        if filename is None:
            continue

        # Check if it's a PDF file by extension, regardless of MIME type
        is_pdf_by_extension = filename.lower().endswith(".pdf")

        mime_type = part.get_content_type()
        file_ext = os.path.splitext(filename)[1].lower()
        # XML is taken only when its content is an e-invoice (#1559), whatever the profile's categories say.
        xml_attachment = is_xml(filename, mime_type)

        # Accept file if it has an allowed MIME type, an allowed extension, OR is a PDF by extension
        if not xml_attachment and not accepted_type(filename, mime_type, effective_mime_types, effective_extensions):
            logger.info(
                "Skipping attachment %s (MIME: %s, ext: %s) — not in effective allowed set",
                filename,
                mime_type,
                file_ext,
            )
            continue

        if is_excluded_attachment(filename):
            logger.info("Skipping attachment %s — matches IMAP_ATTACHMENT_EXCLUDE_PATTERNS", filename)
            continue

        payload = _decode_attachment_payload(part)
        if payload is None:
            raise ValueError("Attachment payload could not be decoded")
        if xml_attachment and not syntax_of(payload):
            logger.info("Skipping attachment %s — XML that is not an e-invoice", filename)
            continue
        if rules is not None:
            reason = skip_reason(
                filename, mime_type, len(payload), embedded=bool(part.get("Content-ID")), payload=payload
            )
            if reason:
                logger.info("Skipping an attachment of a connected mailbox: %s", reason)
                continue
        candidates.append(
            {
                "index": part_index,
                "filename": filename,
                "mime_type": mime_type,
                "file_ext": file_ext,
                "is_pdf": mime_type == "application/pdf" or is_pdf_by_extension,
                "invoice": xml_attachment,
                "payload": payload,
                "digest": hashlib.sha256(payload).hexdigest(),
            }
        )

    # A PDF and its invoice XML in the same mail become one document: the XML goes into the PDF.
    by_index = {candidate["index"]: candidate for candidate in candidates}
    absorbed: set[int] = set()
    for xml_index, pdf_index in pair_mail_parts(candidates).items():
        pdf_part, xml_part = by_index[pdf_index], by_index[xml_index]
        if pdf_has_invoice(pdf_part["payload"]):
            absorbed.add(xml_index)  # the PDF already carries the invoice
            continue
        combined = embed_invoice_xml(pdf_part["payload"], xml_part["payload"])
        if combined is not None:
            pdf_part["payload"] = combined
            absorbed.add(xml_index)
            logger.info("Attached invoice XML %s to %s", xml_part["filename"], pdf_part["filename"])

    if keep_raw and candidates and ingestion_prefix and owner_id:
        from app.tasks.imap_intake import keep_mail

        inbound_mail_id = keep_mail(owner_id, keep_raw)

    has_attachment = False
    for candidate in candidates:
        if candidate["index"] in absorbed:
            continue
        filename = candidate["filename"]
        mime_type = candidate["mime_type"]
        payload = candidate["payload"]
        is_pdf = candidate["is_pdf"]
        # Attachment names are untrusted.  Keep the original name for the
        # document record while writing only a basename inside the workdir.
        safe_filename = os.path.basename(filename.replace("\\", "/"))
        if safe_filename in {"", ".", ".."}:
            safe_filename = "attachment"
        if ingestion_prefix:
            from app.tasks.imap_intake import prepare_imap_attachment

            # The key uses the attachment as received, so a re-run after a merge stays idempotent.
            prepare_kwargs = dict(
                owner_id=owner_id,
                source_integration_id=source_integration_id,
                idempotency_key=f"{ingestion_prefix}:{candidate['index']}:{candidate['digest']}",
                filename=safe_filename,
                payload=payload,
                mime_type=mime_type,
                is_pdf=is_pdf,
            )
            if inbound_mail_id is not None:
                prepare_kwargs["inbound_mail_id"] = inbound_mail_id
            if rules is not None and not rules.ai_processing:
                prepare_kwargs["ai_off"] = True
            prepare_imap_attachment(**prepare_kwargs, background=background)
        else:
            # Direct callers also need collision-free paths; scheduled imports
            # always use the durable intake path above.
            os.makedirs(settings.workdir, exist_ok=True)
            fd, file_path = tempfile.mkstemp(prefix="imap-", suffix=candidate["file_ext"], dir=settings.workdir)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
            task = process_document if is_pdf else convert_to_pdf
            task.delay(
                file_path,
                original_filename=safe_filename,
                owner_id=owner_id,
                source_integration_id=source_integration_id,
            )
        has_attachment = True
    return has_attachment


def _decode_attachment_payload(part):
    """Return attachment bytes, tolerating common malformed MIME encodings.

    ``email.message.Message.get_payload(decode=True)`` returns ``None`` for
    malformed base64/quoted-printable bodies and for ``message/rfc822`` parts,
    even when the original body is still present.  Treating that as a hard
    ingestion failure caused the same historical message to be retried forever.
    First use the stdlib decoder, then recover the raw payload using its
    declared transfer encoding.  Returning raw bytes for an invalid base64
    body preserves the evidence for downstream conversion instead of silently
    dropping the attachment.
    """
    raw = part.get_payload(decode=False)
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if isinstance(raw, list):
        # A message/rfc822 attachment exposes its nested Message as a list.
        # Serialize the nested message so .eml files remain ingestible.
        chunks = []
        for nested in raw:
            if hasattr(nested, "as_bytes"):
                chunks.append(nested.as_bytes())
            elif isinstance(nested, (bytes, bytearray)):
                chunks.append(bytes(nested))
        return b"".join(chunks) if chunks else None
    if not isinstance(raw, str):
        return None

    transfer_encoding = (part.get("Content-Transfer-Encoding") or "").strip().lower()
    if transfer_encoding == "base64":
        try:
            # Whitespace is valid line wrapping; all remaining characters must
            # be in the alphabet.  Strict validation avoids silently turning a
            # malformed body into unrelated binary data.
            encoded = b"".join(raw.encode("ascii").split())
            return base64.b64decode(encoded, validate=True)
        except (binascii.Error, UnicodeEncodeError, ValueError):
            logger.warning("Malformed base64 attachment %s; preserving raw body", part.get_filename())
            return raw.rstrip("\r\n").encode("ascii", errors="surrogateescape")
    elif transfer_encoding in {"quoted-printable", "quopri"}:
        return quopri.decodestring(raw.encode("ascii", errors="surrogateescape"))

    try:
        decoded = part.get_payload(decode=True)
    except (LookupError, ValueError, binascii.Error):
        decoded = None
    if isinstance(decoded, bytes):
        return decoded

    charset = part.get_content_charset() or "utf-8"
    try:
        return raw.encode(charset, errors="surrogateescape")
    except (LookupError, UnicodeEncodeError):
        return raw.encode("utf-8", errors="replace")


def _decode_attachment_filename(part):
    """Decode RFC 2047/RFC 2231 attachment names without losing fallbacks."""
    filename = part.get_filename()
    if filename is None:
        return None
    try:
        return str(make_header(decode_header(filename)))
    except (LookupError, UnicodeDecodeError, ValueError):
        logger.warning("Could not decode attachment filename %r; preserving it", filename)
        return filename


def _retry_backoff_ready(attempts, updated_at, *, now=None):
    """Return whether a failed ledger row is eligible for another attempt."""
    # Give the first retry a chance immediately; this keeps transient IMAP
    # fetch failures responsive.  Persistent poison rows are throttled from
    # their second attempt onward.
    if not updated_at or not attempts or int(attempts) <= 1:
        return True
    now = now or datetime.now(timezone.utc)
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    delay = min(
        RETRY_BACKOFF_MAX_SECONDS,
        RETRY_BACKOFF_BASE_SECONDS * (2 ** min(max(int(attempts) - 1, 0), 10)),
    )
    return (now - updated_at).total_seconds() >= delay


def email_already_has_label(mail, msg_id, label="Ingested"):
    """
    Checks if the given message (msg_id) has the specified Gmail label.
    Returns True if the label is found, False otherwise.
    """
    try:
        # Convert msg_id to bytes if it's an integer
        if isinstance(msg_id, int):
            msg_id = str(msg_id).encode()

        label_status, label_data = mail.uid("fetch", msg_id, "(X-GM-LABELS)")
        if label_status == "OK" and label_data and len(label_data) > 0:
            raw_labels = label_data[0][1].decode("utf-8", errors="ignore")
            if label in raw_labels:
                return True
    except Exception as e:
        logger.error("Failed to fetch labels for msg_id=%s: %s", msg_id, e)
    return False


def mark_as_processed_with_star(mail, msg_id):
    """Stars the email in Gmail."""
    try:
        mail.uid("store", msg_id, "+FLAGS", "\\Flagged")
        logger.info("Email %s starred in Gmail.", msg_id)
    except Exception as e:
        logger.error("Failed to star email %s: %s", msg_id, e)


def mark_as_processed_with_label(mail, msg_id, label="Ingested"):
    """Adds a custom label to the email in Gmail."""
    try:
        mail.uid("store", msg_id, "+X-GM-LABELS", label)
        logger.info("Email %s labeled '%s' in Gmail.", msg_id, label)
    except Exception as e:
        logger.error("Failed to label email %s with %s: %s", msg_id, label, e)


def find_all_mail_folder(mail):
    """
    Attempts to select the Gmail All Mail folder using known localized names.
    Falls back to using XLIST if needed.
    Returns the folder name if found, otherwise None.
    """
    COMMON_ALL_MAIL_NAMES = [
        "[Gmail]/Alle Nachrichten",
        "[Gmail]/All Mail",
        "[Gmail]/Todos",
        "[Gmail]/Tutte le mail",
        "[Gmail]/Tous les messages",
    ]
    # LIST/SPECIAL-USE discovery does not select the potentially million-row
    # All Mail folder.  Prefer the server-advertised \\All / \\AllMail flag and only
    # fall back to localized names when a provider does not advertise it.
    try:
        status, rows = mail.list("", "*")
        if status == "OK":
            for row in rows or []:
                text = row.decode("utf-8", errors="ignore") if isinstance(row, bytes) else str(row)
                match = re.fullmatch(r'\(([^)]*)\)\s+(?:NIL|"(?:\\.|[^"\\])*")\s+"((?:\\.|[^"\\])*)"\s*', text)
                if match is None:
                    continue
                flags = set(match.group(1).upper().split())
                if flags & {"\\ALL", "\\ALLMAIL"}:
                    return match.group(2)
    except SoftTimeLimitExceeded:
        raise
    except Exception:  # noqa: BLE001
        logger.debug("Gmail LIST All Mail discovery unavailable")

    # XLIST is a legacy fallback.  Query capabilities only after LIST so the
    # normal Gmail path remains one discovery command plus one final SELECT.
    try:
        capabilities = get_capabilities(mail)
    except (TypeError, ValueError):
        # Lightweight IMAP fakes and a few older servers may not return the
        # two-item CAPABILITY tuple; continue with the localized-name fallback.
        capabilities = []
    if "XLIST" in capabilities:
        candidate = find_all_mail_xlist(mail)
        if candidate:
            return candidate

    # Compatibility fallback for older IMAP servers without XLIST or
    # SPECIAL-USE LIST.  This is intentionally last because SELECT is costly.
    for candidate in COMMON_ALL_MAIL_NAMES:
        status, _ = mail.select(f'"{candidate}"', readonly=True)
        if status == "OK":
            return candidate
    return None


def get_capabilities(mail):
    """Returns a list of capabilities supported by the IMAP server."""
    typ, data = mail.capability()
    if typ == "OK" and data:
        caps = data[0].decode("utf-8", errors="ignore").upper().split()
        return caps
    return []


def find_all_mail_xlist(mail):
    """
    Uses XLIST to discover the mailbox flagged as All Mail.
    Returns the folder name if found, otherwise None.
    """
    tag = mail._new_tag().decode("ascii")
    command_str = f'{tag} XLIST "" "*"'
    mail.send((command_str + "\r\n").encode("utf-8"))

    all_mail_folder = None
    while True:
        line = mail.readline()
        if not line:
            break
        line_str = line.decode("utf-8", errors="ignore").strip()
        if line_str.upper().startswith("* XLIST ") and "\\ALLMAIL" in line_str.upper():
            match = re.search(r'"([^"]+)"$', line_str)
            if match:
                candidate = match.group(1)
                logger.info("Found All Mail folder via XLIST: %s", candidate)
                all_mail_folder = candidate
        if line_str.startswith(tag):
            break
    return all_mail_folder
