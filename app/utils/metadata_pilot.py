"""Paid pilot for documents without metadata (#1604): an isolated, capped metadata run.

The ordinary metadata task stores its result and continues into embedding and delivery. The pilot does neither:
it asks the AI for metadata of a slice of documents, keeps the answers in a JSON Lines file in the work directory,
and checks a sample against a stronger model. Nothing in the database changes, nothing is delivered, and no quality
level is raised for a document.

Spending is capped before each call: the pilot reserves the most a call can cost (input tokens counted with the
model's tokenizer, a fixed output allowance, every JSON retry) at the prices given by the operator, and stops when
the next reservation would pass the ceiling. Reservations are never given back, so the ceiling holds even if the
provider bills a failed or retried call.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from itertools import islice
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord

logger = logging.getLogger(__name__)

#: Output tokens reserved per call (a metadata answer is usually 300-800 tokens).
OUTPUT_ALLOWANCE = 2000
#: Safety margin on counted input tokens (another tokenizer, message framing).
INPUT_MARGIN = 1.15
#: Fields compared between the pilot model and the stronger model.
COMPARED_FIELDS = ("title", "document_type", "correspondent", "date", "language")


class BudgetExceeded(RuntimeError):
    """The next call would pass the spending ceiling."""


@dataclass
class Budget:
    """A spending ceiling in USD with prices per million tokens; reservations are final."""

    max_usd: float
    usd_per_mtok_in: float
    usd_per_mtok_out: float
    reserved_usd: float = 0.0
    calls: int = 0

    def cost(self, tokens_in: int, tokens_out: int = OUTPUT_ALLOWANCE) -> float:
        """The most one call with *tokens_in* input tokens can cost."""
        return (tokens_in * self.usd_per_mtok_in + tokens_out * self.usd_per_mtok_out) / 1_000_000

    def reserve(self, tokens_in: int) -> None:
        """Reserve one call or raise ``BudgetExceeded`` without reserving anything."""
        price = self.cost(math.ceil(tokens_in * INPUT_MARGIN))
        if self.reserved_usd + price > self.max_usd + 1e-9:
            raise BudgetExceeded(f"next call needs {price:.4f} USD, {self.max_usd - self.reserved_usd:.4f} USD left")
        self.reserved_usd += price
        self.calls += 1

    def reserve_usd(self, price: float) -> None:
        """Reserve a fixed amount (an OCR call priced per page) or raise ``BudgetExceeded``."""
        if self.reserved_usd + price > self.max_usd + 1e-9:
            raise BudgetExceeded(f"next call needs {price:.4f} USD, {self.max_usd - self.reserved_usd:.4f} USD left")
        self.reserved_usd += price
        self.calls += 1


@dataclass(frozen=True, slots=True)
class PilotCandidate:
    """Only the values needed after the selection session closes."""

    id: int
    owner_id: str | None
    ocr_text: str | None = field(repr=False)
    original_file_path: str | None
    local_filename: str


@dataclass
class PilotResult:
    """One document of the pilot."""

    file_id: int
    owner_id: str | None
    model: str
    metadata: dict[str, Any] | None
    error: str | None = None
    check_model: str | None = None
    check_metadata: dict[str, Any] | None = None
    agreement: dict[str, bool] = field(default_factory=dict)
    ocr_pages: int | None = None
    ocr_chars: int | None = None


def candidates(db: Session, limit: int) -> list[PilotCandidate]:
    """Newest documents with text, without metadata, AI allowed, not a duplicate, not being processed."""
    from app.tasks.batch_tasks import _missing_metadata
    from app.utils.ai_consent import ai_enabled_file_condition

    busy = db.query(FileProcessingStep.file_id).filter(FileProcessingStep.status == "in_progress").distinct()
    rows = (
        db.query(
            FileRecord.id,
            FileRecord.owner_id,
            FileRecord.ocr_text,
            FileRecord.original_file_path,
            FileRecord.local_filename,
            FileRecord.ai_metadata,
        )
        .filter(FileRecord.is_duplicate.is_(False))
        .filter(FileRecord.ocr_text.isnot(None), FileRecord.ocr_text != "")
        .filter(ai_enabled_file_condition(db))
        .filter(~FileRecord.id.in_(busy))
        .order_by(FileRecord.id.desc())
        .yield_per(200)
    )
    eligible = (
        PilotCandidate(r.id, r.owner_id, r.ocr_text, r.original_file_path, r.local_filename)
        for r in rows
        if _missing_metadata(r.ai_metadata)
    )
    return list(islice(eligible, limit))


def ocr_candidates(db: Session, limit: int, exclude_ids: set[int] | None = None) -> list[PilotCandidate]:
    """Newest PDFs with neither text nor metadata, AI allowed, not a duplicate, not being processed.

    Check the stored header before counting a file towards the paid pilot's limit.
    """
    from sqlalchemy import or_

    from app.utils.ai_consent import ai_enabled_file_condition

    busy = db.query(FileProcessingStep.file_id).filter(FileProcessingStep.status == "in_progress").distinct()
    query = (
        db.query(FileRecord.id, FileRecord.owner_id, FileRecord.original_file_path, FileRecord.local_filename)
        .filter(FileRecord.is_duplicate.is_(False), FileRecord.mime_type == "application/pdf")
        .filter(or_(FileRecord.ocr_text.is_(None), FileRecord.ocr_text == ""))
        .filter(or_(FileRecord.ai_metadata.is_(None), FileRecord.ai_metadata == ""))
        .filter(ai_enabled_file_condition(db))
        .filter(~FileRecord.id.in_(busy))
        .order_by(FileRecord.id.desc())
        .yield_per(200)
    )
    excluded = exclude_ids or set()
    records = (
        PilotCandidate(r.id, r.owner_id, None, r.original_file_path, r.local_filename)
        for r in query
        if r.id not in excluded
    )
    return list(islice((record for record in records if _pdf_path(record)), limit))


def _pdf_path(record: PilotCandidate) -> str | None:
    """Prefer the original PDF, then try the local copy if the original is missing or mislabelled."""
    import os

    from app.utils.pdf_security import classify_pdf_input

    for path in (record.original_file_path, record.local_filename):
        if path and os.path.isfile(str(path)):
            try:
                with open(str(path), "rb") as source:
                    if classify_pdf_input(source) is None and b"%PDF-" in source.read(1024):
                        return str(path)
            except OSError:
                continue
    return None


def pdf_pages(path: str) -> int:
    """Page count of a PDF, 1 when it cannot be read."""
    try:
        from pypdf import PdfReader

        return max(1, len(PdfReader(path).pages))
    except Exception:  # noqa: BLE001 - an unreadable PDF still counts as one page for the price
        return 1


def azure_ocr(record: PilotCandidate, budget: Budget, usd_per_1k_pages: float, max_pages: int) -> tuple[str, int]:
    """Fresh text for *record* from Azure Document Intelligence, on a temporary copy; nothing is stored.

    Raises ``BudgetExceeded`` before the call when the pages would pass the ceiling, and ``ValueError``
    when the PDF has more than *max_pages* pages or is missing.
    """
    import os
    import shutil
    import tempfile

    from app.utils.ocr_provider import AzureOCRProvider

    path = _pdf_path(record)
    if not path:
        raise ValueError("file_missing")
    pages = pdf_pages(path)
    if pages > max_pages:
        raise ValueError("too_many_pages")
    budget.reserve_usd(pages * usd_per_1k_pages / 1000)
    folder = tempfile.mkdtemp(prefix="pilot-ocr-")
    try:
        copy = os.path.join(folder, "document.pdf")
        shutil.copyfile(path, copy)  # the provider writes the searchable PDF over its input
        return AzureOCRProvider().process(copy).text or "", pages
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def count_tokens(text: str, model: str) -> int:
    """Tokens of *text*; a generous character estimate when no tokenizer is available."""
    if settings.ai_provider == "ollama":
        # tiktoken knows no local model and downloads its word list from the internet.
        return math.ceil(len(text) / 2)
    try:
        import tiktoken

        try:
            encoding = tiktoken.encoding_for_model(model)
        except KeyError:
            encoding = tiktoken.get_encoding("cl100k_base")
        return len(encoding.encode(text))
    except Exception:  # noqa: BLE001 - never under-count: two characters per token
        return math.ceil(len(text) / 2)


def _messages_tokens(messages: list[dict[str, str]], model: str) -> int:
    return sum(count_tokens(m.get("content") or "", model) + 8 for m in messages)


def ask(
    provider: Any,
    model: str,
    record: PilotCandidate,
    budget: Budget,
    max_input_tokens: int,
    text: str | None = None,
) -> dict[str, Any] | None:
    """One metadata answer for *record*, exactly as the normal task builds the prompt; nothing is stored.

    *text* replaces the stored OCR text (the OCR-first pilot passes the fresh text here).
    """
    from app.tasks.extract_metadata_with_gpt import _sample_text_for_metadata
    from app.utils.default_tree import config_for_file_id
    from app.utils.metadata_prompt import (
        AI_JSON_MAX_ATTEMPTS,
        AI_JSON_REPAIR_PROMPT,
        build_metadata_messages,
        normalize_metadata,
        parse_metadata_json,
    )
    from app.utils.topic_folders import topics_for_file_id

    source = text if text is not None else (record.ocr_text or "")
    text, _, _ = _sample_text_for_metadata(source, model, max_input_tokens)
    messages = build_metadata_messages(text, topics_for_file_id(record.id), config_for_file_id(record.id))
    for _attempt in range(AI_JSON_MAX_ATTEMPTS):
        budget.reserve(_messages_tokens(messages, model))
        content = provider.chat_completion(messages=messages, model=model, temperature=0)
        metadata = parse_metadata_json(content)
        if metadata is not None:
            metadata.pop("facts", None)
            metadata.pop("tax", None)
            return normalize_metadata(metadata, text)
        messages = messages + [
            {"role": "assistant", "content": content or ""},
            {"role": "user", "content": AI_JSON_REPAIR_PROMPT},
        ]
    return None


def _date(metadata: dict[str, Any] | None) -> str:
    from app.utils.metadata_prompt import filename_date

    if not metadata:
        return ""
    return str(metadata.get("document_date") or filename_date(str(metadata.get("filename") or "")) or "")


def _value(metadata: dict[str, Any] | None, key: str) -> str:
    if key == "date":
        return _date(metadata)
    return str((metadata or {}).get(key) or "").strip().casefold()


def agreement(first: dict[str, Any] | None, second: dict[str, Any] | None) -> dict[str, bool]:
    """Per compared field: do both models give the same value (case and blanks ignored)?"""
    return {key: _value(first, key) == _value(second, key) for key in COMPARED_FIELDS}


def run(
    records: Iterable[PilotCandidate],
    provider: Any,
    model: str,
    budget: Budget,
    *,
    check_model: str | None,
    check_budget: Budget | None,
    samples: int,
    max_input_tokens: int,
    write: Callable[[PilotResult], None],
    ocr: Callable[[PilotCandidate], tuple[str, int]] | None = None,
) -> dict[str, Any]:
    """Run the pilot over *records*, check every n-th of them with *check_model*, and return the summary.

    With *ocr*, each document first gets fresh text from it (and is skipped when that text is empty).
    """
    records = list(records)
    step = max(1, len(records) // samples) if samples and check_model else 0
    done = failed = checked = 0
    stopped = None
    field_hits = {key: 0 for key in COMPARED_FIELDS}
    for index, record in enumerate(records):
        result = PilotResult(file_id=record.id, owner_id=record.owner_id, model=model, metadata=None)
        text: str | None = None
        try:
            if ocr is not None:
                text, result.ocr_pages = ocr(record)
                result.ocr_chars = len(text.strip())
                if not text.strip():
                    raise ValueError("no_text")
            result.metadata = ask(provider, model, record, budget, max_input_tokens, text)
            if result.metadata is None:
                result.error = "no_json"
        except BudgetExceeded as exc:
            stopped = str(exc)
            break
        except ValueError as exc:
            result.error = str(exc) if str(exc) in {"no_text", "too_many_pages", "file_missing"} else "ValueError"
        except Exception as exc:  # noqa: BLE001 - one document must not stop the pilot
            result.error = type(exc).__name__
            logger.warning("Metadata pilot: file %s failed (%s)", record.id, type(exc).__name__)
        if result.metadata is not None:
            done += 1
        else:
            failed += 1
        if step and check_model and check_budget and result.metadata and index % step == 0 and checked < samples:
            try:
                result.check_model = check_model
                result.check_metadata = ask(provider, check_model, record, check_budget, max_input_tokens, text)
                result.agreement = agreement(result.metadata, result.check_metadata)
                checked += 1
                for key, same in result.agreement.items():
                    field_hits[key] += int(same)
            except BudgetExceeded:
                result.check_model = None
            except Exception as exc:  # noqa: BLE001
                result.error = f"check:{type(exc).__name__}"
        write(result)
    return {
        "model": model,
        "documents": done,
        "failed": failed,
        "stopped": stopped,
        "reserved_usd": round(budget.reserved_usd + (check_budget.reserved_usd if check_budget else 0.0), 4),
        "calls": budget.calls + (check_budget.calls if check_budget else 0),
        "check_model": check_model,
        "checked": checked,
        "agreement": {key: (field_hits[key] / checked if checked else None) for key in COMPARED_FIELDS},
    }


def to_json(result: PilotResult) -> str:
    """One JSON line; only metadata fields, never the document text."""
    return json.dumps(asdict(result), ensure_ascii=False, sort_keys=True)
