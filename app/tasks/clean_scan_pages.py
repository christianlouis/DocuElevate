"""Optional scan clean-up before the normal OCR task."""

import json
import logging
import time
from pathlib import Path
from typing import Any

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FILE_SHARE_ROLE_EDITOR, FileRecord
from app.tasks.process_with_ocr import process_with_ocr
from app.tasks.retry_config import BaseTaskWithRetry
from app.utils import log_task_progress
from app.utils.ai_quality import quality_kwargs
from app.utils.file_metadata import stored_metadata
from app.utils.filename_utils import sanitize_filename
from app.utils.i18n import translate
from app.utils.ocr_provider import get_ocr_providers
from app.utils.page_turns import stored_edits
from app.utils.processing_budget import ProcessingBudget
from app.utils.scan_cleanup import ScanCleanupSkipped, clean_scan
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)


def _update_copy(
    file_id: int,
    owner_id: str | None,
    path: Path,
    budget: ProcessingBudget | None = None,
) -> bool:
    """Claim a fresh working copy once, then save its budget without holding a lock during OCR."""
    with SessionLocal() as db:
        record = (
            db.query(FileRecord)
            .filter_by(id=file_id, owner_id=owner_id, local_filename=str(path))
            .with_for_update()
            .first()
        )
        if not record or not has_file_role(record, owner_id, db, minimum_role=FILE_SHARE_ROLE_EDITOR):
            return False
        metadata = stored_metadata(record)
        if budget is None:
            if metadata.get("scan_cleanup_copy") == path.name:
                return False
            # process_document gives each explicit reprocessing run a fresh UUID.
            metadata["scan_cleanup_copy"] = path.name
            metadata.pop("processing_budget", None)
        else:
            budget.save(metadata)
        record.ai_metadata = json.dumps(metadata, ensure_ascii=False)
        db.commit()
        return True


@celery.task(base=BaseTaskWithRetry, bind=True, soft_time_limit=330, time_limit=360, max_retries=0, autoretry_for=())
def clean_scan_pages(
    self: Any,
    filename: str,
    file_id: int,
    original_text: str | None = None,
    *,
    language: str | None = None,
    owner_id: str | None = None,
    quality_level: str | None = None,
) -> dict[str, Any]:
    """Clean an intake working copy once and continue OCR even when clean-up fails."""
    task_id = self.request.id
    directory = Path(settings.workdir) / "tmp"
    path = directory / filename
    if (
        sanitize_filename(filename) != filename
        or path.is_symlink()
        or not path.is_file()
        or path.resolve().parent != directory.resolve()
    ):
        return {"status": "skipped", "reason": "invalid_copy"}

    started = time.monotonic()
    result: dict[str, Any] = {}
    reason = None
    embedded_pages: list[str] | None = None
    claimed = False
    try:
        claimed = _update_copy(file_id, owner_id, path)
        if not claimed:
            return {"status": "skipped", "reason": "stale_or_duplicate"}
        log_task_progress(task_id, "clean_scan", "in_progress", translate("scan_cleanup.started"), file_id=file_id)
        if not settings.scan_cleanup_enabled:
            raise ScanCleanupSkipped("disabled")
        # Account credentials or disabled AI can override the global provider list.
        # The photo fallback needs the normal OCR step, which adds the text layer afterwards.
        if settings.ocr_embed_text_layer and not settings.ocr_photo_fallback:
            providers = get_ocr_providers(language=language)
            if [p.name for p in providers] == ["tesseract"]:
                embedded_pages = []
        lang = language if language and language != "auto" else settings.tesseract_language or "eng"
        # Pages a person changed stay the way they are.
        with SessionLocal() as db:
            by_hand = stored_edits(db.get(FileRecord, file_id))
        if by_hand is not None and by_hand.as_scanned:
            raise ScanCleanupSkipped("by_hand")
        options: dict[str, Any] = {}
        if by_hand is not None:
            options["auto_rotate"] = False
            if cropped := {index for index, page in enumerate(by_hand.pages) if page.crop}:
                options["keep_borders"] = cropped
        result = clean_scan(str(path), str(path), language=lang, embedded_pages=embedded_pages, **options)
        if not result["deskewed"]:
            reason = "text_layer"
    except ScanCleanupSkipped as exc:
        reason = exc.reason
        result["pages"] = exc.pages
    except Exception as exc:
        logger.warning("Scan clean-up skipped (%s)", type(exc).__name__)
        reason = "failed"

    elapsed = time.monotonic() - started
    if claimed and result.get("pages"):
        budget = ProcessingBudget(result["pages"])
        budget.spend(budget.remaining() if reason == "budget_exhausted" else elapsed)
        try:
            if not _update_copy(file_id, owner_id, path, budget):
                return {"status": "skipped", "reason": "stale_or_duplicate"}
        except Exception as exc:
            logger.warning("Could not save clean-up duration (%s)", type(exc).__name__)
    status = "skipped" if reason else "success"
    detail = {**result, "seconds": round(elapsed, 3), "reason": reason}
    log_task_progress(
        task_id,
        "clean_scan",
        status,
        translate(f"scan_cleanup.{reason or 'success'}"),
        file_id=file_id,
        detail=json.dumps(detail),
    )
    process_with_ocr.delay(
        filename,
        file_id,
        original_text,
        language=language,
        handled_pages=result.get("rotated"),
        scan_embedding=None if embedded_pages is None else status == "success",
        scan_text="\n".join(embedded_pages) if embedded_pages else None,
        **quality_kwargs(self, quality_level),
    )
    return {"status": status, **detail}
