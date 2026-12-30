"""One bounded attempt to replace unusable input before metadata extraction."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pdf2image import convert_from_path
from PIL import Image
from pypdf import PdfReader, PdfWriter
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord
from app.utils import document_versions
from app.utils.ai_consent import current_ai_owner
from app.utils.file_metadata import stored_metadata
from app.utils.file_privacy import apply_first_matching_privacy_rule, queue_privacy_reconciliation
from app.utils.logging import log_task_progress
from app.utils.pdf_repair import run_pdf_tool
from app.utils.processing_budget import ProcessingBudget, remaining_time, time_limit
from app.utils.text_quality import assess_text
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)
_MAX_BYTES = 100 * 1024 * 1024
REPAIR_FIELDS = ("text_repair", "text_before_repair", "processing_budget", "scan_cleanup_copy")


def _ocr(command: list[str], deadline: float, *, capture: bool = False) -> bytes:
    result = run_pdf_tool(
        command, remaining_time(deadline), env={**os.environ, "OMP_THREAD_LIMIT": "1"}, capture=capture
    )
    if result.returncode:
        raise RuntimeError("OCR failed")
    return result.stdout or b""


def _fallback(source: Path, output: Path, pages: int, deadline: float) -> str:
    """Render one page at a time and emit text and searchable PDF in one Tesseract pass."""
    writer = PdfWriter()
    texts = []
    for page in range(1, pages + 1):
        png = source.with_suffix(".png")
        (image,) = convert_from_path(
            str(source), dpi=300, first_page=page, last_page=page, timeout=remaining_time(deadline)
        )
        with image:
            image.save(png, dpi=(300, 300))
            try:
                orientation = _ocr(["tesseract", str(png), "-", "--psm", "0"], deadline, capture=True)
            except RuntimeError:
                # A page with too few words may have no orientation result.
                orientation = b""
            rotation = re.search(rb"Rotate:\s*(90|180|270)\b", orientation)
            if rotation:
                with image.rotate(-int(rotation[1]), expand=True) as upright:
                    upright.save(png, dpi=(300, 300))
        base = source.parent / f"page-{page}"
        _ocr(["tesseract", str(png), str(base), "-l", "deu+eng", "--psm", "3", "txt", "pdf"], deadline)
        texts.append(base.with_suffix(".txt").read_text(encoding="utf-8"))
        writer.append(str(base.with_suffix(".pdf")))
    writer.write(str(output))
    return "\n".join(texts)


def _recognize(source: Path, output: Path, pages: int, deadline: float) -> str:
    sidecar = source.with_suffix(".txt")
    try:
        _ocr(
            [
                "ocrmypdf",
                "--force-ocr",
                "--rotate-pages",
                "--rotate-pages-threshold",
                "2",
                "--deskew",
                "--jobs",
                "1",
                "-l",
                "deu+eng+fra",
                "--sidecar",
                str(sidecar),
                "--output-type",
                "pdf",
                str(source),
                str(output),
            ],
            deadline,
        )
        text = sidecar.read_text(encoding="utf-8")
        if text.strip() and "[ocr skipped" not in text.lower() and output.is_file():
            return text
    except TimeoutError:
        raise
    except (RuntimeError, OSError):
        pass
    return _fallback(source, output, pages, deadline)


def _metadata(record: FileRecord) -> dict[str, Any]:
    value = json.loads(record.ai_metadata or "{}")
    return value if isinstance(value, dict) else {}


def public_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Never include archived OCR text or repair state in a sidecar or outgoing task."""
    return {key: value for key, value in metadata.items() if key not in REPAIR_FIELDS}


def retain_repair_history(record: FileRecord, extracted: dict[str, Any]) -> dict[str, Any]:
    """Merge internal repair state only from the stored record, never from AI output."""
    try:
        current = _metadata(record)
    except (TypeError, ValueError):
        current = {}
    return {**public_metadata(extracted), **{key: current[key] for key in REPAIR_FIELDS if key in current}}


def _source_version(path: Path) -> list[str | int]:
    """Identify a specific working copy without storing its absolute path."""
    stat = path.stat()
    return [path.name, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def _stored_version(filename: str | None, directory: str) -> list[str | int] | None:
    """Fingerprint a regular file directly under the expected storage directory."""
    if not filename:
        return None
    try:
        path = Path(filename)
        root = Path(settings.workdir).resolve() / directory
        if path.parent != root or root.is_symlink() or path.is_symlink() or not path.is_file():
            return None
        return _source_version(path)
    except (OSError, ValueError, RuntimeError):
        return None


def completed_repair_source(record: FileRecord, db: Session) -> str | None:
    """Reuse a completed repair only for this owner's unchanged original and processed PDF."""
    if not record.ai_metadata or not has_file_role(record, current_ai_owner(), db, minimum_role="owner"):
        return None
    repair = stored_metadata(record).get("text_repair")
    if (
        not isinstance(repair, dict)
        or repair.get("result") != "replaced"
        or not repair.get("original")
        or not repair.get("processed_copy")
        or not record.ocr_text
        or not record.processed_file_path
        or not record.processed_file_path.lower().endswith(".pdf")
        or _stored_version(record.original_file_path, "original") != repair["original"]
        or _stored_version(record.processed_file_path, "processed") != repair["processed_copy"]
    ):
        return None
    return record.processed_file_path


def bind_repaired_output(record: FileRecord, db: Session, repair: Any, source: str, output: str) -> bool:
    """Bind the final PDF to a successful repair or its subsequent reprocessing."""
    if not isinstance(repair, dict) or repair.get("result") != "replaced":
        return False
    if repair.get("working_copy") and repair["working_copy"] == _stored_version(source, "tmp"):
        if not has_file_role(record, current_ai_owner(), db, minimum_role="owner"):
            return False
    elif source not in (record.local_filename, record.processed_file_path) or not completed_repair_source(record, db):
        return False
    repair["processed_copy"] = _stored_version(output, "processed")
    return True


def _owns_source(record: FileRecord, path: Path) -> bool:
    sources = (record.local_filename, record.processed_file_path, record.original_file_path)
    return any(path == (Path(settings.workdir) / "tmp" / item).resolve() for item in sources if item)


def _claim(file_id: int, path: Path) -> dict[str, Any] | tuple[str, str] | None:
    """Claim the first attempt or resume the same repaired input after a provider retry."""
    with SessionLocal() as db:
        record = db.query(FileRecord).filter_by(id=file_id).with_for_update().first()
        if not record or not has_file_role(record, current_ai_owner(), db, minimum_role="owner"):
            return None
        if not _owns_source(record, path):
            return None
        metadata = _metadata(record)
        if "text_repair" in metadata:
            # Celery retries the original task arguments, including the broken text.
            previous = metadata["text_repair"]
            if not isinstance(previous, dict) or previous.get("result") != "replaced" or not record.ocr_text:
                return None
            version = previous.get("working_copy")
            name = version[0] if isinstance(version, list) and version else None
            if not isinstance(name, str) or not re.fullmatch(rf"repair-{file_id}-[a-z0-9_]+\.pdf", name):
                return None
            copy = Path(settings.workdir) / "tmp" / name
            if (
                previous.get("source") == _source_version(path)
                and not copy.is_symlink()
                and copy.is_file()
                and _source_version(copy) == version
            ):
                return str(copy), record.ocr_text
            return None
        metadata["text_repair"] = {
            "ran": True,
            "at": datetime.now(timezone.utc).isoformat(),
            "result": "failed",
            "source": _source_version(path),
            "original": _stored_version(record.original_file_path, "original"),
        }
        record.ai_metadata = json.dumps(metadata, ensure_ascii=False)
        db.commit()
        return metadata


def _commit_replacement(db: Session, path: Path, replacement: Path) -> None:
    """Keep the previous processed PDF available until the accompanying database commit succeeds."""
    db.flush()
    # Prefer a same-directory hard link to avoid copying large PDFs on the backlog worker.
    backup = path.with_name(f".{replacement.name}.previous")
    try:
        os.link(path, backup)
    except OSError:
        # Some network volumes do not support hard links. Finish the copy before swapping.
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".repair-", suffix=".previous", delete=False
        ) as handle:
            backup = Path(handle.name)
        try:
            shutil.copy2(path, backup)
        except BaseException:
            backup.unlink(missing_ok=True)
            raise
    try:
        os.replace(replacement, path)
    except BaseException:
        backup.unlink(missing_ok=True)
        raise
    try:
        db.commit()
    except BaseException:
        # If restoration itself fails, keep the backup available for recovery.
        os.replace(backup, path)
        raise
    try:
        backup.unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not remove previous processed PDF after text repair")


def _finish(
    file_id: int,
    path: Path,
    metadata: dict[str, Any],
    new_text: str | None,
    *,
    replacement: Path | None = None,
    expected_text: str | None = None,
) -> None:
    with SessionLocal() as db:
        record = db.query(FileRecord).filter_by(id=file_id).with_for_update().first()
        if not record or not has_file_role(record, current_ai_owner(), db, minimum_role="owner"):
            raise ValueError
        if not _owns_source(record, path) or metadata["text_repair"]["source"] != _source_version(path):
            raise ValueError
        if replacement is not None and (
            record.owner_id != current_ai_owner()
            or record.processed_file_path != str(path)
            or record.ocr_text != expected_text
            or not path.is_relative_to((Path(settings.workdir) / "processed").resolve())
            or path.resolve() != path
            or (record.original_file_path and path == Path(record.original_file_path).resolve())
        ):
            raise ValueError
        current = _metadata(record)
        if current.get("text_repair", {}).get("at") != metadata["text_repair"]["at"]:
            raise ValueError
        if replacement is not None:
            # The same-filesystem swap changes the basename, not the file identity.
            metadata["text_repair"]["processed_copy"] = [path.name, *_source_version(replacement)[1:]]
        current.update({key: metadata[key] for key in REPAIR_FIELDS if key in metadata})
        record.ai_metadata = json.dumps(current, ensure_ascii=False)
        privacy_changed = False
        if new_text is not None:
            record.ocr_text = new_text
            privacy_changed = apply_first_matching_privacy_rule(db, record)
        if replacement is None:
            db.commit()
        else:
            document_versions.keep_present(db, record)
            step = {"step": "text", "by": document_versions.MACHINE}
            document_versions.add(db, record, replacement, [step], from_latest=True)
            _commit_replacement(db, path, replacement)
        if privacy_changed:
            queue_privacy_reconciliation([file_id])


def repair_text(
    filename: str, text: str, file_id: int | None, task_id: str, *, replace_processed: bool = False
) -> tuple[str, str]:
    """Repair a temporary PDF or an explicitly selected backlog copy, preserving both inputs on failure."""
    if not settings.text_repair_enabled or not file_id:
        return filename, text
    metadata = None
    budget = None
    result = "skipped"
    reason = "repair_failed"
    repaired = None
    start = time.monotonic()
    try:
        old = assess_text(text)
        if old.usable:
            return filename, text
        root = Path(settings.workdir).resolve()
        tmp = root / "tmp"
        if tmp.is_symlink() or (tmp / filename).is_symlink():
            return filename, text
        path = (tmp / filename).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return filename, text
        claim = _claim(file_id, path)
        if isinstance(claim, tuple):
            return (filename, text) if replace_processed else claim
        if not claim:
            return filename, text
        metadata = claim
        if path.stat().st_size > _MAX_BYTES:
            reason = "size_limit"
            return filename, text
        # Do not open a large PDF when clean-up has already spent the allowance.
        saved = metadata.get("processing_budget")
        known_pages = saved.get("pages") if isinstance(saved, dict) else None
        if isinstance(known_pages, int) and known_pages > 0:
            budget = ProcessingBudget.from_metadata(known_pages, metadata)
        inspection_deadline = start + (budget.remaining() if budget else 60)
        if remaining_time(inspection_deadline) < 30:
            reason = "budget_exhausted"
            return filename, text
        tmp.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=tmp) as folder:
            source = Path(folder) / "input.pdf"
            with time_limit(inspection_deadline):
                if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif"}:
                    with Image.open(path) as image:
                        image.convert("RGB").save(source, resolution=300)
                else:
                    shutil.copyfile(path, source)
                pages = len(PdfReader(source).pages)
                remaining_time(inspection_deadline)
            if pages < 1 or pages > settings.text_repair_max_pages:
                reason = "page_limit"
                return filename, text
            budget = ProcessingBudget.from_metadata(pages, metadata)
            deadline = start + budget.remaining()
            if remaining_time(deadline) < 30:
                reason = "budget_exhausted"
                return filename, text
            with time_limit(deadline):
                output = Path(folder) / "output.pdf"
                candidate = _recognize(source, output, pages, deadline).replace("\x00", "").strip()
                assessment = assess_text(candidate)
                if not candidate or (
                    not assessment.usable
                    and (assessment.common_word_ratio <= 0 or assessment.common_word_ratio < 2 * old.common_word_ratio)
                ):
                    result = reason = "kept_old"
                    return filename, text
                if len(PdfReader(output).pages) != pages:
                    raise ValueError
                remaining_time(deadline)
                with tempfile.NamedTemporaryFile(
                    dir=tmp, prefix=f"repair-{file_id}-", suffix=".pdf", delete=False
                ) as handle:
                    repaired = Path(handle.name)
                os.replace(output, repaired)
                remaining_time(deadline)
                result = reason = "replaced"
                if not replace_processed:
                    metadata["text_repair"]["working_copy"] = _source_version(repaired)
                metadata["text_before_repair"] = text.replace("\x00", "")[:20000]

    except (TimeoutError, subprocess.TimeoutExpired):
        result, reason = "skipped", "budget_exhausted"
        if budget:
            budget.spend(budget.remaining())
    except Exception as exc:
        logger.warning("Text repair skipped for file %d (%s)", file_id, type(exc).__name__)
        result = "failed"
    finally:
        if metadata:
            metadata["text_repair"].update(result=result, reason=reason)
            try:
                if budget:
                    budget.spend(time.monotonic() - start)
                    budget.save(metadata)
                _finish(
                    file_id,
                    path,
                    metadata,
                    candidate if result == "replaced" else None,
                    replacement=repaired if replace_processed and result == "replaced" else None,
                    expected_text=text if replace_processed else None,
                )
            except Exception as exc:
                logger.warning("Could not save text repair for file %d (%s)", file_id, type(exc).__name__)
                result, reason = "failed", "save_failed"
            if result != "replaced" and repaired:
                try:
                    repaired.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove temporary repair for file %d", file_id)
            try:
                log_task_progress(
                    task_id, "repair_text", "success" if result == "replaced" else "skipped", reason, file_id=file_id
                )
            except Exception as exc:
                logger.warning("Could not log text repair for file %d (%s)", file_id, type(exc).__name__)
    if result == "replaced" and repaired:
        return (filename if replace_processed else str(repaired)), candidate
    return filename, text
