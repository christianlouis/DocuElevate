"""Keep a photo, an Office file or a mail text as it was sent, next to the PDF made from it (#2107).

Documents that come with a mail or a bulk upload have the sent file as their original already. An upload, a watch
folder, a scan app and the intake API convert first, so there the original is the PDF and ``files.sent_file_path`` names
the file as it was sent. It gets a time stamp of its own and goes with the document when that is deleted for good.
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path

from app.models import FileRecord
from app.utils.document_versions import stored_file
from app.utils.file_operations import hash_file
from app.utils.filename_utils import sanitize_filename

logger = logging.getLogger(__name__)


def keep(record: FileRecord, staged: str, original: str, expected: str | None) -> Path | None:
    """Keep *staged* beside *original* and name it in *record*. The caller commits, then removes the returned file."""
    source = stored_file(staged)
    if source is None or (expected and hash_file(source) != expected):
        logger.warning("The file as it was sent for document %s is not there any more", record.id)
        return None
    target = Path(original).with_suffix(f".sent{source.suffix.lower()}")
    try:
        os.link(source, target)
    except OSError:  # some network volumes have no hard links
        shutil.copy2(source, target)
    record.sent_file_path = str(target)
    return source


def name_of(record: FileRecord) -> str:
    """What the file was called when it was sent. The document carries the name with ``.pdf``."""
    stem = Path(sanitize_filename(record.original_filename or "document")).stem
    return stem + Path(str(record.sent_file_path or "")).suffix.lower()
