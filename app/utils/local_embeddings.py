"""Local CPU embeddings with a small pinned ONNX model.

With ``EMBEDDING_PROVIDER=local`` document text is embedded on this machine
instead of being sent to an embedding API. The model files are downloaded
once from a fixed Hugging Face revision into the data volume and checked
against pinned SHA-256 sums before they are loaded. Operators without
internet access can put the same files into the model directory by hand.

``onnxruntime`` is an optional dependency (``requirements-local-ai.txt``,
included in the lite image). The tokenizer comes from ``tokenizers``, which
is already installed with LiteLLM.
"""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import requests

from app.config import settings

logger = logging.getLogger(__name__)

Purpose = Literal["document", "query"]

_DOWNLOAD_TIMEOUT = (10, 120)
_CHUNK = 1024 * 1024
# Inputs are cut by characters first so a huge OCR text is never tokenised in
# full; 512 tokens of European text are well below this many characters.
_MAX_INPUT_CHARS = 6000
# Small batches keep the activation memory low on 4 GB machines (about +100 MB at 4 x 450 tokens).
_BATCH = 4


@dataclass(frozen=True)
class ModelFile:
    """One file of a pinned model with its expected checksum."""

    path: str
    sha256: str
    size: int


@dataclass(frozen=True)
class LocalModelSpec:
    """A local embedding model pinned to one repository revision."""

    name: str
    repo: str
    revision: str
    onnx_file: ModelFile
    tokenizer_file: ModelFile
    dimensions: int
    max_tokens: int
    pad_id: int
    pad_token: str
    query_prefix: str = ""
    document_prefix: str = ""
    licence: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def files(self) -> tuple[ModelFile, ...]:
        """Return every file the model needs."""
        return (self.onnx_file, self.tokenizer_file)


# Dynamic int8 quantisation runs on any x86-64 or arm64 CPU (no AVX-512 needed).
PINNED_MODELS: dict[str, LocalModelSpec] = {
    "multilingual-e5-small": LocalModelSpec(
        name="multilingual-e5-small",
        repo="Xenova/multilingual-e5-small",
        revision="761b726dd34fb83930e26aab4e9ac3899aa1fa78",
        onnx_file=ModelFile(
            "onnx/model_quantized.onnx",
            "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193",
            118308185,
        ),
        tokenizer_file=ModelFile(
            "tokenizer.json",
            "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
            17082730,
        ),
        dimensions=384,
        max_tokens=512,
        pad_id=1,
        pad_token="<pad>",
        query_prefix="query: ",
        document_prefix="passage: ",
        licence="MIT (intfloat/multilingual-e5-small)",
    ),
}


class LocalEmbeddingError(RuntimeError):
    """The local embedding model cannot be prepared or run."""


def current_spec() -> LocalModelSpec:
    """Return the pinned spec selected by ``LOCAL_EMBEDDING_MODEL``."""
    spec = PINNED_MODELS.get(settings.local_embedding_model)
    if spec is None:
        raise LocalEmbeddingError(f"Unknown local embedding model {settings.local_embedding_model!r}")
    return spec


def signature(spec: LocalModelSpec | None = None) -> str:
    """Return the identifier stored next to vectors made by this model."""
    spec = spec or current_spec()
    return f"local:{spec.name}@{spec.revision[:12]}"


def model_dir(spec: LocalModelSpec | None = None) -> Path:
    """Return the directory that holds the files of ``spec``."""
    spec = spec or current_spec()
    base = settings.local_embedding_dir or os.path.join(settings.workdir, "models", "embeddings")
    return Path(base) / spec.name / spec.revision[:12]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _file_ok(path: Path, expected: ModelFile) -> bool:
    return path.is_file() and path.stat().st_size == expected.size and _sha256(path) == expected.sha256


def _download(spec: LocalModelSpec, item: ModelFile, target: Path) -> None:
    url = f"https://huggingface.co/{spec.repo}/resolve/{spec.revision}/{item.path}"
    partial = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    written = 0
    logger.info("Downloading local embedding model file %s (%d bytes)", item.path, item.size)
    with requests.get(url, stream=True, timeout=_DOWNLOAD_TIMEOUT) as response:
        if response.status_code != 200:
            raise LocalEmbeddingError(f"Model download of {item.path} returned HTTP {response.status_code}")
        with partial.open("wb") as handle:
            for block in response.iter_content(_CHUNK):
                written += len(block)
                if written > item.size:
                    break
                digest.update(block)
                handle.write(block)
    if written != item.size or digest.hexdigest() != item.sha256:
        partial.unlink(missing_ok=True)
        raise LocalEmbeddingError(f"Checksum mismatch for downloaded model file {item.path}")
    os.replace(partial, target)


def ensure_model_files(spec: LocalModelSpec | None = None) -> Path:
    """Make sure every file of ``spec`` is present and verified; download what is missing.

    A file lock keeps parallel workers from downloading the same file twice.

    Returns:
        The model directory.

    Raises:
        LocalEmbeddingError: When a file cannot be downloaded or fails its checksum.
    """
    spec = spec or current_spec()
    directory = model_dir(spec)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            for item in spec.files:
                target = directory / Path(item.path).name
                if _file_ok(target, item):
                    continue
                if target.exists():
                    logger.warning("Local embedding model file %s failed verification; fetching again", target.name)
                    target.unlink()
                _download(spec, item, target)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    return directory


class LocalEmbedder:
    """Runs one pinned ONNX embedding model on the CPU."""

    def __init__(self, spec: LocalModelSpec, directory: Path) -> None:
        try:
            import onnxruntime as ort  # type: ignore[import-not-found,import-untyped,unused-ignore]
        except ImportError as exc:
            raise LocalEmbeddingError(
                "EMBEDDING_PROVIDER=local needs onnxruntime. Install requirements-local-ai.txt or use the lite image."
            ) from exc
        from tokenizers import Tokenizer

        self.spec = spec
        tokenizer = Tokenizer.from_file(str(directory / Path(spec.tokenizer_file.path).name))
        tokenizer.enable_truncation(max_length=spec.max_tokens)
        tokenizer.enable_padding(pad_id=spec.pad_id, pad_token=spec.pad_token)
        self.tokenizer = tokenizer

        options = ort.SessionOptions()
        if settings.local_embedding_threads:
            options.intra_op_num_threads = settings.local_embedding_threads
            options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(directory / Path(spec.onnx_file.path).name),
            options,
            providers=["CPUExecutionProvider"],
        )
        self.input_names = {item.name for item in self.session.get_inputs()}

    def embed(self, texts: list[str], purpose: Purpose = "document") -> list[list[float]]:
        """Return L2-normalised mean-pooled vectors in input order."""
        import numpy as np

        prefix = self.spec.query_prefix if purpose == "query" else self.spec.document_prefix
        vectors: list[list[float]] = []
        for start in range(0, len(texts), _BATCH):
            batch = [prefix + (text or "")[:_MAX_INPUT_CHARS] for text in texts[start : start + _BATCH]]
            encoded = self.tokenizer.encode_batch(batch)
            ids = np.array([item.ids for item in encoded], dtype=np.int64)
            mask = np.array([item.attention_mask for item in encoded], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self.input_names:
                feed["token_type_ids"] = np.zeros_like(ids)
            hidden = np.asarray(self.session.run(None, feed)[0], dtype=np.float32)
            weights = mask[..., None].astype(np.float32)
            pooled = (hidden * weights).sum(axis=1) / np.clip(weights.sum(axis=1), 1e-9, None)
            norms = np.linalg.norm(pooled, axis=1, keepdims=True)
            pooled = pooled / np.clip(norms, 1e-12, None)
            vectors.extend(row.tolist() for row in pooled)
        return vectors


_embedder: LocalEmbedder | None = None
_embedder_key: str | None = None
_embedder_lock = threading.Lock()


def get_embedder() -> LocalEmbedder:
    """Return the process-wide embedder, loading (and fetching) the model on first use."""
    global _embedder, _embedder_key
    spec = current_spec()
    key = f"{signature(spec)}:{model_dir(spec)}"
    with _embedder_lock:
        if _embedder is None or _embedder_key != key:
            directory = ensure_model_files(spec)
            _embedder = LocalEmbedder(spec, directory)
            _embedder_key = key
            logger.info("Loaded local embedding model %s", signature(spec))
        return _embedder


def embed_texts(texts: list[str], purpose: Purpose = "document") -> list[list[float]]:
    """Embed ``texts`` locally. No document text is sent anywhere."""
    if not texts:
        return []
    return get_embedder().embed(texts, purpose)


def reset_for_tests() -> None:
    """Drop the cached embedder (tests only)."""
    global _embedder, _embedder_key
    with _embedder_lock:
        _embedder = None
        _embedder_key = None
