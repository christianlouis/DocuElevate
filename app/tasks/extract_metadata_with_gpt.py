#!/usr/bin/env python3

import logging
import os
from typing import Any

# Import the shared Celery instance
from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FILE_SHARE_ROLE_EDITOR, FileRecord, UserProfile
from app.services.address_book import read_letter_safely
from app.services.duplicate_check import hold_if_duplicate
from app.services.matters import attach as attach_matter
from app.tasks.correct_text import apply_stored
from app.tasks.embed_metadata_into_pdf import embed_metadata_into_pdf
from app.tasks.retry_config import ProviderTaskWithRetry
from app.utils import business_receipts, known_names, log_task_progress
from app.utils.ai_consent import ai_enabled_for_file, current_ai_owner, set_task_ai
from app.utils.ai_provider import OllamaProvider, get_ai_provider, is_ai_provider_configured
from app.utils.ai_quality import (
    allow_unbound_document,
    default_level,
    model_for,
    quality_kwargs,
    resolve_level,
    superseded_level,
)
from app.utils.assignment_rules import note_letter
from app.utils.contracts import attach_document
from app.utils.deadline_rules import settle_if_enabled
from app.utils.default_tree import config_for_file_id as filing_config_for_file_id
from app.utils.default_tree import normalize as normalize_filing
from app.utils.document_facts import facts_allowed, parse_facts, replace_ai_facts
from app.utils.einvoice import apply_to_metadata, extract_embedded_xml, parse_invoice
from app.utils.failure_reasons import describe_ai_failure
from app.utils.file_metadata import preserve_edits, stored_metadata
from app.utils.filename_utils import VALID_FILENAME_RE
from app.utils.i18n import translate
from app.utils.image_description import (
    ImageDescription,
    describe_document,
    needs_image_description,
    resolve_document_path,
)
from app.utils.intake_people import people_decide_ai
from app.utils.metadata_prompt import (  # noqa: F401 - re-exported for existing callers and tests
    AI_JSON_MAX_ATTEMPTS,
    AI_JSON_REPAIR_PROMPT,
    build_metadata_messages,
    build_metadata_prompt,
    extract_json_from_text,
    normalize_metadata,
    parse_metadata_json,
)
from app.utils.own_invoices import names_of, wrote_invoice
from app.utils.postage import apply_postage
from app.utils.projects import assign_document
from app.utils.protection import METADATA_KEY as PROTECTION_KEY
from app.utils.protection import apply_automatic_level
from app.utils.provider_limits import ProviderQuotaError, ProviderQuotaExceeded
from app.utils.split_edit import is_split
from app.utils.summary_ai import LANGUAGE_NAMES
from app.utils.tax_items import parse_tax, replace_ai_items
from app.utils.text_repair import public_metadata, repair_text
from app.utils.topic_folders import normalize_topic, topics_for_file_id
from app.utils.user_ai import build_user_provider, effective_ai_config
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)


def _sample_by_characters(text: str, max_tokens: int) -> tuple[str, int, int]:
    """Keep the start and the end of a long document, cut at line ends, without a tokenizer.

    Three characters per token is a careful estimate, so the request stays bounded.
    """
    char_limit = max_tokens * 3
    if len(text) <= char_limit:
        estimated = (len(text) + 2) // 3
        return text, estimated, estimated
    tail_size = char_limit // 8
    marker = "\n\n[Document ending]\n"
    head = text[: char_limit - tail_size - len(marker)]
    tail = text[-tail_size:]
    # Do not stop in the middle of a sentence, unless the document has no usable line breaks.
    line_end = head.rfind("\n")
    if line_end > len(head) // 2:
        head = head[:line_end]
    line_start = tail.find("\n")
    if 0 <= line_start < len(tail) // 2:
        tail = tail[line_start + 1 :]
    sampled = head + marker + tail
    return sampled, (len(text) + 2) // 3, (len(sampled) + 2) // 3


def _sample_text_for_metadata(text: str, model: str, max_tokens: int) -> tuple[str, int, int]:
    """Fit long documents into the metadata prompt while retaining coverage."""
    if not text:
        return text, 0, 0
    max_tokens = max(1000, int(max_tokens))
    if settings.ai_provider == "ollama":
        # tiktoken knows no local model and downloads its word list from the internet.
        return _sample_by_characters(text, max_tokens)
    try:
        import tiktoken

        try:
            encoding = tiktoken.encoding_for_model(model)
        except KeyError:
            encoding = tiktoken.get_encoding("cl100k_base")
        tokens = encoding.encode(text)
        original_count = len(tokens)
        if original_count <= max_tokens:
            return text, original_count, original_count

        marker_budget = 32
        content_budget = max_tokens - marker_budget
        head_size = int(content_budget * 0.88)
        tail_size = content_budget - head_size
        parts = [encoding.decode(tokens[:head_size])]
        parts.append("\n\n[Document ending]\n" + encoding.decode(tokens[-tail_size:]))
        sampled_tokens = encoding.encode("".join(parts))[:max_tokens]
        return encoding.decode(sampled_tokens), original_count, len(sampled_tokens)
    except Exception:  # noqa: BLE001
        return _sample_by_characters(text, max_tokens)


def _task_choice(file_id: int | None, requested: str | None) -> tuple[str, dict[str, str] | None, str | None] | None:
    """Bind the click and any own key to the same scoped file, including its Tribe."""
    from app.database import SessionLocal as session_factory

    if file_id is not None:
        with session_factory() as db:
            record = db.get(FileRecord, file_id)
            if record:
                if not has_file_role(record, current_ai_owner(), db, minimum_role=FILE_SHARE_ROLE_EDITOR):
                    return None
                if superseded_level(requested, record.ai_quality_level):
                    # An earlier message must not reset a later, more thorough choice.
                    return None
                return (
                    resolve_level(record, requested),
                    effective_ai_config(record.owner_id, db=db, tribe_id=record.tribe_id),
                    record.ai_quality_level,
                )
    return (default_level(), None, None) if allow_unbound_document() else None


def _metadata_for_embedding(file_id: int | None, extracted: dict, observed: str | None = None) -> dict | None:
    """Reapply manual fields under the owner context bound by the Celery task guard."""
    from app.database import SessionLocal as session_factory

    if file_id is not None:
        with session_factory() as db:
            record = db.get(FileRecord, file_id, with_for_update=True)
            if record:
                if not has_file_role(record, current_ai_owner(), db, minimum_role=FILE_SHARE_ROLE_EDITOR):
                    return None
                if extracted and record.ai_quality_level != observed:
                    return None
                current = stored_metadata(record)
                if extracted and record.ai_quality_level != extracted["quality_level"]:
                    record.ai_quality_level = extracted["quality_level"]
                    db.commit()
                return public_metadata(preserve_edits(current, extracted) if extracted else current)
    if not allow_unbound_document():
        return None
    return public_metadata(preserve_edits({}, extracted))


def _apply_einvoice(file_id: int | None, filename: str, metadata: dict, raw_facts: object) -> object:
    """Overlay the structured values of an e-invoice (#1559) on the AI metadata; return the facts to store.

    Structured values win over the AI's.  Any problem leaves the AI's result untouched.
    """
    try:
        paths = [filename] if os.path.isabs(filename) else []
        if file_id is not None:
            with SessionLocal() as db:
                record = db.get(FileRecord, file_id)
                if record is not None:
                    paths += [str(p) for p in (record.original_file_path, record.processed_file_path) if p]
        for path in paths:
            if not path.lower().endswith(".pdf") or not os.path.exists(path):
                continue
            xml = extract_embedded_xml(path)
            invoice = parse_invoice(xml) if xml else None
            if invoice:
                facts = apply_to_metadata(invoice, metadata)
                return raw_facts if facts is None else facts
    except Exception as exc:  # noqa: BLE001 - e-invoice reading is optional
        logger.warning("Could not read an e-invoice for file %s (%s)", file_id, type(exc).__name__)
    return raw_facts


def _store_facts(file_id: int | None, metadata: dict, raw_facts: object, text: str = "") -> None:
    """Validate and store the facts of this extraction. A failure here never stops the pipeline."""
    if file_id is None:
        return
    try:
        facts = parse_facts(settle_if_enabled(raw_facts, metadata, text)) if facts_allowed(metadata) else []
        with SessionLocal() as db:
            record = db.get(FileRecord, file_id)
            if record is not None and not is_split(db, file_id):  # the letters of a split scan bring their own
                if wrote_invoice(metadata, names_of(db, record.owner_id)):  # nobody pays their own invoice
                    facts = [fact for fact in facts if fact["kind"] != "payment_due"]
                replace_ai_facts(db, record, facts)
                _attach_contract(db, record, metadata)
    except Exception as exc:  # noqa: BLE001 - facts are optional
        logger.warning("Could not store document facts for file %s (%s)", file_id, type(exc).__name__)


def _attach_contract(db, record: FileRecord, metadata: dict) -> None:
    """Join the document to its contract or suggest one (#1531). A failure here never stops the pipeline."""
    try:
        if attach_document(db, record, metadata) is not None:
            db.commit()
    except Exception as exc:  # noqa: BLE001 - contracts are optional
        db.rollback()
        logger.warning("Could not attach file %s to a contract (%s)", record.id, type(exc).__name__)


def _store_tax(file_id: int | None, metadata: dict, raw_tax: object, text: str | None = None) -> None:
    """Validate and store the tax suggestion. A failure here never stops the pipeline."""
    if file_id is None:
        return
    try:
        suggestion = parse_tax(raw_tax, metadata)
        with SessionLocal() as db:
            record = db.get(FileRecord, file_id)
            if record is not None and not is_split(db, file_id):
                replace_ai_items(db, record, suggestion, metadata, text)
    except Exception as exc:  # noqa: BLE001 - tax items are optional
        logger.warning("Could not store tax items for file %s (%s)", file_id, type(exc).__name__)


def _store_protection_level(file_id: int | None, metadata: dict, raw_level: object) -> None:
    """Classify the document (#1577). On failure it stays unclassified, which agents treat as D2."""
    if file_id is None:
        return
    try:
        with SessionLocal() as db:
            record = db.get(FileRecord, file_id, with_for_update=True)
            if record is not None and apply_automatic_level(record, metadata, raw_level):
                db.commit()
    except Exception as exc:  # noqa: BLE001 - the document itself must go on
        logger.warning("Could not store the protection level of file %s (%s)", file_id, type(exc).__name__)


def _note_rules(file_id: int | None, metadata: dict, text: str) -> None:
    """Say whom the letter is about by its owner's own rules. A failure here never stops the pipeline."""
    if file_id is None:
        return
    try:
        with SessionLocal() as db:
            record = db.get(FileRecord, file_id)
            if record is not None and note_letter(db, record, metadata, text):
                db.commit()
    except Exception as exc:  # noqa: BLE001 - rules are optional
        logger.warning("Could not apply the owner's rules to file %s (%s)", file_id, type(exc).__name__)


def _assign_projects(file_id: int | None, metadata: dict, text: str) -> None:
    """Suggest or assign the owner's projects (#1564). A failure here never stops the pipeline."""
    if file_id is None:
        return
    try:
        with SessionLocal() as db:
            record = db.get(FileRecord, file_id)
            if record is not None and assign_document(db, record, metadata, text):
                db.commit()
    except Exception as exc:  # noqa: BLE001 - projects are optional
        logger.warning("Could not assign file %s to projects (%s)", file_id, type(exc).__name__)


def _attach_matter(file_id: int | None, metadata: dict, text: str) -> None:
    """Link the letter to its matter by a shared number, or ask once (#1936), and keep the sender's address (#2063). A failure never stops the pipeline."""
    if file_id is None:
        return
    try:
        with SessionLocal() as db:
            record = db.get(FileRecord, file_id)
            if record is not None:
                attach_matter(db, record, metadata, text)
                db.commit()
                read_letter_safely(db, record, metadata, text)
                db.commit()
    except Exception as exc:  # noqa: BLE001 - matters are optional
        logger.warning("Could not look for the matter of file %s (%s)", file_id, type(exc).__name__)


def _wait_for_answer(task_id: str, file_id: int | None, letter: dict[str, Any]) -> bool:
    """Whether the document is in the archive already, so that its owner is asked before it is filed."""
    if not hold_if_duplicate(file_id, letter["text"], letter["metadata"], letter):
        return False
    log_task_progress(
        task_id,
        "extract_metadata_with_gpt",
        "success",
        "This document seems to be in the archive already; waiting for an answer before it is filed",
        file_id=file_id,
    )
    return True


def file_letter(
    *,
    file_id: int | None,
    filename: str,
    text: str,
    metadata: dict[str, Any],
    embed_options: dict[str, Any],
    found: dict[str, Any] | None = None,
) -> None:
    """Store what follows from the details of a document and hand it to the next step.

    *found* is what the AI read besides the metadata; without AI there is nothing to store.
    """
    if found is not None:
        _store_facts(file_id, metadata, found.get("facts"), text)
        _note_rules(file_id, metadata, text)  # before the tax entries, which follow the rules
        _store_tax(file_id, metadata, found.get("tax"), text)
        _store_protection_level(file_id, metadata, found.get("level"))
        _assign_projects(file_id, metadata, text)
        _attach_matter(file_id, metadata, text)
    embed_metadata_into_pdf.delay(filename, text, metadata, file_id, **embed_options)


def _describe_pictures(
    task_id: str, filename: str, file_id: int | None, own: dict | None, model: str
) -> tuple[ImageDescription | None, str | None]:
    """Ask the vision model what a document without readable text shows.

    Returns the description, or None, and the original file name. Rate limits and quota errors are
    raised for the task's retry policy; every other failure only skips the description.
    """
    original_name = None
    language = settings.default_document_language
    record_paths: list[str | None] = []
    if file_id is not None:
        with SessionLocal() as db:
            record = db.get(FileRecord, file_id)
            if record is not None:
                original_name = os.path.basename(record.original_filename or "") or None
                record_paths = [str(p) for p in (record.processed_file_path, record.original_file_path) if p]
                profile = db.query(UserProfile).filter_by(user_id=record.owner_id).first() if record.owner_id else None
                if profile is not None and profile.default_document_language:
                    language = profile.default_document_language
    path = resolve_document_path(filename, record_paths)
    if path is None:
        return None, original_name
    code = (language or "en").strip().lower()[:2]
    try:
        provider = build_user_provider(own) if own else get_ai_provider()
        vision_model = settings.image_description_model or model
        if isinstance(provider, OllamaProvider) and not provider.sees_images(vision_model):
            log_task_progress(
                task_id,
                "describe_images",
                "skipped",
                translate("image_description.no_vision", model=vision_model),
                file_id=file_id,
            )
            return None, original_name
        description = describe_document(
            path,
            provider,
            vision_model,
            original_name=original_name,
            language=LANGUAGE_NAMES.get(code, code),
        )
    except ProviderQuotaError:
        raise
    except Exception as exc:
        logger.warning("[%s] Picture description failed (%s)", task_id, type(exc).__name__)
        log_task_progress(
            task_id,
            "describe_images",
            "failure",
            translate("image_description.failed"),
            file_id=file_id,
            detail=type(exc).__name__,
        )
        return None, original_name
    if description is None:
        log_task_progress(
            task_id, "describe_images", "skipped", translate("image_description.no_answer"), file_id=file_id
        )
        return None, original_name
    log_task_progress(
        task_id,
        "describe_images",
        "success",
        translate("image_description.described"),
        file_id=file_id,
        detail=f"kind={description.kind}, pages={description.pages}",
    )
    return description, original_name


def _note_unreachable(task, file_id: int | None, error: Exception, provider: str, model: str) -> None:
    """Keep which AI did not answer and why; after the last attempt the step counts as failed."""
    limit = settings.provider_limits_max_retries if isinstance(error, ProviderQuotaError) else task.max_retries
    # A full local budget only waits, however long it takes.
    last = not isinstance(error, ProviderQuotaExceeded) and task.request.retries >= limit
    log_task_progress(
        task.request.id,
        "extract_metadata_with_gpt",
        "failure" if last else "in_progress",
        "AI provider classification failed" if last else "The AI provider did not answer, trying again later",
        file_id=file_id,
        detail=describe_ai_failure(error, provider, model),
    )


@celery.task(base=ProviderTaskWithRetry, bind=True)
def extract_metadata_with_gpt(
    self,
    filename: str,
    cleaned_text: str,
    file_id: int = None,
    *,
    quality_level: str | None = None,
    allow_text_repair: bool = True,
):
    """
    Uses OpenAI to classify document metadata.

    Args:
        filename: Can be either a basename (e.g., "file.pdf") or a full path (e.g., "/workdir/processed/file.pdf")
        cleaned_text: The extracted text from the document
        file_id: Optional file ID for tracking
        allow_text_repair: False for the scheduled metadata-only backfill of existing documents.
    """
    task_id = self.request.id
    logger.info(f"[{task_id}] Starting metadata extraction for: {filename}")
    log_task_progress(
        task_id,
        "extract_metadata_with_gpt",
        "in_progress",
        f"Extracting metadata for {os.path.basename(filename)}",
        file_id=file_id,
    )

    # Get file_id from database if not provided
    if file_id is None:
        tmp_dir = os.path.join(settings.workdir, "tmp")
        # Handle both basename and full path
        if os.path.isabs(filename):
            file_path = filename
        else:
            file_path = os.path.join(tmp_dir, filename)
        if os.path.exists(file_path):
            with SessionLocal() as db:
                file_record = db.query(FileRecord).filter_by(local_filename=file_path).first()
                if file_record:
                    file_id = file_record.id

    # Both the native text and OCR branches converge here, before prompt construction.
    input_name = os.path.basename(filename)
    if allow_text_repair:
        filename, cleaned_text = repair_text(filename, cleaned_text, file_id, task_id)
    cleaned_text = apply_stored(filename, cleaned_text, file_id, task_id)
    # Some PDFs contain halves of character pairs. They cannot be sent to any AI or stored as they are.
    cleaned_text = cleaned_text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    # A disposable repair filename must never become the name used for delivery.
    embed_options = {"fallback_name": input_name} if os.path.basename(filename) != input_name else {}
    # A waiting document of a Tribe's shared intake: the people it is for decide, and only its text names them.
    people_allow = people_decide_ai(file_id, [cleaned_text])
    if people_allow is not None:
        set_task_ai(people_allow)
    ai_off_for_account = not (ai_enabled_for_file(file_id) if people_allow is None else people_allow)
    choice = (
        (default_level(), None, None)
        if ai_off_for_account
        else _task_choice(file_id, quality_kwargs(self, quality_level).get("quality_level"))
    )
    if choice is None:
        log_task_progress(
            task_id, "extract_metadata_with_gpt", "skipped", "Document access or selection changed", file_id=file_id
        )
        return {"skipped": True}
    level, own, observed = choice
    if ai_off_for_account or (own is None and not is_ai_provider_configured()):
        provider = (settings.ai_provider or "openai").lower()
        if people_allow is False:
            message = "No AI: the recipient is not certain or does not allow it; continuing without extracted metadata"
        elif ai_off_for_account:
            message = "AI processing is turned off for this account; continuing without extracted metadata"
        else:
            message = f"AI provider '{provider}' is not configured; continuing without extracted metadata"
        logger.info("[%s] %s", task_id, message)
        log_task_progress(
            task_id,
            "extract_metadata_with_gpt",
            "skipped",
            message,
            file_id=file_id,
        )
        existing = _metadata_for_embedding(file_id, {})
        if existing is None:
            return {"skipped": True}
        letter = {"filename": filename, "text": cleaned_text, "metadata": existing, "embed_options": embed_options}
        if _wait_for_answer(task_id, file_id, letter):
            return {"held": True}
        file_letter(file_id=file_id, **letter)
        return {"s3_file": input_name, "metadata": existing, "skipped": True}

    model = (own or {}).get("model") or model_for(level)
    provider_name = (own or {}).get("provider") or (settings.ai_provider or "openai").lower()
    # Photos and drawings give OCR nothing to read: describe the pictures instead (off by default).
    ai_input = cleaned_text
    image_description = None
    # Not in the scheduled metadata backfill (allow_text_repair=False): no bulk vision calls.
    describe = allow_text_repair and getattr(settings, "image_description_enabled", False) is True
    if describe and needs_image_description(cleaned_text):
        image_description, original_name = _describe_pictures(task_id, filename, file_id, own, model)
        if image_description is not None:
            ai_input = image_description.as_metadata_input(original_name, cleaned_text)
    metadata_text, original_tokens, sampled_tokens = _sample_text_for_metadata(
        ai_input,
        model,
        settings.metadata_max_input_tokens,
    )
    if sampled_tokens < original_tokens:
        logger.info(
            "[%s] Sampled metadata input from %d to %d tokens for %s",
            task_id,
            original_tokens,
            sampled_tokens,
            filename,
        )
        log_task_progress(
            task_id,
            "metadata_input_sampling",
            "success",
            f"Sampled metadata input from {original_tokens} to {sampled_tokens} tokens",
            file_id=file_id,
        )

    try:
        logger.info(f"[{task_id}] Sending classification request for {filename}...")
        log_task_progress(task_id, "call_ai_provider", "in_progress", "Calling AI provider API", file_id=file_id)
        provider = build_user_provider(own) if own else get_ai_provider()
        topics = topics_for_file_id(file_id)
        filing = filing_config_for_file_id(file_id)  # recommended structure (#1617), off by default
        # The user's own earlier corrections for this sender (#1709), off by default.
        from app.utils.metadata_learning import prompt_section_for_file_id

        corrections = prompt_section_for_file_id(file_id, metadata_text)
        names = known_names.for_file_id(file_id)
        messages = build_metadata_messages(
            metadata_text,
            topics,
            filing,
            corrections,
            known_names_section=names.prompt_section(metadata_text) if names else "",
            business_section=business_receipts.prompt_section_for_file_id(file_id),
        )
        metadata: dict | None = None
        content = ""
        for attempt in range(1, AI_JSON_MAX_ATTEMPTS + 1):
            content = provider.chat_completion(messages=messages, model=model, temperature=0)

            log_task_progress(
                task_id,
                "call_ai_provider",
                "success",
                "Received AI provider response",
                file_id=file_id,
            )

            metadata = parse_metadata_json(content)
            if metadata is not None or attempt == AI_JSON_MAX_ATTEMPTS:
                break

            logger.warning(
                "[%s] AI response for %s contained no valid JSON object; asking again (attempt %d of %d)",
                task_id,
                filename,
                attempt + 1,
                AI_JSON_MAX_ATTEMPTS,
            )
            log_task_progress(
                task_id,
                "parse_metadata",
                "in_progress",
                "Invalid JSON in response, asking the AI provider again",
                file_id=file_id,
            )
            messages = messages + [
                {"role": "assistant", "content": content},
                {"role": "user", "content": AI_JSON_REPAIR_PROMPT},
            ]

        if metadata is None:
            logger.error(f"[{task_id}] Could not find valid JSON in GPT response for {filename}.")
            log_task_progress(
                task_id,
                "extract_metadata_with_gpt",
                "failure",
                "Invalid JSON in response",
                file_id=file_id,
                detail=f"Could not parse valid JSON after {AI_JSON_MAX_ATTEMPTS} attempts. "
                + describe_ai_failure(None, provider_name, model),
            )
            return {}

        # Drop placeholder dates such as "0000-00-00", and dates whose year the text does not contain
        # (models write a default such as 2023-10-01 when a document has no date).
        normalize_metadata(metadata, ai_input)
        if image_description is not None:  # then ai_input holds no digits of the text that was read
            apply_postage(metadata, cleaned_text)
        # Own topic folders (#1609): only a name from the list or "Sonstiges"; no list, no field.
        normalize_topic(metadata, topics)
        # Recommended structure (#1617): only places from the tree; no structure, no field.
        normalize_filing(metadata, filing)
        metadata["quality_level"] = level
        if image_description is not None:
            metadata["image_description"] = image_description.as_metadata()
        # Facts (#1523) are kept in their own table, not in the stored metadata JSON.
        raw_facts = metadata.pop("facts", None)
        raw_tax = metadata.pop("tax", None)  # kept in its own table too (#1529)
        raw_level = metadata.pop(PROTECTION_KEY, None)  # kept in its own column (#1577)
        raw_facts = _apply_einvoice(file_id, filename, metadata, raw_facts)
        # Match even structured senders, then let _metadata_for_embedding restore the user's edits.
        if names is not None:
            names.map_metadata(metadata)

        # SECURITY: Validate filename format from GPT to prevent path traversal
        # The prompt requests filenames with only letters, numbers, periods, and underscores
        # Enforce this constraint to prevent malicious filenames
        suggested_filename = metadata.get("filename", "")
        if suggested_filename:
            # Check if filename contains only safe characters AND explicitly check for ".."
            # Defense in depth: While the regex VALID_FILENAME_PATTERN already excludes / and \,
            # we explicitly reject ".." to guard against:
            # 1. Potential locale-specific \w behavior
            # 2. Files literally named ".." which are valid but problematic
            # 3. Future code changes that might relax the regex
            if not VALID_FILENAME_RE.match(suggested_filename) or ".." in suggested_filename:
                logger.warning(f"[{task_id}] Invalid filename format from GPT: '{suggested_filename}', using fallback")
                # Reset to empty to trigger fallback to original filename
                metadata["filename"] = ""

        log_task_progress(
            task_id,
            "parse_metadata",
            "success",
            f"Parsed metadata: {list(metadata.keys())}",
            file_id=file_id,
        )

        # Trigger the next step: embedding metadata into the PDF
        # Pass the filename (can be basename or full path) so embed_metadata_into_pdf can find the file on disk
        metadata = _metadata_for_embedding(file_id, metadata, observed)
        if metadata is None:
            log_task_progress(
                task_id, "extract_metadata_with_gpt", "skipped", "Document access or selection changed", file_id=file_id
            )
            return {"skipped": True}
        letter = {
            "filename": filename,
            "text": cleaned_text,
            "metadata": metadata,
            "embed_options": embed_options,
            "found": {"facts": raw_facts, "tax": raw_tax, "level": raw_level},
        }
        if _wait_for_answer(task_id, file_id, letter):
            return {"held": True}
        logger.info(f"[{task_id}] Queueing metadata embedding task")
        log_task_progress(
            task_id, "extract_metadata_with_gpt", "success", "Metadata extracted, queuing embed task", file_id=file_id
        )
        file_letter(file_id=file_id, **letter)

        return {"s3_file": input_name, "metadata": metadata}

    except Exception as e:
        # Keep transient upstream failures visible to Celery's retry policy.
        # Returning an empty metadata object here permanently loses work and
        # makes a provider 429 look like a successful document.
        status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
        network_failure = isinstance(e, (TimeoutError, ConnectionError, OSError))
        try:
            import openai

            network_failure = network_failure or isinstance(e, openai.APIConnectionError)
        except (ImportError, AttributeError):
            pass
        if (
            isinstance(e, ProviderQuotaError)
            or network_failure
            or status == 429
            or (isinstance(status, int) and status >= 500)
        ):
            # Without this note a person would only see that the step took too long.
            _note_unreachable(self, file_id, e, provider_name, model)
            raise
        logger.error("[%s] AI provider classification failed (%s)", task_id, type(e).__name__)
        log_task_progress(
            task_id,
            "extract_metadata_with_gpt",
            "failure",
            "AI provider classification failed",
            file_id=file_id,
            detail=describe_ai_failure(e, provider_name, model),
        )
        return {}
