"""Split a file's step records into a processing status and a delivery status.

Processing covers everything up to and including dispatching the document to its
destinations (ingest, OCR, metadata, embed, finalize, dispatch). Delivery covers
the per-destination ``queue_*`` and ``upload_to_*`` steps.

A failed destination must not mark a correctly processed document as ``failed``.
Such a document gets the overall status ``delivery_incomplete`` instead, so users
can tell "needs a person" apart from "waiting for destination X".
"""

from collections.abc import Iterable
from typing import Any

from app.utils.pipeline_stages import normalize_stage_name

TERMINAL_STEP = "send_to_all_destinations"

# Processing steps that count for the list/filter status. ``check_for_duplicates``
# is added by callers when deduplication is enabled.
PROCESSING_STATUS_STEPS: frozenset[str] = frozenset(
    {
        "create_file_record",
        "check_text",
        "extract_text",
        "process_with_ocr",
        "process_with_azure_document_intelligence",
        "extract_metadata_with_gpt",
        "embed_metadata_into_pdf",
        "finalize_document_storage",
        "send_to_all_destinations",
        "send_to_user_destinations",
    }
)

DELIVERY_STEP_PREFIXES: tuple[str, ...] = ("upload_to_", "queue_")

# Overall status values. ``status`` stays the field current clients read.
STATUS_DELIVERY_INCOMPLETE = "delivery_incomplete"
# Page numbering shows missing pages, and files replaced by a complete rescan (#1399).
STATUS_INCOMPLETE = "incomplete"
STATUS_SUPERSEDED = "superseded"

_RESOLVED = {"success", "skipped"}


def is_delivery_step(step_name: str) -> bool:
    """Return True for per-destination queue/upload steps."""
    return step_name.startswith(DELIVERY_STEP_PREFIXES)


def destination_key(step_name: str) -> str | None:
    """Return the destination key of a delivery step (``upload_to_dropbox`` -> ``dropbox``)."""
    for prefix in DELIVERY_STEP_PREFIXES:
        if step_name.startswith(prefix):
            return step_name[len(prefix) :]
    return None


def _timestamp(step: Any) -> Any:
    return getattr(step, "updated_at", None) or getattr(step, "created_at", None)


def summarize_destinations(steps: Iterable[Any]) -> list[dict[str, Any]]:
    """Return one entry per destination with its state and last error.

    The ``upload_to_*`` step is authoritative when it exists, because a queued
    hand-off only means the upload task was started. A failure on either step
    is reported unless the upload itself later succeeded.
    """
    by_destination: dict[str, dict[str, Any]] = {}
    for step in steps:
        key = destination_key(step.step_name)
        if key is None:
            continue
        slot = by_destination.setdefault(key, {})
        slot["upload" if step.step_name.startswith("upload_to_") else "queue"] = step

    result = []
    for key in sorted(by_destination):
        slot = by_destination[key]
        primary = slot.get("upload") or slot["queue"]
        failed = next((s for s in (slot.get("upload"), slot.get("queue")) if s and s.status == "failure"), None)
        if primary.status in _RESOLVED or failed is None:
            state, source = primary.status, primary
        else:
            state, source = "failure", failed
        updated = _timestamp(source)
        result.append(
            {
                "destination": key,
                "step_name": f"upload_to_{key}",
                "status": state,
                "error": getattr(source, "error_message", None) if state == "failure" else None,
                "updated_at": updated.isoformat() if hasattr(updated, "isoformat") else None,
            }
        )
    return result


def summarize_steps(steps: Iterable[Any]) -> dict[str, Any]:
    """Compute overall, processing and delivery status from status-relevant steps.

    ``steps`` must already be filtered to the steps that count for user-facing
    status. Each item needs ``step_name`` and ``status``; ``error_message``,
    ``updated_at`` and ``created_at`` are used when present.

    Returns a dict with ``status`` (overall, backwards compatible apart from the
    new ``delivery_incomplete`` value), ``processing_status`` (pending,
    processing, completed, failed), ``delivery_status`` (none, pending,
    in_progress, delivered, incomplete), ``destinations`` and ``has_errors``.
    """
    steps = list(steps)
    processing = [s for s in steps if not is_delivery_step(s.step_name)]
    destinations = summarize_destinations(steps)

    terminal_steps = [s for s in processing if normalize_stage_name(s.step_name) == TERMINAL_STEP]
    terminal = next((s for s in terminal_steps if s.status == "success"), terminal_steps[0] if terminal_steps else None)
    terminal_done = terminal is not None and terminal.status == "success"

    # Processing status
    if any(s.status == "failure" for s in processing):
        processing_status = "failed"
    elif any(s.status == "in_progress" for s in processing):
        processing_status = "processing"
    elif terminal_done or (terminal is not None and all(s.status in _RESOLVED for s in processing)):
        processing_status = "completed"
    else:
        processing_status = "pending"

    # Delivery status
    dest_states = [d["status"] for d in destinations]
    if not dest_states:
        delivery_status = "none"
    elif "in_progress" in dest_states:
        delivery_status = "in_progress"
    elif "failure" in dest_states:
        delivery_status = "incomplete"
    elif all(state in _RESOLVED for state in dest_states):
        delivery_status = "delivered"
    else:
        delivery_status = "pending"

    # Overall status (the field existing clients read)
    any_in_progress = processing_status == "processing" or delivery_status == "in_progress"
    if processing_status == "failed":
        status = "failed"
    elif any_in_progress:
        status = "processing"
    elif delivery_status == "incomplete":
        status = STATUS_DELIVERY_INCOMPLETE
    elif not steps:
        status = "pending"
    elif all(s.status in _RESOLVED for s in steps) or terminal_done:
        # Steps can stay "pending" in a dynamic pipeline; the terminal step is
        # the authoritative completion signal.
        status = "completed" if terminal is not None else "pending"
    else:
        status = "pending"

    return {
        "status": status,
        "processing_status": processing_status,
        "delivery_status": delivery_status,
        "destinations": destinations,
        "has_errors": any(s.status == "failure" for s in steps),
    }
