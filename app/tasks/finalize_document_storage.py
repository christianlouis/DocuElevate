#!/usr/bin/env python3

import logging
import os
from typing import cast

# Import the shared Celery instance
from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord
from app.tasks.retry_config import BaseTaskWithRetry

# Import the aggregator tasks and validator
from app.tasks.send_to_all import (
    dispatch_document_destinations,
    get_configured_services_from_validator,
    get_user_destination_count,
    send_to_all_destinations,
    send_to_user_destinations,
)

# Import database and logging utils from main
from app.utils import log_task_progress
from app.utils.active_tribe import file_into_tribe
from app.utils.assignment_rules import address_by_rules
from app.utils.file_privacy import apply_first_matching_privacy_rule, queue_privacy_reconciliation
from app.utils.learned_identifiers import route_or_learn

# Import notification utilities
from app.utils.notification import notify_file_processed
from app.utils.pdf_unlock import UNLOCKED_SUFFIX, retire_encrypted_original
from app.utils.signed_pdf import signed_file
from app.utils.stack_people import address_by_source
from app.utils.user_notification import notify_user_document_processed

logger = logging.getLogger(__name__)


def _waits_for(file_id: int, original_file: str, processed_file: str, metadata: dict) -> bool:
    """Whether the archive of the person this Tribe post was just given to holds it already, so that they are asked."""
    from app.services.duplicate_check import hold_tribe_post

    step = {"original_file": original_file, "processed_file": processed_file, "metadata": metadata}
    return hold_tribe_post(file_id, {"finalize": step})


@celery.task(base=BaseTaskWithRetry, bind=True)
def finalize_document_storage(
    self, original_file: str, processed_file: str, metadata: dict, file_id: int = None, checked: bool = False
):
    """
    Final storage step after embedding metadata.
    Routes the processed document to the appropriate destination(s):

    1. If the document has an identified owner and that owner has active
       DESTINATION UserIntegrations, the file is uploaded to each of those
       integrations (user-specific routing).
    2. Otherwise the file is forwarded to the globally-configured destinations
       via :func:`send_to_all_destinations` (system-wide fallback).

    After queuing uploads, optional PDF/A archival conversion and embedding
    computation are triggered, and a completion notification is sent.

    *checked* says that the document waited here for an answer about a duplicate and now goes on.
    """
    task_id = self.request.id
    logger.info(f"[{task_id}] Finalizing document storage for {processed_file}")

    # 1. Update Database Status
    log_task_progress(
        task_id,
        "finalize_document_storage",
        "in_progress",
        f"Finalizing: {os.path.basename(processed_file)}",
        file_id=file_id,
    )

    # 2. Resolve file_id and owner_id from the database
    owner_id = None
    privacy_changed_file_id = None
    unlocked = False
    superseded = False
    relinked = False
    signed = False
    if file_id is None:
        with SessionLocal() as db:
            # Only as a last resort, try to find by exact match on local_filename
            tmp_path = os.path.join(settings.workdir, "tmp", os.path.basename(original_file))
            file_record = db.query(FileRecord).filter(FileRecord.local_filename == tmp_path).first()
            if file_record:
                file_id = file_record.id
                owner_id = file_record.owner_id
                signed = signed_file(file_record) is not None
                if apply_first_matching_privacy_rule(db, file_record):
                    db.commit()
                    privacy_changed_file_id = cast(int, file_record.id)
                # Only now may the members of the chosen Tribe see it (#1844).
                file_into_tribe(db, file_record)
    else:
        with SessionLocal() as db:
            # Tribe inbox (#1487): route a waiting document by learned numbers, or learn from an assigned one,
            # before the owner and recipients below decide the delivery.
            person = None if checked else route_or_learn(db, file_id)
            if person and _waits_for(file_id, original_file, processed_file, metadata):
                log_task_progress(
                    task_id,
                    "finalize_document_storage",
                    "success",
                    "This document seems to be in the archive already; waiting for an answer before it is delivered",
                    file_id=file_id,
                )
                return
            file_record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
            if file_record:
                owner_id = file_record.owner_id
                signed = signed_file(file_record) is not None
                superseded = isinstance(file_record.superseded_by_id, int)
                relinked = getattr(file_record, "delivery_suppressed", False) is True
                unlocked = str(file_record.original_file_path or "").endswith(UNLOCKED_SUFFIX)
                if apply_first_matching_privacy_rule(db, file_record):
                    db.commit()
                    privacy_changed_file_id = cast(int, file_record.id)
                # Only now may the members of the chosen Tribe see it (#1844).
                file_into_tribe(db, file_record)
                if not relinked:
                    address_by_rules(db, file_id)  # what the owner said counts first
                    address_by_source(db, file_id)  # before the recipients of the delivery are read

    # Apply the owner's automatic privacy rules before the document becomes
    # searchable or notifications announce completion.  This changes only the
    # canonical privacy flag and never affects destination routing below.
    if privacy_changed_file_id is not None:
        queue_privacy_reconciliation([privacy_changed_file_id])

    # 3. Determine configured destinations for notification
    configured_destinations = []
    try:
        configured_services = get_configured_services_from_validator()
        for service_name, is_configured in configured_services.items():
            if is_configured:
                display_name = service_name.replace("_", " ").title()
                configured_destinations.append(display_name)
    except Exception as e:
        logger.warning(f"[WARNING] Could not determine configured destinations: {e}")
        configured_destinations = ["configured destinations"]

    # 4. Queue Uploads — prefer user-specific destinations when available
    log_task_progress(
        task_id,
        "finalize_document_storage",
        "success",
        "Stored without delivery" if relinked else "Queuing uploads to destinations",
        file_id=file_id,
    )

    user_dest_count = 0
    if owner_id and not relinked:
        try:
            user_dest_count = get_user_destination_count(owner_id)
        except Exception as e:
            logger.error("[%s] Could not query user destination count for owner=%s; retrying: %s", task_id, owner_id, e)
            raise

    if superseded:
        # A file replaced by a complete rescan (#1399) is kept but not delivered again.
        logger.info("[%s] File %s is superseded by a rescan; skipping delivery", task_id, file_id)
    elif relinked:
        # An old record that got its file back (#1780): it was delivered long ago.
        log_task_progress(
            task_id, "send_to_all_destinations", "skipped", "Relinked document: not delivered again", file_id=file_id
        )
    else:
        if owner_id and user_dest_count > 0:
            logger.info(
                "[%s] Routing to %d user-specific destination(s) for owner=%s", task_id, user_dest_count, owner_id
            )
        elif not owner_id or not settings.strict_user_destination_routing:
            logger.info("[%s] No user-specific destinations found; using global destinations", task_id)
        dispatch_document_destinations(
            processed_file,
            owner_id=owner_id,
            file_id=file_id,
            destination_count=user_dest_count,
            user_task=send_to_user_destinations,
            global_task=send_to_all_destinations,
        )

    # 4d. Check the page numbering and look for the incomplete scan this one replaces (#1399)
    if file_id is not None and settings.page_completeness_check_enabled:
        try:
            from app.tasks.page_completeness import check_page_completeness

            check_page_completeness.delay(file_id)
        except Exception as e:
            logger.warning("[%s] Could not queue page completeness check: %s", task_id, e)

    # 4e. Read who signed an electronically signed PDF
    if signed:
        try:
            from app.tasks.signed_letters import read_signatures

            read_signatures.delay(file_id)
        except Exception as e:
            logger.warning("[%s] Could not queue reading the signatures: %s", task_id, e)

    # 4a. Trigger PDF/A archival conversion if enabled
    if settings.enable_pdfa_conversion:
        try:
            from app.tasks.convert_to_pdfa import convert_to_pdfa

            logger.info(f"[{task_id}] PDF/A conversion enabled, queueing archival conversion")
            convert_to_pdfa.delay(file_id)
        except Exception as e:
            logger.warning(f"[{task_id}] Could not queue PDF/A conversion: {e}")

    # 4b. Queue embedding computation
    if file_id is not None:
        try:
            from app.tasks.compute_embedding import compute_document_embedding

            compute_document_embedding.delay(file_id)
            logger.info(f"[{task_id}] Queued embedding computation for file {file_id}")
        except Exception as e:
            logger.warning(f"[{task_id}] Could not queue embedding task: {e}")

    # 4c. Optionally mirror the completed document to a newer DocuElevate
    # intake. Queueing is deliberately non-blocking: the legacy document stays
    # complete even when bridge delivery later needs retries.
    if file_id is not None and not relinked and settings.document_bridge_enabled:
        try:
            from app.tasks.document_bridge import deliver_document_bridge

            deliver_document_bridge.delay(file_id)
            logger.info("[%s] Queued document bridge delivery for file %s", task_id, file_id)
        except Exception as e:
            logger.warning("[%s] Could not queue document bridge delivery: %s", task_id, e)

    # 5. Send Notification
    if not relinked:
        try:
            file_size = os.path.getsize(processed_file) if os.path.exists(processed_file) else 0
            filename = os.path.basename(processed_file)

            notify_file_processed(
                filename=filename, file_size=file_size, metadata=metadata, destinations=configured_destinations
            )
        except Exception as e:
            logger.warning(f"[WARNING] Failed to send file processed notification: {e}")

    # 6. Send per-user notification
    if owner_id and not relinked:
        try:
            notify_user_document_processed(
                owner_id=owner_id,
                filename=os.path.basename(processed_file),
                file_id=file_id,
            )
        except Exception as e:
            logger.warning(f"[WARNING] Failed to send per-user processed notification: {e}")

    # Dispatch may have raised above. Only a completed run can retire the
    # protected source, and cleanup errors must never re-send a document.
    if unlocked and file_id is not None:
        try:
            with SessionLocal() as db:
                retire_encrypted_original(db, file_id, owner_id, processed_file)
        except Exception:
            logger.warning("[%s] Retained the protected original for file %s", task_id, file_id)

    return {"status": "Completed", "file": processed_file}
