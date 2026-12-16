"""Isolated PDF password checks. Only the matching index may leave this process."""

import json
import os
import shutil
import sys
import time
from typing import BinaryIO

import pikepdf


class PdfNotEncryptedError(ValueError):
    """The PDF is already open without encryption."""


def save_unlocked(source: str, password: str, output: BinaryIO) -> None:
    """Write and sync an unencrypted PDF into a private staging file."""
    try:
        pdf = pikepdf.open(source, password=password)
    except pikepdf.PasswordError:
        raise pikepdf.PasswordError from None
    except Exception:
        raise ValueError from None
    with pdf:
        if not pdf.is_encrypted:
            raise PdfNotEncryptedError
        pdf.save(output)
        output.flush()
        os.fsync(output.fileno())


def _match(source: str, target: str, working: str | None, deadline: float, candidates: list[str]) -> int:
    for index, candidate in enumerate(candidates):
        if time.monotonic() >= deadline:
            raise TimeoutError
        try:
            with pikepdf.open(source, password=candidate) as pdf:
                if not pdf.is_encrypted:
                    raise PdfNotEncryptedError
        except pikepdf.PasswordError:
            continue
        if time.monotonic() >= deadline:
            raise TimeoutError
        # A check never rewrites the PDF. Save only the first verified match.
        with open(target, "xb") as output:
            save_unlocked(source, candidate, output)
        # OCR may mutate its working file. It must not share the archive inode.
        if working is not None:
            shutil.copyfile(target, working)
        return index
    return -1


if __name__ == "__main__":
    try:
        # Both published files stay private after leaving the staging directories.
        os.umask(0o077)
        print(_match(*json.load(sys.stdin.buffer)))
    except PdfNotEncryptedError:
        sys.exit(2)
    except TimeoutError:
        sys.exit(3)
    except Exception:
        # Child failures must never print parser diagnostics or credentials.
        sys.exit(1)
