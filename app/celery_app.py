# app/celery_app.py

import logging
import os
from typing import Any

from celery import Celery, bootsteps, current_task
from celery.signals import (
    after_setup_logger,
    after_setup_task_logger,
    beat_init,
    before_task_publish,
    task_failure,
    task_postrun,
    worker_process_init,
    worker_ready,
)

from app.config import settings
from app.utils.celery_redis_backend import assert_redis_backend_writable, is_redis_backend
from app.utils.log_safety import restrict_sensitive_provider_logging

logger = logging.getLogger(__name__)

# Celery replaces/configures loggers during worker startup, so apply the
# safeguard both now and after Celery has installed its handlers.
restrict_sensitive_provider_logging()

# Apply the per-account AI switch to every task that names a file or an owner.
from app.utils.ai_consent import install_celery_guard  # noqa: E402

install_celery_guard()
after_setup_logger.connect(restrict_sensitive_provider_logging)
after_setup_task_logger.connect(restrict_sensitive_provider_logging)

celery = Celery(
    "document_processor",
    broker=settings.effective_celery_broker_url,
    backend=settings.effective_celery_result_backend,
)

# Celery's stock Redis backend does not retry ReadOnlyError after a Redis
# primary is demoted.  Our backend resets its cached pool before retrying so
# HAProxy can route the next connection to the new writable primary.
if is_redis_backend(settings.effective_celery_result_backend):
    celery.backend_cls = "app.utils.celery_redis_backend:FailoverAwareRedisBackend"


# Optionally add this line to retain connection retry behavior at startup:
celery.conf.broker_connection_retry_on_startup = True
celery.conf.result_backend_always_retry = True
celery.conf.result_backend_max_retries = 20
celery.conf.result_backend_base_sleep_between_retries_ms = 100
celery.conf.result_backend_max_sleep_between_retries_ms = 2000

# Redis emulates priorities with separate lists.  Explicitly enable priority
# ordering so normal priority-0 uploads are consumed before priority-9 corpus
# backfills on the shared document queue.
celery.conf.broker_transport_options = {
    "queue_order_strategy": "priority",
    "priority_steps": list(range(10)),
}

# A Redis server or proxy that vanishes with its host leaves connections that look
# open. Without these limits, publishing a task waits for an answer forever (#902).
# The worker's own waiting connection is watched by kombu's health check.
if is_redis_backend(settings.effective_celery_broker_url):
    celery.conf.broker_transport_options.update(
        {"socket_connect_timeout": 5, "socket_timeout": 30, "socket_keepalive": True}
    )
if is_redis_backend(settings.effective_celery_result_backend):
    celery.conf.redis_socket_connect_timeout = 5
    celery.conf.redis_socket_timeout = 30
    celery.conf.redis_socket_keepalive = True

#: Queue for work that may take many minutes: research over the archive, exports, imports and clean-ups.
#: The name dates from its first use and stays, because workers of existing installations listen to it.
LONG_JOB_QUEUE = "knowledge_research"
#: A task on upload_maintenance must end within this time (see the routes below).
LONGEST_MAINTENANCE_TASK_SECONDS = 330

# Set the default queue and routing so that tasks are enqueued on "document_processor"
celery.conf.task_default_queue = "document_processor"
celery.conf.task_routes = {
    "app.tasks.repair_text.repair_backlog_document": {"queue": "text_repair_backlog"},
    "app.tasks.clean_scan_pages.clean_scan_pages": {"queue": "document_processor"},
    "app.tasks.text_layer_backfill.add_text_layer": {"queue": "document_processor"},
    "app.tasks.text_layer_backfill.replace_delivered_copy": {"queue": settings.celery_upload_queue},
    "app.tasks.imap_tasks.pull_all_inboxes": {"queue": "imap_polling"},
    "app.imap_pipeline.download_imap_batch": {"queue": "imap_download_backlog"},
    "app.tasks.knowledge_research.run_knowledge_research": {"queue": LONG_JOB_QUEUE},
    # upload_maintenance has one slot, shared by the upload dispatcher (every 5 seconds) and the copy of
    # new originals (every minute). Jobs that may run longer than LONGEST_MAINTENANCE_TASK_SECONDS would
    # hold up both, so they run on the queue for long background work, which every deployment consumes.
    "app.tasks.agent_notes.write_notes": {"queue": LONG_JOB_QUEUE},
    "app.tasks.agent_sidecar.backfill_agent_sidecars": {"queue": LONG_JOB_QUEUE},
    "app.tasks.archive_sort.run_archive_sort": {"queue": LONG_JOB_QUEUE},
    "app.tasks.attention_backfill.backfill_attention_items": {"queue": LONG_JOB_QUEUE},
    "app.tasks.attention_digest.send_attention_digests": {"queue": LONG_JOB_QUEUE},
    "app.tasks.assignment_rules.apply_rules": {"queue": LONG_JOB_QUEUE},
    "app.tasks.binder_export.build_binder": {"queue": LONG_JOB_QUEUE},
    "app.tasks.box_sign_in.renew_box_sign_ins": {"queue": LONG_JOB_QUEUE},
    "app.tasks.demo_cleanup.wipe_demo": {"queue": LONG_JOB_QUEUE},
    "app.tasks.emergency_folder.advance_emergency_folders": {"queue": LONG_JOB_QUEUE},
    "app.tasks.correct_text.write_corrected_text": {"queue": "document_processor"},
    "app.tasks.correct_text.refresh_search_of": {"queue": LONG_JOB_QUEUE},
    "app.tasks.signed_letters.check_signed_letter": {"queue": LONG_JOB_QUEUE},
    "app.tasks.signed_letters.read_signatures": {"queue": LONG_JOB_QUEUE},
    "app.tasks.signed_letters.replace_signed_copy": {"queue": settings.celery_upload_queue},
    "app.tasks.letters.refresh_letters": {"queue": LONG_JOB_QUEUE},
    "app.tasks.storage_links.end_storage_links": {"queue": settings.celery_upload_queue},
    "app.tasks.matters.judge_matter_questions": {"queue": LONG_JOB_QUEUE},
    "app.tasks.paperless_import.run_paperless_import": {"queue": LONG_JOB_QUEUE},
    "app.tasks.projects.*": {"queue": LONG_JOB_QUEUE},
    "app.tasks.contract_reviews.*": {"queue": LONG_JOB_QUEUE},
    "app.tasks.duplicate_check.check_tribe_post": {"queue": "document_processor"},
    "app.tasks.duplicate_check.file_held_document": {"queue": "document_processor"},
    "app.tasks.duplicate_check.tend_duplicates": {"queue": LONG_JOB_QUEUE},
    "app.tasks.regular_mail.find_missing_mail": {"queue": LONG_JOB_QUEUE},
    "app.tasks.stamp_renewal.renew_stamps": {"queue": LONG_JOB_QUEUE},
    # A warning must not wait behind documents or long jobs.
    "app.tasks.security_alerts.send_security_alerts": {"queue": "upload_maintenance"},
    "app.tasks.security_alerts.tend_security_events": {"queue": LONG_JOB_QUEUE},
    "app.tasks.tax_export.build_tax_export": {"queue": LONG_JOB_QUEUE},
    "app.tasks.tax_review.review_tax_suggestions": {"queue": LONG_JOB_QUEUE},
    "app.tasks.tax_review.sort_tax_suggestions": {"queue": LONG_JOB_QUEUE},
    "app.tasks.trash_purge.purge_trash": {"queue": LONG_JOB_QUEUE},
    # Quick, but like projects and the trash it needs the vector index, whose settings the worker for
    # upload_maintenance often does not have.
    "queue_vector_reindex": {"queue": LONG_JOB_QUEUE},
    "app.tasks.batch_tasks.sync_search_index": {"queue": "search_index"},
    "app.tasks.prepare_delivery_copy.prepare_delivery_copy": {"queue": "pdf_tools"},
    # The dispatcher only publishes durable outbox entries.  It must not wait
    # behind OCR/AI work on the document queue: its lease is deliberately
    # short and a delayed dispatcher would otherwise re-publish valid claims.
    "app.tasks.dispatch_uploads.dispatch_upload_item": {"queue": "upload_maintenance"},
    "app.tasks.dispatch_uploads.dispatch_upload_outbox": {"queue": "upload_maintenance"},
    "app.tasks.dispatch_uploads.reconcile_upload_states": {"queue": "upload_maintenance"},
    # External delivery is isolated from OCR/AI and mailbox intake when a
    # dedicated upload worker is deployed. Keep this allowlist explicit: the
    # upload modules contain the actual provider tasks, while send_to_all and
    # maintenance tasks must remain on their existing queues.
    "app.tasks.upload_to_dropbox.upload_to_dropbox": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_email.upload_to_email": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_ftp.upload_to_ftp": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_google_drive.upload_to_google_drive": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_icloud.upload_to_icloud": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_nextcloud.upload_to_nextcloud": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_notion.upload_to_notion_global": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_onedrive.upload_to_onedrive": {"queue": settings.celery_upload_queue},
    "app.tasks.paper_number.send_paper_number": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_paperless.upload_to_paperless": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_s3.upload_to_s3": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_s3_secondary.upload_to_s3_secondary": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_sftp.upload_to_sftp": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_sharepoint.upload_to_sharepoint": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_user_integration.upload_to_user_integration": {"queue": settings.celery_upload_queue},
    "app.tasks.upload_to_webdav.upload_to_webdav": {"queue": settings.celery_upload_queue},
    "app.tasks.trashed_copies.settle_trashed_copies": {"queue": settings.celery_upload_queue},
    "app.tasks.outgoing_webhook.send_tribe_webhook": {"queue": settings.celery_upload_queue},
    "app.tasks.outgoing_webhook.*": {"queue": "upload_maintenance"},
    # Agent-readable companion files (#1578) are small second uploads to the same destinations.
    "app.tasks.agent_sidecar.deliver_agent_sidecar": {"queue": settings.celery_upload_queue},
    "app.tasks.agent_sidecar.withdraw_agent_sidecars": {"queue": "upload_maintenance"},
    "app.tasks.agent_sidecar.deliver_context_file": {"queue": settings.celery_upload_queue},
    "app.tasks.agent_sidecar.write_property_index": {"queue": settings.celery_upload_queue},
    "app.tasks.bank_statements.read_bank_statement": {"queue": "document_processor"},
    "app.tasks.bank_statements.read_bank_statement_with_ai": {"queue": "document_processor"},
    "app.tasks.payment_matching.match_payments": {"queue": "document_processor"},
    "app.tasks.bank_consents.*": {"queue": "default"},
    # Health checks must remain timely while historical documents drain.
    "app.tasks.monitor_stalled_steps.monitor_stalled_steps": {"queue": "upload_maintenance"},
    "app.tasks.fact_reminders.send_fact_reminders": {"queue": "upload_maintenance"},
    "app.tasks.subscription_tasks.give_referral_months": {"queue": "upload_maintenance"},
    "app.tasks.subscription_tasks.advance_tribe_trials": {"queue": "upload_maintenance"},
    "app.tasks.subscription_tasks.send_tribe_fair_use_notes": {"queue": "upload_maintenance"},
    "app.tasks.receipt_reminders.send_receipt_reminders": {"queue": "upload_maintenance"},
    "app.tasks.agent_notes.*": {"queue": "upload_maintenance"},
    "app.tasks.tax_export.delete_expired_tax_exports": {"queue": "upload_maintenance"},
    "app.tasks.binder_export.delete_expired_binders": {"queue": "upload_maintenance"},
    "app.tasks.demo_cleanup.expire_demo_accounts": {"queue": "upload_maintenance"},
    "app.tasks.bootstrap_admin.move_late_arrivals": {"queue": "upload_maintenance"},
    "app.tasks.app_welcome.send_due_app_codes": {"queue": "upload_maintenance"},
    "app.tasks.original_copy.copy_new_originals": {"queue": "upload_maintenance"},
    "app.tasks.storage_copies.queue_storage_copies": {"queue": "upload_maintenance"},
    "app.tasks.arrival_stamp.stamp_new_originals": {"queue": "upload_maintenance"},
    "app.tasks.inbound_mail.*": {"queue": "upload_maintenance"},
    "app.tasks.sftp_intake.ingest_sftp_uploads": {"queue": "upload_maintenance"},
    "app.tasks.uptime_kuma_tasks.ping_uptime_kuma": {"queue": "upload_maintenance"},
    # Backups may be isolated on a dedicated worker in production. The default
    # remains document_processor for standalone deployments.
    "app.tasks.backup_tasks.create_backup": {"queue": settings.celery_backup_queue},
    "app.tasks.backup_tasks.cleanup_old_backups": {"queue": settings.celery_backup_queue},
    "app.tasks.backup_tasks.verify_backup_restore": {"queue": settings.celery_backup_queue},
    # Split dry run (#1355): light PDF text reads, kept with document work.
    "scan_split_candidates": {"queue": "document_processor"},
    "recalculate_split_proposal": {"queue": "document_processor"},
    "carveout_dry_run": {"queue": "document_processor"},
    "carveout_deliver": {"queue": "document_processor"},
    "split_incoming_document": {"queue": "document_processor"},
    "apply_document_merge": {"queue": "document_processor"},
    "run_fact_backfill": {"queue": "document_processor"},
    "convert_corpus_document": {"queue": "document_processor"},
    "check_page_completeness": {"queue": "document_processor"},
    "resume_stalled_splits": {"queue": "default"},
    "app.tasks.*": {"queue": "document_processor"},
}


# Do not reserve a corpus of work inside one worker process; urgent mail and
# small batches need a chance to run between individual pipeline stages.
celery.conf.worker_prefetch_multiplier = 1


@before_task_publish.connect
def preserve_bulk_upload_priority(headers=None, properties=None, **kwargs):
    """Propagate the admission priority to downstream OCR/AI/delivery tasks."""
    from app.utils.upload_priority import inherit_upload_priority

    if headers is not None and properties is not None:
        inherit_upload_priority(headers, properties, getattr(current_task, "request", None))


class ResultBackendWriteabilityCheck(bootsteps.StartStopStep):
    """Refuse to consume tasks when the Redis result backend is read-only."""

    label = "Redis result-backend writeability check"

    def start(self, worker) -> None:
        backend_url = settings.effective_celery_result_backend
        if not is_redis_backend(backend_url):
            logger.info("Skipping Redis writeability check for non-Redis result backend")
            return

        try:
            assert_redis_backend_writable(backend_url)
        except RuntimeError as exc:
            logger.critical("Worker startup aborted: %s", exc)
            raise
        logger.info("Redis result backend is writable")


celery.steps["worker"].add(ResultBackendWriteabilityCheck)


@worker_process_init.connect
def reset_database_pool_after_fork(**kwargs):
    """Discard database connections inherited by a prefork worker child.

    ``celery_worker`` reads database-backed schedules while the worker parent is
    starting.  A prefork child must never reuse a DBAPI connection opened by
    that parent (or by a sibling), because concurrent use corrupts the wire
    protocol and can make an otherwise empty fresh installation hang.

    ``close=False`` replaces the child's pool without closing descriptors that
    still belong to the parent process.
    """
    from app.database import engine

    engine.dispose(close=False)
    # Connected here, so that tasks run eagerly inside the API leave its pool alone.
    task_postrun.connect(release_database_connections, weak=False, dispatch_uid="docuelevate_release_connections")


@worker_ready.connect
@beat_init.connect
def release_database_connections(**kwargs: Any) -> None:
    """Give idle database connections back after start-up and after each task.

    Worker processes spend most of their time waiting. With a filled pool in each
    of them, a few pods use up PostgreSQL's connection limit without any work (#1787).
    """
    from app.database import release_idle_connections

    try:
        release_idle_connections()
    except Exception:
        logger.warning("Could not close idle database connections", exc_info=True)


# Mapping of document pipeline task names to the positional index of ``file_id``
# in their ``args`` tuple.  These indices correspond to the task signatures:
#   process_with_ocr(filename, file_id, ...)          → index 1
#   extract_metadata_with_gpt(filename, text, file_id) → index 2
#   embed_metadata_into_pdf(path, text, metadata, file_id) → index 3
# Tasks that always pass ``file_id`` as a keyword argument
# (e.g. ``process_document``, ``finalize_document_storage``) are not listed
# here — their ``file_id`` is found via ``kwargs`` instead.
_FILE_ID_ARG_INDEX: dict[str, int] = {
    "app.tasks.clean_scan_pages.clean_scan_pages": 1,
    "app.tasks.process_with_ocr.process_with_ocr": 1,
    "app.tasks.extract_metadata_with_gpt.extract_metadata_with_gpt": 2,
    "app.tasks.embed_metadata_into_pdf.embed_metadata_into_pdf": 3,
}


def _dispatch_user_failure_notification(sender, exception, args: list | None, kwargs: dict | None) -> None:
    """Best-effort per-user failure notification for document pipeline tasks.

    Extracts ``file_id`` from the failed task's arguments, looks up the owning
    user from the database, and dispatches a ``document.failed`` notification.
    """
    from app.database import SessionLocal
    from app.models import FileRecord
    from app.utils.user_notification import notify_user_document_failed

    task_name = sender.name if sender else ""
    if not task_name.startswith("app.tasks."):
        return

    # 1. Resolve file_id from kwargs or positional args
    file_id = (kwargs or {}).get("file_id")
    if file_id is None:
        idx = _FILE_ID_ARG_INDEX.get(task_name)
        if idx is not None and args and len(args) > idx:
            val = args[idx]
            if isinstance(val, int):
                file_id = val

    if file_id is None:
        return

    # 2. Look up owner from the database
    with SessionLocal() as db:
        record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        if not record or not record.owner_id:
            return
        owner_id = record.owner_id
        filename = record.original_filename or record.local_filename or "unknown"

    # 3. Dispatch per-user notification
    error_msg = f"{type(exception).__name__}: {exception}" if exception else "Unknown error"
    if task_name == "app.tasks.extract_metadata_with_gpt.extract_metadata_with_gpt":
        from app.utils.i18n import translate

        error_msg = translate("ai_quality.provider_error")
    notify_user_document_failed(
        owner_id=owner_id,
        filename=os.path.basename(filename),
        error=error_msg,
        file_id=file_id,
    )


@worker_ready.connect
def init_sentry_on_worker_ready(**kwargs):
    """Initialise Sentry SDK in the Celery worker process."""
    from app.utils.sentry import init_sentry

    init_sentry(integrations_extra=["celery"])


@task_failure.connect
def task_failure_handler(
    sender=None, task_id=None, exception=None, args=None, kwargs=None, traceback=None, einfo=None, **kw
):
    """Handler for Celery task failures to send notifications"""
    if getattr(settings, "notify_on_task_failure", True):
        try:
            # Import here to avoid circular imports
            from app.utils.notification import notify_celery_failure

            task_name = sender.name if sender else "Unknown"
            # Arguments and exception text can include document content,
            # private provider names or routing information from a QR sheet.
            redact = task_name == "app.tasks.extract_metadata_with_gpt.extract_metadata_with_gpt" or bool(
                (kwargs or {}).get("recipient_sheet_id") or (kwargs or {}).get("addressee_ids")
            )
            notify_celery_failure(
                task_name=task_name,
                task_id=task_id or "N/A",
                exc=RuntimeError(type(exception).__name__) if redact else exception,
                args=[] if redact else (args or []),
                kwargs={} if redact else (kwargs or {}),
            )
        except Exception as e:
            logger.exception(f"Failed to send task failure notification: {e}")

    # Also dispatch a per-user failure notification for document pipeline tasks
    try:
        _dispatch_user_failure_notification(sender, exception, args, kwargs)
    except Exception:
        logger.warning("Could not dispatch per-user failure notification", exc_info=True)
