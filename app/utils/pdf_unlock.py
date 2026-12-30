"""Publish unlocked PDF originals without sending passwords through the task queue."""

import hashlib
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import pikepdf
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, PdfPassword, ProcessingLog
from app.utils import document_versions
from app.utils.encryption import decrypt_value, is_encryption_available
from app.utils.file_operations import hash_file
from app.utils.filename_utils import sanitize_filename
from app.utils.i18n import translate
from app.utils.pdf_password_worker import PdfNotEncryptedError, save_unlocked
from app.utils.privacy_rules import SINGLE_USER_PRIVACY_OWNER
from app.utils.signed_pdf import is_signed
from app.utils.user_scope import has_file_role

UNLOCKED_SUFFIX = ".unlocked.pdf"
_CHECKER = Path(__file__).with_name("pdf_password_worker.py")
_GUESS_CHECKER = Path(__file__).with_name("pdf_guess_worker.py")

# Exit codes of pdf_guess_worker.py.
_GUESS_OK = 0
_GUESS_NOT_ENCRYPTED = 2
_GUESS_NO_MATCH = 4


class WrongPdfPasswordError(ValueError):
    """The supplied password could not open this PDF."""


class UnlockQueueError(Exception):
    """The new original was committed, but processing could not start."""


class PasswordUnavailableError(Exception):
    """Preflight failed before any candidate could be checked against the PDF."""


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


def _undo_link(temporary: Path, target: Path) -> None:
    """Undo only a newly created link that still shares the staging inode."""
    staged = temporary.lstat()
    if staged.st_nlink == 2 and os.path.samestat(staged, target.lstat()):
        target.unlink()


def _publish(temporary: Path, target: Path) -> None:
    # Linking within the directory publishes atomically only if absent.
    os.link(temporary, target)
    try:
        if os.name == "posix":
            directory = os.open(target.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    except OSError:
        _undo_link(temporary, target)
        raise


def unlock_pdf(source_path: str, password: str, target_path: str, *, stage_only: bool = False) -> None:
    """Save privately. A caller staging inside its own temporary directory publishes once on commit."""
    target = Path(target_path)
    temporary = None
    try:
        if stage_only:
            # Even within the private directory, never overwrite a file. Remove
            # an incomplete write before the next candidate uses this path.
            fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            temporary = target
            with os.fdopen(fd, "wb") as stream:
                save_unlocked(source_path, password, stream)
            temporary = None
            return
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
            temporary = Path(output.name)
            save_unlocked(source_path, password, output)
        _publish(temporary, target)
    except pikepdf.PasswordError:
        raise WrongPdfPasswordError from None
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


def swap_in_unlocked_copy(
    db: Session,
    record: FileRecord,
    unlocked_path: str,
    *,
    batch: bool = False,
    continue_processing: bool = False,
    asked_by: str | None = None,
) -> str:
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
    document_versions.keep_present(db, record)
    step = {"step": "unlock", "by": document_versions.PERSON if asked_by else document_versions.MACHINE}
    # Nothing writes to the unlocked file again, so its version names it directly.
    document_versions.add(db, record, target, [step], edited=bool(asked_by), made_by=asked_by, in_place=True)
    record.original_file_path = str(target)
    record.file_size = target.stat().st_size
    db.commit()
    if continue_processing:
        # The existing process_document task continues with a separate working copy.
        return ""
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


def publish_staged_unlock(
    db: Session,
    record: FileRecord,
    staged: Path,
    target: Path,
    *,
    batch: bool = False,
    continue_processing: bool = False,
    asked_by: str | None = None,
) -> str:
    """Publish a verified staging file together with pending password changes.

    The caller owns the temporary directory and keeps the staging name until
    this function returns. A committed copy is always retained for reprocessing.
    """
    if (
        target.parent != Path(settings.workdir).resolve() / "original"
        or not target.name.endswith(UNLOCKED_SUFFIX)
        or not _inside_workdir(target.parent)
        or not _inside_workdir(staged)
        or not staged.is_relative_to(target.parent)
        or not staged.is_file()
        or not staged.stat().st_size
        or staged.stat().st_nlink != 1
    ):
        raise ValueError
    file_id, owner, original = record.id, record.owner_id, record.original_file_path
    try:
        db.flush()
        _publish(staged, target)
    except Exception:
        # A conflicting target is never ours to clean up. Cancel the pending
        # entry, use count and history before the session can be reused.
        db.rollback()
        raise
    try:
        return swap_in_unlocked_copy(
            db, record, str(target), batch=batch, continue_processing=continue_processing, asked_by=asked_by
        )
    except UnlockQueueError:
        raise
    except Exception:
        db.rollback()
        # A failed commit may actually have reached the server. Re-check the
        # old reference under lock. If the check fails, leave both files intact.
        current = (
            db.query(FileRecord)
            .filter_by(id=file_id, owner_id=owner, original_file_path=original)
            .with_for_update(nowait=True)
            .one_or_none()
        )
        if current and has_file_role(current, owner, db, minimum_role="owner"):
            _undo_link(staged, target)
        raise


def saved_passwords(db: Session, owner_id: str | None) -> list[PdfPassword]:
    """Return one account's most recently used entries first, without decrypting them."""
    account = owner_id if settings.multi_user_enabled else SINGLE_USER_PRIVACY_OWNER
    if not account:
        return []
    return (
        db.query(PdfPassword)
        .filter_by(owner_id=account)
        .order_by(PdfPassword.last_used_at.desc().nullslast(), PdfPassword.created_at.desc(), PdfPassword.id.desc())
        .all()
    )


def read_saved_password(entry: PdfPassword) -> str:
    """Decrypt an already scoped credential. Never accept plaintext or a decryption error marker."""
    try:
        if entry.password_encrypted.startswith("enc:") and is_encryption_available():
            value = decrypt_value(entry.password_encrypted)
            if value and value not in {"[ENCRYPTED - Cannot decrypt]", "[DECRYPTION FAILED]"}:
                return value
    except Exception:
        raise ValueError from None
    raise ValueError


def record_password_use(db: Session, entry: PdfPassword, file_id: int) -> None:
    """Update an owner's usage counter in the transaction that publishes the unlocked original."""
    expected = entry.password_encrypted
    active = (
        db.query(PdfPassword)
        .filter_by(id=entry.id, owner_id=entry.owner_id)
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    if not active or active.password_encrypted != expected:
        raise ValueError
    active.last_used_at = datetime.now(timezone.utc)
    # SQLite ignores FOR UPDATE, so increment in SQL even when two workers read the same count.
    active.use_count = PdfPassword.use_count + 1
    db.add(
        ProcessingLog(
            file_id=file_id,
            step_name="pdf_password_match",
            status="success",
            message=translate("pdf_unlock.saved_match", label=active.label),
        )
    )


def _check_candidates(
    source: Path, target: Path, working: Path | None, deadline: float, entries: list[PdfPassword]
) -> int:
    try:
        candidates = []
        for entry in entries:
            if time.monotonic() >= deadline:
                raise TimeoutError
            candidates.append(read_saved_password(entry))
    except ValueError:
        raise PasswordUnavailableError from None
    payload = json.dumps([str(source), str(target), str(working) if working else None, deadline, candidates]).encode()
    if time.monotonic() >= deadline:
        raise TimeoutError
    # Celery prefork workers cannot spawn multiprocessing children. Use a fresh
    # Python interpreter with no application environment, including no instance key.
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-I", "-B", str(_CHECKER)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={"SYSTEMROOT": os.environ["SYSTEMROOT"]} if os.name == "nt" else {},
    ) as process:
        try:
            output, _ = process.communicate(payload, timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise TimeoutError from None
        finally:
            if process.poll() is None:
                process.kill()
    if process.returncode == 3 or time.monotonic() >= deadline:
        raise TimeoutError
    if process.returncode == 2:
        raise PdfNotEncryptedError
    if process.returncode:
        raise ValueError
    return int(output)


def guess_for_request(source: Path, staged: Path, *, bruteforce: bool, deadline: float) -> bool:
    """Guess an unknown password for the account's own PDF with UPPPDF, within a hard budget.

    Returns True when ``staged`` now holds the unlocked copy, False when nothing worked.
    The whole process group is killed at the deadline, so brute force never outlives the
    budget or blocks the worker.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    payload = json.dumps([str(source), str(staged), bool(bruteforce)])
    env = {"PDF_GUESS_PAYLOAD": payload}
    if os.name == "nt":
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-I", "-B", str(_GUESS_CHECKER)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        # A new session lets us kill pdfcrack together with the worker on timeout.
        start_new_session=os.name != "nt",
    ) as process:
        try:
            process.communicate(timeout=remaining)
        except subprocess.TimeoutExpired:
            _terminate_group(process)
            raise TimeoutError from None
        finally:
            if process.poll() is None:
                _terminate_group(process)
    if time.monotonic() >= deadline:
        raise TimeoutError
    if process.returncode == _GUESS_OK:
        return True
    if process.returncode == _GUESS_NOT_ENCRYPTED:
        raise PdfNotEncryptedError
    if process.returncode == _GUESS_NO_MATCH:
        return False
    raise ValueError


def _terminate_group(process: subprocess.Popen) -> None:
    try:
        if os.name != "nt":
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        else:
            process.kill()
    except (ProcessLookupError, PermissionError, OSError):
        process.kill()


def check_saved_for_request(
    source: Path, staged: Path, entries: list[PdfPassword], deadline: float
) -> PdfPassword | None:
    """Check one already scoped set in a child, sharing the request deadline across a batch."""
    if not entries:
        return None
    index = _check_candidates(source, staged, None, deadline, entries)
    if index == -1:
        return None
    if not 0 <= index < len(entries):
        raise ValueError
    return entries[index]


def _attempt_details(digest: str, entries: list[PdfPassword]) -> tuple[str, str]:
    # Use creation data and IDs, never credential-derived hashes. Usage and label
    # changes do not change the candidates. A removal also changes the signature.
    revision = sorted((entry.id, entry.created_at.isoformat()) for entry in entries)
    identity = {
        "sha256": digest,
        "newest_created_at": max(created for _, created in revision),
        "revision": hashlib.sha256(json.dumps(revision).encode()).hexdigest(),
    }
    # A killed or failed child cannot tell us how far it got.
    return (
        json.dumps({"result": "no saved password fits", "tried": len(entries), **identity}),
        json.dumps({"result": "saved password check incomplete", "tried": None, **identity}),
    )


def try_saved_passwords(db: Session, owner_id: str | None, pdf_path: str) -> int | None:
    """Unlock one current working copy. Return the matching entry ID or leave the normal failure path in charge."""
    try:
        deadline = time.monotonic() + settings.pdf_password_auto_budget_seconds
        working = Path(pdf_path)
        if (
            not math.isfinite(deadline)
            or time.monotonic() >= deadline
            or (settings.multi_user_enabled and not owner_id)
            or working.parent.resolve() != Path(settings.workdir).resolve() / "tmp"
            or not _inside_workdir(working)
            or not working.is_file()
            or working.stat().st_size > settings.pdf_password_auto_max_mb * 1024 * 1024
        ):
            return None
        record = (
            db.query(FileRecord)
            .filter_by(local_filename=pdf_path, owner_id=owner_id)
            .populate_existing()
            .with_for_update(nowait=True)
            .one_or_none()
        )
        if not record or not has_file_role(record, owner_id, db, minimum_role="owner"):
            return None
        entries = saved_passwords(db, record.owner_id)
        if not entries or not record.original_file_path or record.original_file_path.endswith(UNLOCKED_SUFFIX):
            return None
        original = Path(record.original_file_path)
        target = unlocked_target(original)
        if target.exists() or original == working or original.stat().st_size != working.stat().st_size:
            return None
        digest = hash_file(working)
        miss, incomplete = _attempt_details(digest, entries)
        previous = db.query(ProcessingLog.id).filter_by(file_id=record.id, step_name="pdf_password_miss")
        if previous.filter(ProcessingLog.detail.in_((miss, incomplete))).first() or hash_file(original) != digest:
            return None
        with (
            tempfile.TemporaryDirectory(dir=target.parent) as archive,
            tempfile.TemporaryDirectory(dir=working.parent) as scratch,
        ):
            staged = Path(archive) / "original.pdf"
            work = Path(scratch) / "working.pdf"
            try:
                index = _check_candidates(working, staged, work, deadline, entries)
                if not -1 <= index < len(entries):
                    raise ValueError
            except PasswordUnavailableError:
                # Restoring the key must allow a first attempt without editing the saved entries.
                return None
            except Exception:
                # Timeouts and child errors consume the same one-shot budget as a complete miss.
                index = None
            if index is None or index == -1:
                db.add(
                    ProcessingLog(
                        file_id=record.id,
                        step_name="pdf_password_miss",
                        status="skipped",
                        message=translate("pdf_unlock.required" if index is None else "pdf_unlock.saved_miss"),
                        detail=incomplete if index is None else miss,
                    )
                )
                db.commit()
                return None
            entry = entries[index]
            matched_id = entry.id
            record_password_use(db, entry, record.id)
            publish_staged_unlock(db, record, staged, target, continue_processing=True)
            os.replace(work, working)
            return matched_id
    except Exception:
        # Preserve the protected state and never echo parser or storage diagnostics.
        db.rollback()
        return None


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
    if is_signed(sibling):
        return  # unlocking broke the signature, so only this file still proves it
    with pikepdf.open(output) as filed:
        if filed.is_encrypted or not filed.pages:
            return
    if record.filehash == hash_file(sibling):
        sibling.unlink()
