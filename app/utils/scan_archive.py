"""Capture the OCR working copy and publish a separate, validated, owner-only archive."""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from defusedxml.ElementTree import fromstring
from PIL import Image

from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord
from app.utils.ai_consent import ai_blocked, ai_enabled_for_file, current_ai_owner
from app.utils.processing_budget import remaining_time, time_limit
from app.utils.scan_archive_writer import (
    DPI,
    Line,
    Page,
    apply_corrections,
    embedded_layout,
    page_text,
    parse_tsv,
    write_candidate,
)
from app.utils.user_scope import has_file_role

logger = logging.getLogger(__name__)
MAX_BYTES = 100 * 1024 * 1024


def _directory() -> Path:
    base = Path(settings.workdir).resolve(strict=True)
    directory = base / "pdfa" / "scan-2u"
    if directory.parent.is_symlink() or directory.is_symlink():
        raise ValueError("Invalid archive directory")
    return directory


def _prefix(record: FileRecord) -> str:
    # A reassignment or a pointer copied from another record must not grant access.
    key = f"{record.id}:{record.owner_id}:{record.filehash}"
    return hashlib.sha256(key.encode()).hexdigest() + "-"


def archive_download_path(record: FileRecord, requester: str | None) -> Path | None:
    """Require the assigned account even if single-user mode treats every login as an owner."""
    if record.owner_id is None:
        if settings.multi_user_enabled:
            return None
    elif not requester or requester != record.owner_id:
        return None
    return archive_path(record)


def archive_path(record: FileRecord) -> Path | None:
    """Check a stored pointer after the caller has verified the owner's role."""
    if not record.scan_archive_path:
        return None
    try:
        path = Path(record.scan_archive_path)
        if (
            path.parent == _directory()
            and path.name.startswith(_prefix(record))
            and path.suffix == ".pdf"
            and not path.is_symlink()
            and path.is_file()
            and path.stat().st_nlink == 1
        ):
            return path
    except (OSError, ValueError):
        pass
    return None


def _validate(candidate: Path, pages: list[Page], deadline: float) -> None:
    # Both tools read our candidate, never the untrusted upload. Do not log
    # their output (text, paths and validation errors can contain private data).
    poppler = shutil.which("pdftotext")
    validator = shutil.which("verapdf")
    if not poppler or not validator:
        raise FileNotFoundError("Missing validation tools")
    text = subprocess.run(  # noqa: S603 - fixed tool, flags and private staging path
        [poppler, "-raw", "-enc", "UTF-8", str(candidate), "-"],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=remaining_time(deadline),
    ).stdout.decode("utf-8")
    if text.split("\f") != [page_text(page) + "\n" for page in pages] + [""]:
        raise ValueError("Archive text did not round-trip")
    xml = subprocess.run(  # noqa: S603 - fixed tool, flags and private staging path
        [validator, "--format", "xml", "--flavour", "2u", str(candidate)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=remaining_time(deadline),
    ).stdout
    reports = fromstring(xml).findall("./jobs/job/validationReport")
    if (
        len(reports) != 1
        or reports[0].get("isCompliant") != "true"
        or reports[0].get("jobEndStatus") != "normal"
        or reports[0].get("profileName") != "PDF/A-2u validation profile"
    ):
        raise ValueError("Archive validation failed")


class ScanArchive:
    """An optional staging area owned by one OCR task. Never change its OCR result."""

    def __init__(self, record: FileRecord) -> None:
        self.file_id = record.id
        self.owner = record.owner_id
        self.filehash = record.filehash
        self.source = record.local_filename
        self.pages: list[Page] = []
        self.active = True
        self.size = 0
        self.deadline = time.monotonic() + 120
        directory = _directory()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.stage = TemporaryDirectory(dir=directory, ignore_cleanup_errors=True)

    def capture(self, image: Image.Image, text: str, tsv: str) -> None:
        """Stage a lossless page only if layout and plain OCR contain identical words."""
        self._stage(image, parse_tsv(tsv, *image.size))
        if text.split() != page_text(self.pages[-1]).split():
            raise ValueError("OCR text and layout differ")

    def _stage(self, image: Image.Image, lines: tuple[Line, ...]) -> None:
        width, height = image.size
        if len(self.pages) >= 40 or width * height > 32_000_000:
            raise ValueError("Scan exceeds archive limits")
        path = Path(self.stage.name) / f"{len(self.pages)}.png"
        page = Page(path, width, height, lines)
        with image.convert("RGB") as raster:
            raster.info.clear()
            raster.save(path)
        self.size += path.stat().st_size
        if self.size > MAX_BYTES:
            raise ValueError("Scan exceeds archive limits")
        self.pages.append(page)

    def capture_embedded(self, text: str) -> None:
        """Recover existing boxes after combined scan clean-up without repeating OCR."""
        try:
            from pdf2image import convert_from_path

            poppler = shutil.which("pdftotext")
            if not poppler:
                raise FileNotFoundError("Missing pdftotext")
            layout = Path(self.stage.name) / "boxes.xhtml"
            with time_limit(self.deadline):
                subprocess.run(  # noqa: S603 - fixed flags, verified source and private output
                    [poppler, "-bbox-layout", "-enc", "UTF-8", self.source, str(layout)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=remaining_time(self.deadline),
                )
                if layout.stat().st_size > 16 * 1024 * 1024:
                    raise ValueError("Embedded layout too large")
                pages = embedded_layout(layout.read_bytes())
                if not 1 <= len(pages) <= 40:
                    raise ValueError("Invalid page count")
                for number, (width, height, lines) in enumerate(pages, 1):
                    if width * height > 32_000_000:
                        raise ValueError("Scan exceeds archive limits")
                    with convert_from_path(
                        self.source, dpi=DPI, first_page=number, last_page=number, timeout=remaining_time(self.deadline)
                    )[0] as image:
                        if image.size != (width, height):
                            raise ValueError("Embedded page dimensions differ")
                        self._stage(image, lines)
                if text.split() != " ".join(page_text(page) for page in self.pages).split():
                    raise ValueError("Embedded text and layout differ")
        except Exception as exc:
            self.close()
            logger.warning("Cannot stage embedded OCR for file_id=%s (%s)", self.file_id, type(exc).__name__)

    def _correct_ocr(self) -> list[Page]:
        """Check consent and the exact working copy again just before sending any text."""
        if (
            settings.scan_archive_enabled is not True
            or settings.scan_archive_ai_correction_enabled is not True
            or ai_blocked()
            or not self.owner
            or not self.owner.strip()
            or current_ai_owner() != self.owner
        ):
            return self.pages
        try:
            from app.utils.scan_archive_correction import correct_pages
            from app.utils.user_ai import effective_ai_config

            # Reserve at least 15 seconds of the original budget for local verification.
            deadline = min(self.deadline - 15, time.monotonic() + 20)
            if remaining_time(deadline) < 1:
                return self.pages
            with time_limit(deadline):
                with SessionLocal() as db:
                    record = (
                        db.query(FileRecord)
                        .filter_by(
                            id=self.file_id,
                            owner_id=self.owner,
                            filehash=self.filehash,
                            local_filename=self.source,
                            scan_archive_path=None,
                        )
                        .first()
                    )
                    if (
                        not record
                        or record.assignment_pending
                        or not has_file_role(record, self.owner, db, minimum_role="owner")
                        or not ai_enabled_for_file(self.file_id, db=db)
                    ):
                        return self.pages
                    own = effective_ai_config(self.owner, db=db, tribe_id=record.tribe_id)
                return correct_pages(self.pages, own, deadline)
        except Exception:
            # A provider exception may contain a prompt, output or credentials.
            return self.pages

    def finish(self, suggestions: str | None, *, single_tesseract: bool = False) -> bool:
        """Verify text and conformance before atomically claiming the first archive."""
        if not self.active or not self.pages:
            return False
        candidate = Path(self.stage.name) / "candidate.pdf"
        try:
            pages = self._correct_ocr() if single_tesseract and not suggestions else self.pages
            with time_limit(self.deadline):
                if suggestions:
                    pages = apply_corrections(self.pages, suggestions)
                write_candidate(pages, candidate)
                if candidate.stat().st_size > MAX_BYTES:
                    return False
                candidate.chmod(0o600)
                _validate(candidate, pages, self.deadline)
            with SessionLocal() as db:
                query = db.query(FileRecord).filter_by(
                    id=self.file_id,
                    owner_id=self.owner,
                    filehash=self.filehash,
                    local_filename=self.source,
                    scan_archive_path=None,
                )
                record = query.with_for_update().first()
                if not record or not has_file_role(record, current_ai_owner(), db, minimum_role="owner"):
                    return False
                target = _directory() / f"{_prefix(record)}{uuid4().hex}.pdf"
                if query.update({FileRecord.scan_archive_path: str(target)}, synchronize_session=False) != 1:
                    return False
                # A hard link publishes a complete file without clobbering
                # any existing copy, even when two workers finish concurrently.
                os.link(candidate, target)
                try:
                    candidate.unlink()
                    db.commit()
                except Exception:
                    target.unlink(missing_ok=True)
                    raise
                return True
        except Exception as exc:
            logger.warning("Scan archive skipped for file_id=%s (%s)", self.file_id, type(exc).__name__)
            return False

    def close(self) -> None:
        """Discard incomplete pages on any OCR, merge or validation failure."""
        self.active = False
        self.stage.cleanup()


def begin_scan_archive(file_id: int, filename: str) -> ScanArchive | None:
    """Bind the capture to this owner's exact working copy. Fail open for ordinary OCR."""
    if settings.scan_archive_enabled is not True:
        return None
    try:
        source = Path(filename)
        if (
            source.suffix.lower() != ".pdf"
            or source.is_symlink()
            or source.resolve(strict=True).parent != Path(settings.workdir).resolve(strict=True) / "tmp"
            or source.stat().st_size > MAX_BYTES
        ):
            return None
        if not shutil.which("verapdf") or not shutil.which("pdftotext"):
            logger.warning("Scan archive requires local veraPDF and pdftotext")
            return None
        with SessionLocal() as db:
            record = db.query(FileRecord).filter_by(id=file_id, local_filename=filename, scan_archive_path=None).first()
            if record and has_file_role(record, current_ai_owner(), db, minimum_role="owner"):
                return ScanArchive(record)
    except Exception as exc:
        logger.warning("Cannot stage scan archive for file_id=%s (%s)", file_id, type(exc).__name__)
    return None
