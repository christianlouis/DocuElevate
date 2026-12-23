"""Local CPU embeddings (#1711): model files, no network, signatures and re-embedding."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord
from app.utils import local_embeddings, pinned_models, similarity

WORDS = ["rechnung", "strom", "stadtwerke", "kuendigung", "vertrag", "versicherung", "passage", "query"]


def _tokenizer_json() -> bytes:
    from tokenizers import Tokenizer, models, normalizers, pre_tokenizers

    vocab = {"[UNK]": 0, "<pad>": 1}
    vocab.update({word: index + 2 for index, word in enumerate(WORDS)})
    tokenizer = Tokenizer(models.WordLevel(vocab=vocab, unk_token="[UNK]"))
    tokenizer.normalizer = normalizers.Lowercase()
    tokenizer.pre_tokenizer = pre_tokenizers.Whitespace()
    return tokenizer.to_str().encode("utf-8")


class _FakeSession:
    """Stands in for onnxruntime.InferenceSession: hidden state = one-hot of the token id."""

    def __init__(self, path: str, options: object, providers: list[str]) -> None:
        assert Path(path).is_file()
        assert providers == ["CPUExecutionProvider"]

    def get_inputs(self) -> list[types.SimpleNamespace]:
        return [types.SimpleNamespace(name=n) for n in ("input_ids", "attention_mask", "token_type_ids")]

    def run(self, _outputs: object, feed: dict) -> list:
        import numpy as np

        ids = feed["input_ids"]
        assert set(feed) == {"input_ids", "attention_mask", "token_type_ids"}
        hidden = np.zeros((*ids.shape, len(WORDS) + 2), dtype=np.float32)
        for row in range(ids.shape[0]):
            for col in range(ids.shape[1]):
                hidden[row, col, ids[row, col]] = 1.0
        return [hidden]


@pytest.fixture
def fake_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """A tiny pinned model: real tokenizer file, fake ONNX runtime, real checksums."""
    files = {"model_quantized.onnx": b"fake-onnx-model", "tokenizer.json": _tokenizer_json()}
    spec = local_embeddings.LocalModelSpec(
        name="multilingual-e5-small",
        repo="example/fake",
        revision="0123456789abcdef0123",
        onnx_file=local_embeddings.ModelFile(
            "onnx/model_quantized.onnx",
            hashlib.sha256(files["model_quantized.onnx"]).hexdigest(),
            len(files["model_quantized.onnx"]),
        ),
        tokenizer_file=local_embeddings.ModelFile(
            "tokenizer.json", hashlib.sha256(files["tokenizer.json"]).hexdigest(), len(files["tokenizer.json"])
        ),
        dimensions=len(WORDS) + 2,
        max_tokens=16,
        pad_id=1,
        pad_token="<pad>",
        query_prefix="query: ",
        document_prefix="passage: ",
    )
    monkeypatch.setitem(local_embeddings.PINNED_MODELS, "multilingual-e5-small", spec)
    monkeypatch.setattr(settings, "local_embedding_dir", str(tmp_path / "models"))
    monkeypatch.setattr(settings, "embedding_provider", "local")
    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.SessionOptions = types.SimpleNamespace  # type: ignore[attr-defined]
    fake_ort.InferenceSession = _FakeSession  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    local_embeddings.reset_for_tests()
    yield files
    local_embeddings.reset_for_tests()


def _place(files: dict[str, bytes]) -> Path:
    directory = local_embeddings.model_dir()
    directory.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (directory / name).write_bytes(data)
    return directory


class _Response:
    def __init__(self, data: bytes, status: int = 200) -> None:
        self.data = data
        self.status_code = status

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def iter_content(self, size: int):
        for start in range(0, len(self.data), 4):
            yield self.data[start : start + 4]


def test_model_is_downloaded_once_from_the_pinned_revision_and_verified(fake_model):
    urls: list[str] = []

    def fake_get(url: str, **kwargs):
        urls.append(url)
        name = url.rsplit("/", 1)[-1]
        return _Response(fake_model[name])

    with patch.object(pinned_models.requests, "get", side_effect=fake_get):
        directory = local_embeddings.ensure_model_files()
        local_embeddings.ensure_model_files()  # second call: files verified, nothing fetched

    assert len(urls) == 2
    assert all("/resolve/0123456789abcdef0123/" in url for url in urls)
    assert sorted(p.name for p in directory.iterdir() if not p.name.startswith(".")) == sorted(fake_model)


def test_tampered_download_is_rejected_and_not_kept(fake_model):
    def fake_get(url: str, **kwargs):
        name = url.rsplit("/", 1)[-1]
        data = fake_model[name]
        return _Response(data[:-1] + b"X")

    with patch.object(pinned_models.requests, "get", side_effect=fake_get):
        with pytest.raises(local_embeddings.LocalEmbeddingError, match="Checksum"):
            local_embeddings.ensure_model_files()
    directory = local_embeddings.model_dir()
    assert not [p for p in directory.iterdir() if p.name.endswith((".onnx", ".json", ".part"))]


def test_a_corrupted_file_on_disk_is_fetched_again(fake_model):
    directory = _place(fake_model)
    (directory / "tokenizer.json").write_bytes(b"broken")
    with patch.object(pinned_models.requests, "get", return_value=_Response(fake_model["tokenizer.json"])) as get:
        local_embeddings.ensure_model_files()
    get.assert_called_once()
    assert (directory / "tokenizer.json").read_bytes() == fake_model["tokenizer.json"]


def test_local_embeddings_make_no_network_call(fake_model):
    _place(fake_model)

    def no_network(*args, **kwargs):
        raise AssertionError("local embeddings must not open a network connection")

    with (
        patch.object(socket.socket, "connect", no_network),
        patch.object(pinned_models.requests, "get", no_network),
        patch.object(similarity, "_get_embedding_client", no_network),
        patch("app.utils.ai_consent.ensure_ai_allowed", no_network),
    ):
        vectors = similarity.generate_embeddings(["Rechnung Strom Stadtwerke", "Kuendigung Vertrag"])
        single = similarity.generate_embedding("Rechnung Strom", purpose="query")

    assert len(vectors) == 2 and len(single) == len(WORDS) + 2
    for vector in [*vectors, single]:
        assert abs(sum(v * v for v in vector) - 1.0) < 1e-5


def test_document_and_query_prefixes_are_applied(fake_model):
    _place(fake_model)
    embedder = local_embeddings.get_embedder()
    passage = embedder.embed(["strom"], "document")[0]
    query = embedder.embed(["strom"], "query")[0]
    passage_id = WORDS.index("passage") + 2
    query_id = WORDS.index("query") + 2
    assert passage[passage_id] > 0 and passage[query_id] == 0
    assert query[query_id] > 0 and query[passage_id] == 0


def test_similar_texts_score_higher_than_unrelated_ones(fake_model):
    _place(fake_model)
    a, b, c = similarity.generate_embeddings(
        ["Rechnung Strom Stadtwerke", "Stadtwerke Rechnung Strom Strom", "Kuendigung Versicherung Vertrag"]
    )
    assert similarity.cosine_similarity(a, b) > similarity.cosine_similarity(a, c)


def test_missing_onnxruntime_gives_a_clear_error(fake_model, monkeypatch):
    _place(fake_model)
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    with pytest.raises(local_embeddings.LocalEmbeddingError, match="requirements-local-ai.txt"):
        local_embeddings.get_embedder()


def test_signature_and_threshold_follow_the_provider(monkeypatch):
    monkeypatch.setattr(settings, "embedding_provider", "api")
    monkeypatch.setattr(settings, "embedding_model", "text-embedding-3-small")
    assert similarity.embedding_signature() == "api:text-embedding-3-small"
    assert similarity.signature_is_current(None)
    assert similarity.effective_near_duplicate_threshold() == settings.near_duplicate_threshold

    monkeypatch.setattr(settings, "embedding_provider", "local")
    assert similarity.embedding_signature().startswith("local:multilingual-e5-small@")
    assert not similarity.signature_is_current(None)
    assert not similarity.signature_is_current("api:text-embedding-3-small")
    assert similarity.effective_near_duplicate_threshold() == settings.local_near_duplicate_threshold


def _file(db: Session, name: str, **values) -> FileRecord:
    record = FileRecord(
        filehash=f"hash-{name}",
        local_filename=f"/tmp/{name}.pdf",
        file_size=10,
        original_filename=f"{name}.pdf",
        ocr_text="Rechnung Strom Stadtwerke",
        **values,
    )
    db.add(record)
    db.commit()
    return record


def _backfill(db_session: Session) -> list[int]:
    from app.tasks.compute_embedding import backfill_missing_embeddings

    with (
        patch("app.tasks.compute_embedding.SessionLocal") as session_local,
        patch("app.tasks.compute_embedding.compute_document_embedding.delay") as delay,
    ):
        session_local.return_value.__enter__ = lambda self: db_session
        session_local.return_value.__exit__ = lambda self, *args: None
        backfill_missing_embeddings()
    return [call.args[0] for call in delay.call_args_list]


def test_switching_provider_re_embeds_in_background_batches(fake_model, db_session: Session, monkeypatch):
    _place(fake_model)
    monkeypatch.setattr(settings, "embedding_backfill_batch_size", 2)
    old = [_file(db_session, f"old{i}", embedding=json.dumps([0.1, 0.2])) for i in range(3)]
    old[2].embedding_model = "api:text-embedding-3-small"
    db_session.commit()

    # Local: every API vector (recorded or legacy NULL) is stale; one bounded batch per run.
    first = _backfill(db_session)
    assert first == [old[0].id, old[1].id]

    for record in old[:2]:
        assert similarity.compute_and_store_embedding(db_session, record) is not None
        assert record.embedding_model == similarity.embedding_signature()

    # The next run resumes with what is left.
    assert _backfill(db_session) == [old[2].id]
    similarity.compute_and_store_embedding(db_session, old[2])
    assert _backfill(db_session) == []

    # Back to the API: the local vectors are stale again.
    monkeypatch.setattr(settings, "embedding_provider", "api")
    with patch("app.tasks.compute_embedding.is_ai_provider_configured", return_value=True):
        assert sorted(_backfill(db_session)) == [old[0].id, old[1].id]


def test_backfill_does_not_need_an_ai_provider_for_local(fake_model, db_session: Session):
    record = _file(db_session, "fresh")
    with patch("app.tasks.compute_embedding.is_ai_provider_configured", return_value=False):
        assert _backfill(db_session) == [record.id]


def test_similarity_only_compares_vectors_of_the_same_model(fake_model, db_session: Session):
    _place(fake_model)
    target = _file(db_session, "target")
    same = _file(db_session, "same")
    other = _file(db_session, "other", embedding=json.dumps([1.0] * (len(WORDS) + 2)), embedding_model="api:x")
    similarity.compute_and_store_embedding(db_session, target)
    similarity.compute_and_store_embedding(db_session, same)

    found = similarity.find_similar_documents(db_session, target.id, limit=5, threshold=0.0)
    assert [row["file_id"] for row in found] == [same.id]
    assert other.id not in [row["file_id"] for row in found]


def test_vector_index_uses_its_own_collection_and_small_chunks(fake_model, monkeypatch):
    from app.utils import vector_index

    monkeypatch.setattr(settings, "vector_index_collection", "docs")
    assert vector_index.collection_name() == "docs__local_multilingual_e5_small"
    chunks = vector_index.chunk_text("wort " * 2000)
    assert max(chunk.token_end - chunk.token_start for chunk in chunks) <= vector_index.LOCAL_CHUNK_TOKENS
    monkeypatch.setattr(settings, "embedding_provider", "api")
    assert vector_index.collection_name() == "docs"


@pytest.mark.skipif(
    not os.environ.get("LOCAL_EMBEDDING_TEST_DIR"),
    reason="set LOCAL_EMBEDDING_TEST_DIR to run against the real model (downloads about 135 MB once)",
)
def test_real_model_separates_near_duplicates_from_unrelated_documents(monkeypatch):  # pragma: no cover
    """Runs against the real pinned model, with its real checksums."""
    pytest.importorskip("onnxruntime")
    monkeypatch.setattr(settings, "embedding_provider", "local")
    monkeypatch.setattr(settings, "local_embedding_dir", os.environ["LOCAL_EMBEDDING_TEST_DIR"])
    local_embeddings.reset_for_tests()
    invoice = (
        "Stadtwerke München GmbH Rechnung Nr. 2026-118234 Abrechnungszeitraum 01.01.2026 bis 31.12.2026 "
        "Stromverbrauch 3.412 kWh Gesamtbetrag 1.246,63 EUR fällig am 15.01.2027"
    )
    scanned_again = invoice.replace("ü", "u").replace("Rechnung", "Rechnunq").replace("Gesamtbetrag", "Gesamt betrag")
    unrelated = "Allianz Hausratversicherung: zum 01.01.2027 passen wir den Beitrag an, neuer Jahresbeitrag 184,20 EUR."
    a, b, c = similarity.generate_embeddings([invoice, scanned_again, unrelated])
    threshold = similarity.effective_near_duplicate_threshold()
    assert similarity.cosine_similarity(a, b) >= threshold
    assert similarity.cosine_similarity(a, c) < threshold
