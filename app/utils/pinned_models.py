"""Model files from fixed Hugging Face revisions, checked against pinned checksums.

Used by the local embedding model and the local text recognition. Files are
fetched once into the data volume; a file with the wrong checksum is never
loaded. Without internet access the same files can be put there by hand.
"""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

_DOWNLOAD_TIMEOUT = (10, 120)
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class ModelFile:
    """One file of a pinned model with its expected checksum."""

    path: str
    sha256: str
    size: int


class PinnedModelError(RuntimeError):
    """A model file cannot be downloaded or fails its checksum."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _file_ok(path: Path, expected: ModelFile) -> bool:
    return path.is_file() and path.stat().st_size == expected.size and _sha256(path) == expected.sha256


def _download(repo: str, revision: str, item: ModelFile, target: Path) -> None:
    url = f"https://huggingface.co/{repo}/resolve/{revision}/{item.path}"
    partial = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    written = 0
    logger.info("Downloading model file %s of %s (%d bytes)", item.path, repo, item.size)
    try:
        with requests.get(url, stream=True, timeout=_DOWNLOAD_TIMEOUT) as response:
            if response.status_code != 200:
                raise PinnedModelError(f"Model download of {item.path} returned HTTP {response.status_code}")
            with partial.open("wb") as handle:
                for block in response.iter_content(_CHUNK):
                    written += len(block)
                    if written > item.size:
                        break
                    digest.update(block)
                    handle.write(block)
    except requests.RequestException as exc:
        raise PinnedModelError(f"Model download of {item.path} failed: {type(exc).__name__}") from exc
    if written != item.size or digest.hexdigest() != item.sha256:
        partial.unlink(missing_ok=True)
        raise PinnedModelError(f"Checksum mismatch for downloaded model file {item.path}")
    os.replace(partial, target)


def fetch_pinned_files(repo: str, revision: str, files: tuple[ModelFile, ...], directory: Path) -> Path:
    """Make sure every file is present in ``directory`` and verified; download what is missing.

    A file lock keeps parallel workers from downloading the same file twice.

    Returns:
        ``directory``.

    Raises:
        PinnedModelError: When a file cannot be downloaded or fails its checksum.
    """
    if all(_file_ok(directory / Path(item.path).name, item) for item in files):
        return directory  # also works when the files are part of a read-only image
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            for item in files:
                target = directory / Path(item.path).name
                if _file_ok(target, item):
                    continue
                if target.exists():
                    logger.warning("Model file %s failed verification; fetching again", target.name)
                    target.unlink()
                _download(repo, revision, item, target)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    return directory
