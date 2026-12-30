"""Give scans processed without a text layer that layer later, and replace the copies already delivered.

Only the processed PDF changes; the original stays as it is. The PDF without the layer is kept under
``<workdir>/text-layer/<file id>/`` next to one small result file per destination, so a run can be repeated,
counted and taken back. The switch ``TEXT_LAYER_BACKFILL_ENABLED`` is off by default.

A delivered copy is replaced only where the destination still holds exactly the file DocuElevate delivered. If the
copy is gone, was moved or was changed there, nothing is written: this never creates a second copy.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess  # nosec B404
import tempfile
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import database
from app.config import settings
from app.models import FileDestinationLink, FileProcessingStep, FileRecord, IntegrationDirection, UserIntegration
from app.utils import document_versions
from app.utils.box_client import bound_credentials
from app.utils.delivered_copies import CHANGED, REPLACED, replace_copy
from app.utils.destination_rules import blocking_rule, tribe_blocked
from app.utils.document_recipients import is_delivery_recipient
from app.utils.encryption import decrypt_value
from app.utils.file_operations import hash_file
from app.utils.folder_template import resolve_destination_config
from app.utils.network import find_blocked_integration_host
from app.utils.ocr_provider import embed_text_layer
from app.utils.project_delivery import blocked as project_blocked
from app.utils.signed_pdf import is_signed
from app.utils.tribe_usage import count_pages
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)

#: Fewer characters than this in the whole PDF (or in the stored text) count as "no text".
MIN_TEXT = 30
_PAGE_SIZE = 500
#: This many versions are compared with a copy at a destination that is not the one before the last change.
_OLDER_VERSIONS = 5
_STEP = "upload_to_user_integration_"
#: Creating this file in the folder of the results ends a running backfill after the current documents.
STOP_FILE = "stop"


def results_root() -> Path:
    """Return the folder that holds the kept PDFs and the results."""
    return Path(settings.workdir) / "text-layer"


def folder_of(file_id: int) -> Path:
    return results_root() / str(int(file_id))


def kept_pdf(file_id: int) -> Path:
    """Return where the PDF without the text layer is kept."""
    return folder_of(file_id) / "before.pdf"


def has_text_layer(path: str | Path) -> bool | None:
    """Return whether the PDF contains selectable text, or ``None`` when it cannot be read."""
    try:
        done = subprocess.run(  # noqa: S603  # nosec B603 B607
            ["pdftotext", "-q", str(path), "-"],  # noqa: S607
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return len(b"".join(done.stdout.split())) >= MIN_TEXT


def processed_pdf(record: FileRecord) -> Path | None:
    """Return the processed PDF of *record*, or ``None`` when there is none that may be changed."""
    if not record.processed_file_path or not record.processed_file_path.lower().endswith(".pdf"):
        return None
    path = Path(record.processed_file_path).resolve()
    if not path.is_relative_to((Path(settings.workdir) / "processed").resolve()) or not path.is_file():
        return None
    if record.original_file_path and path == Path(record.original_file_path).resolve():
        return None
    return path


def candidates(owner_id: str) -> Iterator[int]:
    """Yield the documents of *owner_id*, newest first, with recognized text that is missing in their PDF."""
    before: int | None = None
    while True:
        with database.SessionLocal() as db:
            query = db.query(FileRecord).filter(
                FileRecord.owner_id == owner_id,
                FileRecord.is_duplicate.is_(False),
                FileRecord.deleted_at.is_(None),
                FileRecord.legal_hold.is_(False),
                func.length(FileRecord.ocr_text) >= MIN_TEXT,
            )
            if before is not None:
                query = query.filter(FileRecord.id < before)
            rows = query.order_by(FileRecord.id.desc()).limit(_PAGE_SIZE).all()
            found = [(int(row.id), processed_pdf(row)) for row in rows]
        if not found:
            return
        before = found[-1][0]
        pdfs = [(file_id, path) for file_id, path in found if path and stored_outcome(file_id) != "no_text"]
        with ThreadPoolExecutor(4) as pool:
            states = pool.map(has_text_layer, [path for _file_id, path in pdfs])
            missing = [file_id for (file_id, _path), state in zip(pdfs, states, strict=True) if state is False]
        yield from missing


def add_layer(file_id: int, owner_id: str) -> str:
    """Put the text layer into the processed PDF of one document. Repeating it changes nothing more.

    Returns:
        ``added``, ``present`` (it already has text), ``no_text`` (nothing was recognized), ``failed`` or ``skipped``.
    """
    with database.SessionLocal() as db:
        record = db.query(FileRecord).filter_by(id=file_id, owner_id=owner_id).first()
        if (
            record is None
            or record.deleted_at is not None
            or record.legal_hold
            or len(record.ocr_text or "") < MIN_TEXT
            or not has_file_role(record, owner_id, db, minimum_role="owner")
        ):
            return "skipped"
        path = processed_pdf(record)
    if path is None or is_signed(path):
        return "skipped"
    state = has_text_layer(path)
    if state is None:
        return "failed"
    if state:
        return "present"

    digest = hash_file(str(path))
    language = settings.tesseract_language or "eng"
    descriptor, name = tempfile.mkstemp(suffix=".pdf", dir=path.parent)
    os.close(descriptor)
    try:
        if not embed_text_layer(str(path), name, language=language):
            return "failed"
        if not has_text_layer(name):
            return "no_text"
        if count_pages(name) != count_pages(str(path)):
            logger.warning("[text-layer] page count of file %s changed; the PDF stays as it is", file_id)
            return "failed"
        kept = kept_pdf(file_id)
        kept.parent.mkdir(parents=True, exist_ok=True)
        partial = kept.with_suffix(".part")
        shutil.copy2(path, partial)
        # The document may have been processed again in the meantime. Then its new PDF wins.
        if hash_file(str(partial)) != digest or hash_file(str(path)) != digest:
            partial.unlink()
            return "failed"
        for result in kept.parent.glob("*.json"):
            result.unlink()
        os.replace(partial, kept)
        shutil.copymode(path, name)
        with database.SessionLocal() as db:
            _swap_in(db, file_id, Path(name), path, {"step": "text", "by": document_versions.MACHINE})
            db.commit()
    finally:
        Path(name).unlink(missing_ok=True)
    return "added"


def _swap_in(
    db: Session,
    file_id: int,
    replacement: Path,
    path: Path,
    step: dict[str, Any],
    made_by: str | None = None,
    made_from: int | None = None,
) -> None:
    """Put *replacement* in the place of the processed PDF and give both their versions. The caller commits."""
    record = db.query(FileRecord).filter_by(id=file_id).one()
    document_versions.keep_present(db, record)
    edited = step["by"] == document_versions.PERSON
    document_versions.add(
        db, record, replacement, [step], edited=edited, made_by=made_by, from_latest=True, made_from=made_from
    )
    os.replace(replacement, path)


def put_processed(
    db: Session,
    file_id: int,
    path: Path,
    data: bytes,
    step: dict[str, Any],
    *,
    made_by: str | None = None,
    made_from: int | None = None,
) -> None:
    """Replace the processed PDF at *path*. The file before it is kept, because that one lies at the destinations.

    *step* says in the list of versions what this was. The caller commits.
    """
    kept = kept_pdf(file_id)
    kept.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(suffix=".pdf", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        partial = kept.with_suffix(".part")
        shutil.copy2(path, partial)
        for result in kept.parent.glob("*.json"):
            result.unlink()
        os.replace(partial, kept)
        shutil.copymode(path, name)
        _swap_in(db, file_id, Path(name), path, step, made_by, made_from)
    finally:
        Path(name).unlink(missing_ok=True)


def take_back_layer(file_id: int, owner_id: str) -> str:
    """Put the kept PDF without the text layer back. Returns ``taken_back`` or ``skipped``."""
    kept = kept_pdf(file_id)
    with database.SessionLocal() as db:
        record = db.query(FileRecord).filter_by(id=file_id, owner_id=owner_id).first()
        allowed = record is not None and has_file_role(record, owner_id, db, minimum_role="owner")
        path = processed_pdf(record) if record is not None and allowed else None
    if path is None or not kept.is_file():
        return "skipped"
    after = kept.with_name("after.pdf")
    shutil.copy2(path, after)
    descriptor, name = tempfile.mkstemp(suffix=".pdf", dir=path.parent)
    os.close(descriptor)
    shutil.copy2(kept, name)
    with database.SessionLocal() as db:
        _swap_in(db, file_id, Path(name), path, {"step": "take_back", "by": document_versions.MACHINE})
        db.commit()
    os.replace(after, kept)
    for result in kept.parent.glob("*.json"):
        result.unlink()
    return "taken_back"


def delivered_to(db: Session, file_id: int) -> list[int]:
    """Return the personal destinations that received this document.

    Deliveries from before personal destinations existed are recorded by type only. For those, every active
    destination of that type counts; whether it really holds the copy is checked before anything is replaced.
    """
    owner_id = db.query(FileRecord.owner_id).filter(FileRecord.id == file_id).scalar()
    steps = {
        name.removeprefix("upload_to_")
        for (name,) in db.query(FileProcessingStep.step_name).filter(
            FileProcessingStep.file_id == file_id,
            FileProcessingStep.status == "success",
            FileProcessingStep.step_name.like("upload_to_%"),
        )
    }
    ids = []
    for row in db.query(UserIntegration).filter(
        UserIntegration.direction == IntegrationDirection.DESTINATION, UserIntegration.is_active.is_(True)
    ):
        if f"user_integration_{row.id}" in steps or (
            row.owner_id == owner_id and str(row.integration_type).lower() in steps
        ):
            ids.append(int(row.id))
    return sorted(ids)


def _store(file_id: int, integration_id: int, result: str) -> None:
    target = folder_of(file_id) / f"{int(integration_id)}.json"
    partial = target.with_suffix(".part")
    partial.write_text(json.dumps({"result": result}), "utf-8")
    os.replace(partial, target)


def stored_result(file_id: int, integration_id: int) -> str | None:
    """Return the stored result of this document at this destination, or ``None`` when it is still open."""
    try:
        data = json.loads((folder_of(file_id) / f"{int(integration_id)}.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return data.get("result")


def replace_at_destination(file_id: int, integration_id: int) -> str:
    """Replace the delivered copy of one document at one destination and store the result.

    Raises:
        Exception: When the destination cannot be reached, so that the caller can try again.
    """
    known = stored_result(file_id, integration_id)
    if known is not None:
        return known
    kept = kept_pdf(file_id)
    with database.SessionLocal() as db:
        record = db.get(FileRecord, file_id)
        row = db.get(UserIntegration, integration_id)
        path = processed_pdf(record) if record is not None else None
        if record is None or path is None or row is None or not kept.is_file() or record.deleted_at is not None:
            return "skipped"
        if not row.is_active or row.direction != IntegrationDirection.DESTINATION or row.paused_at is not None:
            return "paused"
        if row.owner_id != record.owner_id and not is_delivery_recipient(db, file_id, row.owner_id):
            return "blocked"
        itype = str(row.integration_type)
        config = json.loads(row.config) if row.config else {}
        if (
            blocking_rule(config, record) is not None
            or project_blocked(db, config, record, row.owner_id)
            or tribe_blocked(config, record, row.owner_id)
        ):
            return "blocked"
        secret = decrypt_value(row.credentials) if row.credentials else None
        credentials = bound_credentials(itype, integration_id, json.loads(secret) if secret else {})
        config = resolve_destination_config(itype, config, record)
        link = (
            db.query(FileDestinationLink.url)
            .filter_by(file_id=file_id, destination=f"user_integration_{integration_id}")
            .scalar()
        )
        title = record.ai_metadata
        # After two quick changes the destination may still hold the file from before the first one.
        older = [
            earlier
            for one in reversed(document_versions.versions_of(db, file_id))
            if (earlier := document_versions.stored_file(one.path)) is not None
        ][:_OLDER_VERSIONS]
    if find_blocked_integration_host(itype, config):
        return "blocked"
    result = CHANGED
    for old in (kept, *older):
        result = replace_copy(itype, config, credentials, old=old, new=path, link=link, ai_metadata=title)
        if result != CHANGED:
            break
    _store(file_id, integration_id, result)
    return result


def store_outcome(file_id: int, outcome: str) -> None:
    """Remember what happened to the document itself."""
    folder = folder_of(file_id)
    if outcome == "skipped" or (outcome == "present" and not folder.is_dir()):
        return
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "outcome").write_text("added" if outcome == "present" else outcome, "utf-8")


def stored_outcome(file_id: int) -> str | None:
    """Return what happened to the document itself, or ``None`` when it was not touched yet."""
    try:
        return (folder_of(file_id) / "outcome").read_text("utf-8")
    except OSError:
        return None


def open_destinations(file_id: int) -> list[int]:
    """Return the destinations where this document still has to be replaced."""
    if not kept_pdf(file_id).is_file():
        return []
    with database.SessionLocal() as db:
        ids = delivered_to(db, file_id)
    return [integration_id for integration_id in ids if stored_result(file_id, integration_id) is None]


def report() -> dict[str, Any]:
    """Count the results so far and list the documents whose delivered copy was not replaced."""
    outcomes: Counter[str] = Counter()
    counts: dict[int, Counter[str]] = {}
    left: dict[str, list[int]] = {}
    failed: list[int] = []
    for marker in results_root().glob("*/outcome"):
        file_id = int(marker.parent.name)
        outcome = stored_outcome(file_id) or "failed"
        outcomes[outcome] += 1
        if outcome in {"failed", "no_text"}:
            failed.append(file_id)
        for result_file in marker.parent.glob("*.json"):
            integration_id = int(result_file.stem)
            result = stored_result(file_id, integration_id)
            if result is None:
                continue
            counts.setdefault(integration_id, Counter())[result] += 1
            if result != REPLACED:
                left.setdefault(f"{integration_id}:{result}", []).append(file_id)
    return {
        "documents": dict(outcomes),
        "without_layer": sorted(failed),
        "destinations": {str(key): dict(counts[key]) for key in sorted(counts)},
        "not_replaced": {key: sorted(ids) for key, ids in sorted(left.items())},
    }
