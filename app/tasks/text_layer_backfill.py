"""Workers for the later text layer: one document at a time per lane, one task per delivered copy."""

from __future__ import annotations

import logging
from typing import Any

from app.celery_app import celery
from app.config import settings
from app.tasks.retry_config import UploadTaskWithRetry
from app.utils import text_layer_backfill as backfill

logger = logging.getLogger(__name__)


def start(owner_id: str, file_ids: list[int], *, lanes: int = 1, take_back: bool = False) -> int:
    """Queue *file_ids* in *lanes* chains. A chain holds one document at a time, so other work is not held up."""
    (backfill.results_root() / backfill.STOP_FILE).unlink(missing_ok=True)
    for lane in range(min(lanes, len(file_ids))):
        ids = file_ids[lane::lanes]
        add_text_layer.apply_async(args=[ids[0], owner_id, ids[1:], take_back])
    return len(file_ids)


@celery.task(bind=True, soft_time_limit=1980, time_limit=2040, max_retries=0, acks_late=True)
def add_text_layer(self: Any, file_id: int, owner_id: str, waiting: list[int], take_back: bool = False) -> str:
    """Add the layer to one document (or take it back), queue its delivered copies, then the next document."""
    if (backfill.results_root() / backfill.STOP_FILE).exists():
        logger.info("[text-layer] stopped with %d document(s) left", len(waiting) + 1)
        return "stopped"
    result = "failed"
    try:
        if not settings.text_layer_backfill_enabled:
            return "disabled"
        result = backfill.take_back_layer(file_id, owner_id) if take_back else backfill.add_layer(file_id, owner_id)
        backfill.store_outcome(file_id, result)
        for integration_id in backfill.open_destinations(file_id):
            replace_delivered_copy.apply_async(args=[file_id, integration_id])
    except Exception:
        logger.exception("[text-layer] file %s failed", file_id)
        backfill.store_outcome(file_id, "failed")
    finally:
        if waiting:
            add_text_layer.apply_async(args=[waiting[0], owner_id, waiting[1:], take_back])
    logger.info("[text-layer] file %s: %s, %d left in this lane", file_id, result, len(waiting))
    return result


@celery.task(base=UploadTaskWithRetry, bind=True, soft_time_limit=900, time_limit=960)
def replace_delivered_copy(self: Any, file_id: int, integration_id: int) -> str:
    """Replace one delivered copy where it is still the one DocuElevate delivered. Never creates a second one."""
    if not settings.text_layer_backfill_enabled:
        return "disabled"
    result = backfill.replace_at_destination(file_id, integration_id)
    logger.info("[text-layer] file %s at destination %s: %s", file_id, integration_id, result)
    return result
