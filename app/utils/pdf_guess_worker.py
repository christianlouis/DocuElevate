"""Guess an unknown password for one locked PDF with UPPPDF, isolated from the app.

This runs in a fresh ``python -I`` interpreter with no application environment and
with stdout and stderr muted, so UPPPDF's progress output and any discovered
password never reach a log. It writes the unlocked copy to the target path and
exits; the parent enforces the hard time and compute budget by killing the whole
process group when the deadline elapses. UPPPDF only ever runs against a document
the account already owns.
"""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pikepdf

# Exit codes shared with the parent runner in ``pdf_unlock.py``.
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NOT_ENCRYPTED = 2
EXIT_NO_MATCH = 4


def _guess(source: str, target: str, bruteforce: bool) -> int:
    source_path = Path(source)
    target_path = Path(target)

    # Never spend the budget on a PDF that is not actually encrypted.
    try:
        with pikepdf.open(source_path) as pdf:
            if not pdf.is_encrypted:
                return EXIT_NOT_ENCRYPTED
    except pikepdf.PasswordError:
        pass
    except Exception:
        return EXIT_ERROR

    # UPPPDF is vendored (app/vendor/upppdf.py); import it without pulling in the
    # rest of the application, so this child stays isolated under `python -I`.
    repo_root = str(Path(__file__).resolve().parents[2])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from app.vendor.upppdf import PDFUnlocker

    origin = os.getcwd()
    with tempfile.TemporaryDirectory() as workdir:
        # UPPPDF writes a password-memory JSON into its working directory; keep
        # it inside this directory so a discovered password is dropped with it.
        os.chdir(workdir)
        try:
            return _run(PDFUnlocker, workdir, source_path, target_path, bruteforce)
        finally:
            os.chdir(origin)


def _run(PDFUnlocker: type[Any], workdir: str, source_path: Path, target_path: Path, bruteforce: bool) -> int:
    candidate = Path(workdir) / "candidate.pdf"
    unlocker = PDFUnlocker(input_dir=workdir, output_dir=workdir)

    methods = [unlocker.unlock_with_known_passwords]
    if bruteforce and getattr(unlocker, "pdfcrack_available", False):
        methods.append(unlocker.unlock_with_pdfcrack)

    for method in methods:
        candidate.unlink(missing_ok=True)
        try:
            success, _password = method(source_path, candidate)
        except Exception:
            success = False
        if not success or not candidate.is_file() or not candidate.stat().st_size:
            continue
        # The unlocked copy must open without a password and keep its pages.
        try:
            with pikepdf.open(candidate) as opened:
                if opened.is_encrypted or not opened.pages:
                    continue
        except Exception:  # noqa: S112 - a candidate that will not reopen is simply skipped, never logged
            continue
        # Publish only once, never overwriting the staging path.
        with open(target_path, "xb") as output:
            with open(candidate, "rb") as unlocked:
                shutil.copyfileobj(unlocked, output)
            output.flush()
            os.fsync(output.fileno())
        return EXIT_OK

    return EXIT_NO_MATCH


if __name__ == "__main__":
    try:
        os.umask(0o077)
        # Mute UPPPDF's prints and any library diagnostics on both streams.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        payload = json.loads(os.environ.pop("PDF_GUESS_PAYLOAD"))
        sys.exit(_guess(str(payload[0]), str(payload[1]), bool(payload[2])))
    except SystemExit:
        raise
    except Exception:
        sys.exit(EXIT_ERROR)
