"""Publish unlocked PDF originals without sending their passwords to workers."""

import hashlib
import os
import tempfile
from pathlib import Path

import pikepdf
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, ProcessingLog
from app.utils.file_operations import hash_file
from app.utils.filename_utils import sanitize_filename
from app.utils.i18n import translate
from app.utils.user_scope import has_file_role

UNLOCKED_SUFFIX = ".unlocked.pdf"


class WrongPdfPasswordError(ValueError):
    """The supplied password could not open this PDF."""


class PdfNotEncryptedError(ValueError):
    """The PDF is already open without encryption."""


class UnlockQueueError(Exception):
    """The new original was committed, but processing could not start."""


def _inside_workdir(path: Path) -> bool:
    """Reject symlinks (including ancestors), traversal, and paths outside storage."""
    resolved = path.resolve()
    return resolved == path.absolute() and resolved.is_relative_to(Path(settings.workdir).resolve())


def unlocked_target(source: Path) -> Path:
    """Derive a new path only from the server's stored source name."""
    if not _inside_workdir(source) or not source.is_file():
        raise ValueError
    directory = Path(settings.workdir).resolve() / "original"
    if not _inside_workdir(directory):
        raise ValueError
    directory.mkdir(exist_ok=True)
    return directory / (sanitize_filename(source.stem) + UNLOCKED_SUFFIX)


def unlock_pdf(source_path: str, password: str, target_path: str) -> None:
    """Save an unencrypted PDF atomically, exposing no parser diagnostics or credentials."""
    target = Path(target_path)
    temporary = None
    try:
        pdf = pikepdf.open(source_path, password=password)
    except pikepdf.PasswordError:
        raise WrongPdfPasswordError from None
    except Exception:
        raise ValueError from None
    try:
        with pdf:
            if not pdf.is_encrypted:
                raise PdfNotEncryptedError
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
                temporary = Path(output.name)
                pdf.save(output)
                output.flush()
                os.fsync(output.fileno())
        # A check followed by replace can overwrite another record's file.
        # Linking within the directory publishes atomically only if absent.
        os.link(temporary, target)
        temporary.unlink()
        temporary = None
        if os.name == "posix":
            directory = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except PdfNotEncryptedError:
        raise
    except FileExistsError:
        raise FileExistsError from None
    except OSError:
        raise OSError from None
    except Exception:
        raise ValueError from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def swap_in_unlocked_copy(db: Session, record: FileRecord, unlocked_path: str, *, batch: bool = False) -> str:
    """Commit a complete copy before publishing. A broker failure leaves a usable retry source."""
    from app.tasks.process_document import process_document

    target = Path(unlocked_path)
    if (
        target.parent != Path(settings.workdir).resolve() / "original"
        or not _inside_workdir(target)
        or not target.is_file()
        or not target.name.endswith(UNLOCKED_SUFFIX)
    ):
        raise ValueError
    previous = Path(record.original_file_path) if record.original_file_path else None
    if (
        previous
        and previous.suffix.lower() == ".pdf"
        and previous.is_file()
        and previous.absolute().with_suffix(UNLOCKED_SUFFIX) == target
    ):
        # Bind cleanup to this exact unlocked file. The protected original's
        # SHA-256 stays in FileRecord.filehash for duplicate detection.
        db.add(
            ProcessingLog(
                file_id=record.id,
                step_name="unlock_pdf",
                status="success",
                message=translate("pdf_unlock.ready"),
                detail=f"{previous.suffix}:{hash_file(target)}",
            )
        )
    file_id, filename, owner = record.id, record.original_filename, record.owner_id
    record.original_file_path = str(target)
    record.file_size = target.stat().st_size
    db.commit()
    try:
        if batch:
            account = hashlib.sha256(str(owner or "single-user").encode(), usedforsecurity=False).hexdigest()
            task = process_document.apply_async(
                args=(str(target),),
                kwargs={"original_filename": filename, "file_id": file_id},
                priority=9,
                headers={"bulk_upload": True, "work_list_owner": account},
            )
        else:
            task = process_document.delay(str(target), original_filename=filename, file_id=file_id)
        return task.id
    except Exception:
        raise UnlockQueueError from None


def retire_encrypted_original(db: Session, file_id: int, owner_id: str | None, processed_file: str) -> None:
    """Retire only a verified pair after finalization of the current processed file."""
    record = db.query(FileRecord).filter_by(id=file_id, owner_id=owner_id).with_for_update().first()
    if not record or record.legal_hold or not has_file_role(record, owner_id, db, minimum_role="owner"):
        return
    if not record.original_file_path or record.processed_file_path != processed_file:
        return
    unlocked = Path(record.original_file_path)
    if not unlocked.name.endswith(UNLOCKED_SUFFIX) or unlocked.parent != Path(settings.workdir).resolve() / "original":
        return
    output = Path(processed_file)
    if any(not _inside_workdir(path) or not path.is_file() for path in (unlocked, output)):
        return
    if not output.stat().st_size or output.stat().st_mtime_ns < unlocked.stat().st_mtime_ns:
        return
    receipt = (
        db.query(ProcessingLog)
        .filter_by(file_id=file_id, step_name="unlock_pdf", status="success")
        .order_by(ProcessingLog.id.desc())
        .first()
    )
    if not receipt or not receipt.detail:
        return
    extension, _, digest = receipt.detail.partition(":")
    if extension.lower() != ".pdf" or digest != hash_file(unlocked):
        return
    sibling = unlocked.with_name(unlocked.name.removesuffix(UNLOCKED_SUFFIX) + extension)
    if not _inside_workdir(sibling) or not sibling.is_file():
        return
    with pikepdf.open(output) as filed:
        if filed.is_encrypted or not filed.pages:
            return
    if record.filehash == hash_file(sibling):
        sibling.unlink()
