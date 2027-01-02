#!/usr/bin/env python3

import logging

from celery.schedules import crontab

# Ensure tasks are loaded
from app import tasks  # noqa: F401 - Imports app/tasks.py so Celery can register tasks

# Import the shared Celery instance
from app.celery_app import celery
from app.config import settings
from app.imap_pipeline import download_imap_batch, publish_candidate_batches  # noqa: F401
from app.tasks.agent_notes import write_all_notes, write_notes  # noqa: F401
from app.tasks.agent_sidecar import (  # noqa: F401
    backfill_agent_sidecars,
    deliver_agent_sidecar,
    deliver_context_file,
    withdraw_agent_sidecars,
)
from app.tasks.app_welcome import send_due_app_codes  # noqa: F401
from app.tasks.archive_sort import run_archive_sort  # noqa: F401
from app.tasks.arrival_stamp import stamp_new_originals  # noqa: F401
from app.tasks.assignment_rules import apply_rules  # noqa: F401
from app.tasks.attention_backfill import backfill_attention_items  # noqa: F401
from app.tasks.attention_digest import send_attention_digests  # noqa: F401
from app.tasks.automation_tasks import deliver_automation_hook_task  # noqa: F401
from app.tasks.backup_tasks import (  # noqa: F401
    DAILY_BACKUP_AT,
    WEEKLY_BACKUP_AT,
    cleanup_old_backups,
    create_backup,
    verify_backup_restore,
)
from app.tasks.bank_consents import fetch_all_bank_consents, fetch_bank_consent  # noqa: F401
from app.tasks.bank_statements import read_bank_statement  # noqa: F401
from app.tasks.batch_tasks import (  # noqa: F401
    backfill_missing_metadata,
    cleanup_temp_files,
    expire_shared_links,
    process_new_documents,
    prune_old_notifications,
    prune_processing_logs,
    reprocess_failed_documents,
    sync_search_index,
)
from app.tasks.binder_export import build_binder, delete_expired_binders  # noqa: F401
from app.tasks.bootstrap_admin import move_late_arrivals  # noqa: F401
from app.tasks.box_sign_in import renew_box_sign_ins  # noqa: F401
from app.tasks.carveout import carveout_deliver, carveout_dry_run  # noqa: F401
from app.tasks.check_credentials import check_credentials
from app.tasks.classify_document import classify_document_task  # noqa: F401
from app.tasks.clean_scan_pages import clean_scan_pages  # noqa: F401
from app.tasks.compute_embedding import backfill_missing_embeddings, compute_document_embedding  # noqa: F401
from app.tasks.contract_reviews import check_contracts, review_contracts  # noqa: F401
from app.tasks.convert_to_pdf import convert_to_pdf  # noqa: F401
from app.tasks.convert_to_pdfa import convert_to_pdfa  # noqa: F401
from app.tasks.corpus_conversion import convert_corpus_document  # noqa: F401
from app.tasks.correct_text import refresh_search_of, write_corrected_text  # noqa: F401
from app.tasks.demo_cleanup import expire_demo_accounts_task, wipe_demo_task  # noqa: F401
from app.tasks.dispatch_uploads import (  # noqa: F401
    dispatch_upload_item,
    dispatch_upload_outbox,
    reconcile_upload_states,
)
from app.tasks.document_bridge import deliver_document_bridge  # noqa: F401
from app.tasks.document_merge import apply_document_merge  # noqa: F401
from app.tasks.document_split import recalculate_split_proposal, scan_split_candidates  # noqa: F401
from app.tasks.dropbox_corpus_import import run_dropbox_corpus_import  # noqa: F401
from app.tasks.duplicate_check import file_held_document, tend_duplicates  # noqa: F401
from app.tasks.embed_metadata_into_pdf import embed_metadata_into_pdf  # noqa: F401
from app.tasks.emergency_folder import advance_emergency_folders  # noqa: F401
from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt  # noqa: F401
from app.tasks.fact_backfill import run_fact_backfill  # noqa: F401
from app.tasks.fact_reminders import send_fact_reminders  # noqa: F401
from app.tasks.finalize_document_storage import finalize_document_storage  # noqa: F401
from app.tasks.imap_tasks import pull_all_inboxes  # noqa: F401
from app.tasks.inbound_mail import process_inbound_mail, sweep_inbound_mails, sync_mail_copies  # noqa: F401
from app.tasks.knowledge_research import cleanup_knowledge_research_jobs, run_knowledge_research  # noqa: F401
from app.tasks.letters import refresh_letters  # noqa: F401
from app.tasks.matters import judge_matter_questions, tend_matters  # noqa: F401
from app.tasks.monitor_stalled_steps import monitor_stalled_steps  # noqa: F401
from app.tasks.original_copy import copy_new_originals  # noqa: F401

# **Ensure all tasks are imported before Celery starts**
from app.tasks.outgoing_webhook import purge_webhook_calls, send_tribe_webhook, send_waiting_webhooks  # noqa: F401
from app.tasks.page_completeness import check_page_completeness  # noqa: F401
from app.tasks.paper_number import send_paper_number  # noqa: F401
from app.tasks.paperless_import import run_paperless_import  # noqa: F401
from app.tasks.payment_matching import match_payments  # noqa: F401
from app.tasks.prepare_delivery_copy import prepare_delivery_copy  # noqa: F401
from app.tasks.process_document import process_document  # noqa: F401
from app.tasks.process_with_azure_document_intelligence import process_with_azure_document_intelligence  # noqa: F401
from app.tasks.process_with_ocr import process_with_ocr  # noqa: F401
from app.tasks.projects import (  # noqa: F401
    match_project_documents,
    suggest_projects_for_all,
    suggest_projects_for_owner,
    suggest_similar_project,
)
from app.tasks.protection_backfill import run_protection_backfill  # noqa: F401
from app.tasks.receipt_reminders import send_receipt_reminders  # noqa: F401
from app.tasks.reconcile_file_privacy import reconcile_file_privacy  # noqa: F401
from app.tasks.refine_text_with_gpt import refine_text_with_gpt  # noqa: F401
from app.tasks.regular_mail import find_missing_mail  # noqa: F401
from app.tasks.repair_text import repair_backlog_document  # noqa: F401
from app.tasks.rotate_pdf_pages import rotate_pdf_pages  # noqa: F401
from app.tasks.security_alerts import send_security_alerts, tend_security_events  # noqa: F401
from app.tasks.send_to_all import send_to_all_destinations  # noqa: F401
from app.tasks.sftp_intake import ingest_sftp_uploads  # noqa: F401
from app.tasks.signed_letters import check_signed_letter, read_signatures, replace_signed_copy  # noqa: F401
from app.tasks.split_on_ingest import resume_stalled_splits, split_incoming_document  # noqa: F401
from app.tasks.stamp_renewal import renew_stamps  # noqa: F401
from app.tasks.storage_copies import queue_storage_copies  # noqa: F401
from app.tasks.storage_links import end_storage_links  # noqa: F401
from app.tasks.subscription_tasks import apply_pending_subscription_changes_all  # noqa: F401
from app.tasks.summary_backfill import start_summary_backfill, summarize_document  # noqa: F401
from app.tasks.tax_export import build_tax_export, delete_expired_tax_exports  # noqa: F401
from app.tasks.tax_review import review_tax_suggestions, sort_tax_suggestions  # noqa: F401
from app.tasks.text_layer_backfill import add_text_layer, replace_delivered_copy  # noqa: F401
from app.tasks.translate_to_default_language import translate_to_default_language  # noqa: F401
from app.tasks.trash_purge import purge_trash  # noqa: F401
from app.tasks.trashed_copies import settle_trashed_copies  # noqa: F401

# Import new send tasks
from app.tasks.upload_to_dropbox import upload_to_dropbox  # noqa: F401
from app.tasks.upload_to_email import upload_to_email  # noqa: F401
from app.tasks.upload_to_ftp import upload_to_ftp  # noqa: F401
from app.tasks.upload_to_google_drive import upload_to_google_drive  # noqa: F401
from app.tasks.upload_to_icloud import upload_to_icloud  # noqa: F401
from app.tasks.upload_to_nextcloud import upload_to_nextcloud  # noqa: F401
from app.tasks.upload_to_notion import upload_to_notion_global  # noqa: F401
from app.tasks.upload_to_onedrive import upload_to_onedrive  # noqa: F401
from app.tasks.upload_to_paperless import upload_to_paperless  # noqa: F401
from app.tasks.upload_to_s3 import upload_to_s3  # noqa: F401
from app.tasks.upload_to_s3_secondary import upload_to_s3_secondary  # noqa: F401
from app.tasks.upload_to_sftp import upload_to_sftp  # noqa: F401
from app.tasks.upload_to_sharepoint import upload_to_sharepoint  # noqa: F401
from app.tasks.upload_to_user_integration import upload_to_user_integration  # noqa: F401
from app.tasks.upload_to_webdav import upload_to_webdav  # noqa: F401
from app.tasks.upload_with_rclone import send_to_all_rclone_destinations, upload_with_rclone  # noqa: F401
from app.tasks.uptime_kuma_tasks import ping_uptime_kuma  # noqa: F401
from app.tasks.vector_index import (  # noqa: F401
    index_document_vectors,
    queue_vector_reindex,
    reindex_document_vectors,
)
from app.tasks.watch_folder_tasks import scan_all_watch_folders  # noqa: F401
from app.tasks.webhook_tasks import deliver_webhook_task  # noqa: F401

# Register the settings reload signal handler so workers pick up config changes
from app.utils.settings_sync import load_startup_settings, register_settings_reload_signal

logger = logging.getLogger(__name__)

# Settings saved in the admin area win over the environment, also for the beat schedule built below.
load_startup_settings()

register_settings_reload_signal()


@celery.task
def test_task():
    return "Celery is working!"


# Run the check_credentials task at startup
check_credentials.apply_async(countdown=10)  # Run 10 seconds after worker starts

celery.conf.beat_schedule = {
    "dispatch-bulk-upload-outbox": {
        "task": "app.tasks.dispatch_uploads.dispatch_upload_outbox",
        "schedule": 5.0,
        "options": {"expires": 60},
    },
    "reconcile-bulk-upload-status": {
        "task": "app.tasks.dispatch_uploads.reconcile_upload_states",
        "schedule": 5.0,
        "options": {"expires": 60},
    },
    # New lines of accounts read through Enable Banking (#1633); does nothing while that is switched off.
    "fetch-bank-consents": {
        "task": "app.tasks.bank_consents.fetch_all_bank_consents",
        "schedule": crontab(hour=5, minute=40),
        "options": {"expires": 3600},
    },
    # Where are the printed letters? Asks the letter service only about letters on their way.
    "refresh-letters": {
        "task": "app.tasks.letters.refresh_letters",
        "schedule": crontab(minute="7,37"),
        "options": {"expires": 1500},
    },
    # Warn about unusual sign-ins and changed security settings. Without new events this is one small query.
    "send-security-alerts": {
        "task": "app.tasks.security_alerts.send_security_alerts",
        "schedule": 15.0,
        "options": {"expires": 60},
    },
    # Renew the list of networks and delete old events.
    "tend-security-events": {
        "task": "app.tasks.security_alerts.tend_security_events",
        "schedule": crontab(hour=5, minute=10),
        "options": {"expires": 3600},
    },
    # Links made at Dropbox and other storages end on their last day, also where the service cannot do that itself.
    "end-storage-links": {
        "task": "app.tasks.storage_links.end_storage_links",
        "schedule": crontab(minute="*/10"),
        "options": {"expires": 500},
    },
    # Box ends a sign-in that was not used for 60 days; idle ones are renewed long before.
    "renew-box-sign-ins": {
        "task": "app.tasks.box_sign_in.renew_box_sign_ins",
        "schedule": crontab(hour=4, minute=20),
        "options": {"expires": 3600},
    },
    # IMAP polling — always enabled because per-user IMAP integrations may
    # exist in the database even when no system-level IMAP hosts are configured.
    "poll-inboxes-every-minute": {
        "task": "app.tasks.imap_tasks.pull_all_inboxes",
        "schedule": crontab(minute="*/1"),  # every 1 minute
        "options": {"expires": 55},  # Ensure tasks don't pile up
    },
    # Add Uptime Kuma ping task if configured
    "ping-uptime-kuma": (
        {
            "task": "app.tasks.uptime_kuma_tasks.ping_uptime_kuma",
            "schedule": crontab(minute=f"*/{settings.uptime_kuma_ping_interval}"),
            "options": {"expires": 55},  # Ensure tasks don't pile up
        }
        if settings.uptime_kuma_url
        else None
    ),
    # Splits (#1355): resume scans stuck in the split check or in a split a person asked for, remove used part files.
    # Runs without SPLIT_ON_INGEST_ENABLED too, because people can split a scan by hand at any time.
    "resume-stalled-splits": {
        "task": "resume_stalled_splits",
        "schedule": crontab(minute="*/15"),
        "options": {"expires": 840},
    },
    # Destination health (#1346): retry one waiting delivery per paused destination
    "probe-paused-destinations": {
        "task": "app.tasks.upload_to_user_integration.probe_paused_destinations",
        "schedule": crontab(minute="*/10"),
        "options": {"expires": 540},
    },
    # Dates and payments (#1525): hourly, the task itself waits for 07:00 in the instance time zone and marks
    # what it sent, so a late worker still sends once and a second run sends nothing.
    "send-fact-reminders": {
        "task": "app.tasks.fact_reminders.send_fact_reminders",
        "schedule": crontab(minute="10"),
        "options": {"expires": 3000},
    },
    # Open questions (#1587): hourly after the dates above; each person's own hour decides, once a day.
    "send-attention-digests": {
        "task": "app.tasks.attention_digest.send_attention_digests",
        "schedule": crontab(minute="15"),
        "options": {"expires": 2400},
    },
    # Emergency folder (#1543): tell owners, remind them, open after the waiting period, close again
    "advance-emergency-folders": {
        "task": "app.tasks.emergency_folder.advance_emergency_folders",
        "schedule": crontab(minute="*/10"),
        "options": {"expires": 540},
    },
    "send-receipt-reminders": {
        "task": "app.tasks.receipt_reminders.send_receipt_reminders",
        "schedule": crontab(minute="20"),
        "options": {"expires": 3000},
    },
    # Tax folder ZIP files live for 24 hours (#1530)
    "delete-expired-tax-exports": {
        "task": "app.tasks.tax_export.delete_expired_tax_exports",
        "schedule": crontab(minute="25"),
        "options": {"expires": 3000},
    },
    # Companion files of level E documents that could not be emptied at once (#1577)
    "withdraw-agent-sidecars": {
        "task": "app.tasks.agent_sidecar.withdraw_agent_sidecars",
        "schedule": crontab(minute="45"),
        "options": {"expires": 3000},
    },
    # Year binder PDFs live for 24 hours (#1619)
    "delete-expired-binders": {
        "task": "app.tasks.binder_export.delete_expired_binders",
        "schedule": crontab(minute="35"),
        "options": {"expires": 3000},
    },
    # New projects from addresses in the archive (#1564): one task per person with new documents
    "suggest-projects": {
        "task": "app.tasks.projects.suggest_projects_for_all",
        "schedule": crontab(minute="15", hour="3", day_of_week="sun"),
        "options": {"expires": 3600},
    },
    # Matters (#1936): ask what had to wait for a free place, close what has been quiet for 90 days
    "tend-matters": {
        "task": "app.tasks.matters.tend_matters",
        "schedule": crontab(minute="5", hour="4"),
        "options": {"expires": 3600},
    },
    # Ends contracts whose last day has passed; asks the AI only with CONTRACT_REVIEW_AI_ENABLED
    "check-contracts": {
        "task": "app.tasks.contract_reviews.check_contracts",
        "schedule": crontab(minute="40", hour="4"),
        "options": {"expires": 7200},
    },
    # Questions about duplicates whose other document is gone; reads the archive only with DUPLICATE_CHECK_ENABLED
    "tend-duplicates": {
        "task": "app.tasks.duplicate_check.tend_duplicates",
        "schedule": crontab(minute="*/15"),
        "options": {"expires": 800},
    },
    # Regular mail that did not arrive (#1947): before the daily mail, which names each new hint once
    "find-missing-mail": {
        "task": "app.tasks.regular_mail.find_missing_mail",
        "schedule": crontab(minute="25", hour="3"),
        "options": {"expires": 7200},
    },
    # When time stamps run out; renews them only with ARRIVAL_STAMP_RENEWAL_ENABLED (#2108)
    "renew-stamps": {
        "task": "app.tasks.stamp_renewal.renew_stamps",
        "schedule": crontab(minute="40", hour="5"),
        "options": {"expires": 7200},
    },
    # Does nothing unless MATTERS_AI_ENABLED is on
    "judge-matter-questions": {
        "task": "app.tasks.matters.judge_matter_questions",
        "schedule": crontab(minute="*/10"),
        "options": {"expires": 540},
    },
    # Notes for a second brain (#1775): only destinations with notes on, only what changed
    "write-agent-notes": {
        "task": "app.tasks.agent_notes.write_all_notes",
        "schedule": crontab(minute="50"),
        "options": {"expires": 3000},
    },
    # Public demo (#1534): the tasks do nothing unless DEMO_MODE is on
    "expire-demo-accounts": {
        "task": "app.tasks.demo_cleanup.expire_demo_accounts",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    # Trash (#1706): remove documents whose TRASH_RETENTION_DAYS are over
    # SFTP intake (#1707): take finished scanner uploads in; does nothing while SFTP_INTAKE_ENABLED is off
    "ingest-sftp-uploads": {
        "task": "app.tasks.sftp_intake.ingest_sftp_uploads",
        "schedule": 30.0,
        "options": {"expires": 25},
    },
    # Own mail addresses (#1557): restart stuck mails, remove old originals that never became a document
    "sweep-inbound-mails": {
        "task": "app.tasks.inbound_mail.sweep_inbound_mails",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    # Copies of mail to users' own mailboxes (#1634); does nothing while the Cloudflare settings are empty
    "sync-mail-copies": {
        "task": "app.tasks.inbound_mail.sync_mail_copies",
        "schedule": crontab(minute="*/5"),
        "options": {"expires": 240},
    },
    # App codes for invited members (#1595); does nothing while MOBILE_APP_URL is empty
    "send-due-app-codes": {
        "task": "app.tasks.app_welcome.send_due_app_codes",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    # Webhook destinations (#1558) that wait until a document reached all its other destinations
    "send-waiting-webhooks": {
        "task": "app.tasks.outgoing_webhook.send_waiting_webhooks",
        "schedule": crontab(minute="*/1"),
        "options": {"expires": 50},
    },
    "purge-webhook-calls-daily": {
        "task": "app.tasks.outgoing_webhook.purge_webhook_calls",
        "schedule": crontab(hour="3", minute="40"),
        "options": {"expires": 3600},
    },
    "purge-trash-daily": {
        "task": "app.tasks.trash_purge.purge_trash",
        "schedule": crontab(hour="2", minute="50"),
        "options": {"expires": 3000},
    },
    "wipe-demo-nightly": {
        "task": "app.tasks.demo_cleanup.wipe_demo",
        "schedule": crontab(hour="3", minute="30"),
        "options": {"expires": 3000},
    },
    # Check credentials every 5 minutes
    "check-credentials-regularly": {
        "task": "app.tasks.check_credentials.check_credentials",
        "schedule": crontab(minute="*/5"),  # Every 5 minutes
        "options": {"expires": 240},  # 4 minutes expiry
    },
    # Also keep daily check for logs and statistics purposes
    "check-credentials-daily": {
        "task": "app.tasks.check_credentials.check_credentials",
        "schedule": crontab(hour="0", minute="0"),  # Midnight
        "options": {"expires": 3600},  # 1 hour expiry
    },
    # Monitor for stalled processing steps every minute
    "monitor-stalled-steps": {
        "task": "app.tasks.monitor_stalled_steps.monitor_stalled_steps",
        "schedule": crontab(minute="*/1"),  # Every minute
        "options": {"expires": 55},  # Must complete within 55 seconds
    },
    # Watch folder scanning — always enabled because per-user WATCH_FOLDER
    # integrations may exist in the database even when no system-level watch
    # folder settings are configured.
    # Schedule is controlled by WATCH_FOLDER_POLL_INTERVAL (default: 1 minute).
    "scan-watch-folders": {
        "task": "app.tasks.watch_folder_tasks.scan_all_watch_folders",
        "schedule": crontab(minute=f"*/{max(1, settings.watch_folder_poll_interval)}"),
        "options": {"expires": 55},
    },
    # Backfill embeddings for files that were processed before the
    # embedding pipeline was enabled, or where the embedding task failed.
    "backfill-missing-embeddings": {
        "task": "backfill_missing_embeddings",
        "schedule": crontab(minute="*/5"),  # Every 5 minutes
        "options": {"expires": 240},  # 4 minutes expiry
    },
    # Apply scheduled subscription downgrades daily at 00:05 UTC
    "apply-pending-subscription-changes": {
        "task": "app.tasks.subscription_tasks.apply_pending_subscription_changes_all",
        "schedule": crontab(hour="0", minute="5"),  # 00:05 UTC daily
        "options": {"expires": 3600},
    },
    # Fair use per Tribe (#1503): one note to the admins; does nothing while TRIBE_BILLING_ENABLED is off
    "send-fair-use-notes": {
        "task": "app.tasks.subscription_tasks.send_tribe_fair_use_notes",
        "schedule": crontab(hour="7", minute="5"),
        "options": {"expires": 3600},
    },
    # Free months for recommendations, before trials end; does nothing while TRIBE_BILLING_ENABLED is off
    "give-referral-months": {
        "task": "app.tasks.subscription_tasks.give_referral_months",
        "schedule": crontab(hour="7", minute="10"),
        "options": {"expires": 3600},
    },
    # Trials per Tribe (#1504): reminders and the end; does nothing while TRIBE_BILLING_ENABLED is off
    "advance-tribe-trials": {
        "task": "app.tasks.subscription_tasks.advance_tribe_trials",
        "schedule": crontab(hour="7", minute="20"),
        "options": {"expires": 3600},
    },
    "cleanup-knowledge-research-jobs": {
        "task": "app.tasks.knowledge_research.cleanup_knowledge_research_jobs",
        "schedule": crontab(hour="3", minute="30"),
        "options": {"expires": 3600},
    },
    # External copy of new originals (#1829). Runs while the switch is off, too, because copies of documents that
    # are deleted later still have to go; without any copies that is one small query.
    "copy-new-originals": {
        "task": "app.tasks.original_copy.copy_new_originals",
        "schedule": 60.0,
        "options": {"expires": 55},
    },
    # Existing documents for a newly connected storage. Without a started run that is one small query.
    "queue-storage-copies": {
        "task": "app.tasks.storage_copies.queue_storage_copies",
        "schedule": 60.0,
        "options": {"expires": 55},
    },
    # Time stamps for originals. Runs often, so that a new file gets the next free turn at the service.
    "stamp-new-originals": {
        "task": "app.tasks.arrival_stamp.stamp_new_originals",
        "schedule": 5.0,
        "options": {"expires": 4},
    },
    # ── Database backup tasks ──────────────────────────────────────────────
    # Hourly backup (kept for 4 days). It makes a daily or weekly backup up that was cut off.
    "backup-hourly": (
        {
            "task": "app.tasks.backup_tasks.create_backup",
            "schedule": crontab(minute="0"),  # top of every hour
            "kwargs": {"backup_type": "hourly", "catch_up": True},
            "options": {"expires": 3300},
        }
        if settings.backup_enabled
        else None
    ),
    # Daily backup (kept for 3 weeks) – runs at 02:30 UTC
    "backup-daily": (
        {
            "task": "app.tasks.backup_tasks.create_backup",
            "schedule": crontab(hour=DAILY_BACKUP_AT[0], minute=DAILY_BACKUP_AT[1]),
            "kwargs": {"backup_type": "daily", "scheduled": True},
            # An hourly dump of a large database can block the worker for over an hour.
            "options": {"expires": 6 * 3600},
        }
        if settings.backup_enabled
        else None
    ),
    # Weekly backup (kept for 13 weeks) – runs every Sunday at 03:10 UTC.
    # The offset avoids competing with the hourly snapshot at 03:00.
    "backup-weekly": (
        {
            "task": "app.tasks.backup_tasks.create_backup",
            "schedule": crontab(hour=WEEKLY_BACKUP_AT[0], minute=WEEKLY_BACKUP_AT[1], day_of_week="0"),
            "kwargs": {"backup_type": "weekly", "scheduled": True},
            # An hourly dump of a large database can block the worker for over an hour.
            "options": {"expires": 6 * 3600},
        }
        if settings.backup_enabled
        else None
    ),
    # Weekly isolated PostgreSQL restore verification – Sunday 05:15 UTC, after
    # the weekly backup.  Restores the newest archive into a throw-away
    # database on BACKUP_RESTORE_VERIFICATION_POSTGRES_URL and drops it again.
    "backup-restore-verify": (
        {
            "task": "app.tasks.backup_tasks.verify_backup_restore",
            "schedule": crontab(hour="5", minute="15", day_of_week="0"),
            "options": {"expires": 6 * 3600},
        }
        if settings.backup_enabled
        and settings.backup_restore_verification_enabled
        and settings.backup_restore_verification_postgres_url
        else None
    ),
}

# Remove None entries from beat_schedule
celery.conf.beat_schedule = {k: v for k, v in celery.conf.beat_schedule.items() if v is not None}

# ---------------------------------------------------------------------------
# Load admin-managed scheduled jobs from the database
# ---------------------------------------------------------------------------
# These jobs are defined in the ``scheduled_jobs`` table (seeded by
# ``app.api.scheduled_jobs.seed_default_scheduled_jobs``) and can be
# enabled/disabled and rescheduled via the admin UI at /admin/scheduled-jobs.
# The schedule is read once at worker startup; changes take effect after
# the worker is restarted.


def _load_db_scheduled_jobs() -> None:
    """
    Extend ``celery.conf.beat_schedule`` with entries from the ``scheduled_jobs``
    database table.

    Only rows with ``enabled=True`` are added.  Rows whose ``name`` key
    already exists in the static schedule (defined above) are skipped so
    that hardcoded entries cannot be overridden accidentally.

    Failures are logged as warnings and do not prevent the worker from
    starting.
    """
    try:
        from app.database import SessionLocal
        from app.models import ScheduledJob

        with SessionLocal() as db:
            jobs = db.query(ScheduledJob).filter(ScheduledJob.enabled.is_(True)).all()

        added = 0
        for job in jobs:
            if job.name in celery.conf.beat_schedule:
                # Static entry takes precedence; skip silently.
                continue

            if job.schedule_type == "interval" and job.interval_seconds:
                from celery.schedules import schedule as interval_schedule

                sched = interval_schedule(run_every=job.interval_seconds)
            else:
                # Default to cron.
                sched = crontab(
                    minute=job.cron_minute,
                    hour=job.cron_hour,
                    day_of_week=job.cron_day_of_week,
                    day_of_month=job.cron_day_of_month,
                    month_of_year=job.cron_month_of_year,
                )

            celery.conf.beat_schedule[job.name] = {
                "task": job.task_name,
                "schedule": sched,
                "options": {"expires": 3600},
            }
            added += 1

        logger.info("Loaded %d scheduled job(s) from database into Celery Beat.", added)
    except Exception as exc:
        logger.warning("Could not load scheduled jobs from database: %s", exc)


_load_db_scheduled_jobs()
