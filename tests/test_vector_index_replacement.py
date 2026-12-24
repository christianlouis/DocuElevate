"""Replacing the indexed chunks of a document: complete or not at all, also with overlapping jobs (#1053, #1079).

Runs against an in-memory stand-in. Set ``VECTOR_TEST_QDRANT_URL`` to run the same tests against a real Qdrant.
"""

import os
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest

from app.config import settings
from app.models import FileRecord
from app.utils.vector_index import IndexSource, QdrantVectorIndex, TextChunk, VectorIndexError, upsert_batch_size
from tests.fake_qdrant import FakeQdrant

_OWNER = "owner@example.com"


def _source(text: str, *, owner_id: str | None = _OWNER, file_id: int = 7) -> IndexSource:
    return IndexSource(
        id=file_id,
        owner_id=owner_id,
        tenant_id="tenant",
        tribe_id="tribe",
        is_private=False,
        filehash="hash",
        original_filename="letter.pdf",
        document_title="Letter",
        mime_type="application/pdf",
        created_at=None,
        ocr_text=text,
    )


def _chunks(text: str, **_kwargs: Any) -> list[TextChunk]:
    """One chunk per word."""
    return [TextChunk(number, word, number, number + 1) for number, word in enumerate(text.split())]


@pytest.fixture(autouse=True)
def qdrant() -> Iterator[None]:
    with (
        patch.object(settings, "vector_index_enabled", True),
        patch.object(settings, "vector_index_collection", f"test_{uuid4().hex}"),
        patch.object(settings, "vector_upsert_batch_size", 2),
        patch("app.utils.vector_index.chunk_text", side_effect=_chunks),
        patch("app.utils.vector_index.generate_embeddings", side_effect=lambda texts, **_: [[1.0, 0.0]] * len(texts)),
    ):
        url = os.environ.get("VECTOR_TEST_QDRANT_URL")
        if url:
            with patch.object(settings, "vector_index_url", url):
                yield
                QdrantVectorIndex()._request(
                    "DELETE", f"/collections/{settings.vector_index_collection}", expected=(200, 404)
                )
        else:
            with patch.object(QdrantVectorIndex, "_request", side_effect=FakeQdrant().request):
                yield


def _found(owner_id: str | None = None) -> list[str]:
    hits = QdrantVectorIndex().search("question", limit=50, owner_id=owner_id)
    return sorted(hit["payload"]["text"] for hit in hits)


def _stored() -> int:
    return QdrantVectorIndex()._count({})


def _interrupt(when: Callable[[str, str, int], bool], action: Callable[[], None]) -> Any:
    """Run *action* once, right before the first request for which *when(method, path, number)* is true."""
    original = QdrantVectorIndex._request
    state = SimpleNamespace(count=0, done=False)

    def request(self: QdrantVectorIndex, method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        if not state.done and method == "PUT" and "/points" in path:
            state.count += 1
        if not state.done and when(method, path, state.count):
            state.done = True
            action()
        call = original if os.environ.get("VECTOR_TEST_QDRANT_URL") else None
        return call(self, method, path, *args, **kwargs) if call else original(method, path, *args, **kwargs)

    return patch.object(QdrantVectorIndex, "_request", request)


def _second_batch(method: str, path: str, number: int) -> bool:
    return method == "PUT" and "/points" in path and number == 2


def _publication(_method: str, path: str, _number: int) -> bool:
    return "/points/payload" in path


def _fail() -> None:
    raise VectorIndexError("Qdrant is unavailable")


@pytest.mark.unit
def test_replacement_leaves_only_the_new_chunks():
    index = QdrantVectorIndex()
    assert index.index_document(_source("old1 old2 old3")) == 3
    assert index.index_document(_source("new1 new2 new3 new4 new5")) == 5
    assert _found() == ["new1", "new2", "new3", "new4", "new5"]
    assert _stored() == 5


@pytest.mark.unit
@pytest.mark.parametrize("moment", [_second_batch, _publication])
def test_failed_replacement_shows_only_the_old_index(moment):
    index = QdrantVectorIndex()
    index.index_document(_source("old1 old2 old3"))
    with _interrupt(moment, _fail), pytest.raises(VectorIndexError, match="unavailable"):
        index.index_document(_source("new1 new2 new3"))
    assert _found() == ["old1", "old2", "old3"]
    assert _stored() == 3


@pytest.mark.unit
def test_failed_repeat_of_the_same_text_keeps_the_index():
    index = QdrantVectorIndex()
    index.index_document(_source("same1 same2 same3"))
    with _interrupt(_second_batch, _fail), pytest.raises(VectorIndexError):
        index.index_document(_source("same1 same2 same3"))
    assert _found() == ["same1", "same2", "same3"]


@pytest.mark.unit
def test_chunks_of_a_killed_job_stay_hidden_and_are_removed_later():
    index = QdrantVectorIndex()
    index.index_document(_source("old1 old2"))
    with (
        patch.object(QdrantVectorIndex, "_discard_run"),
        _interrupt(_second_batch, _fail),
        pytest.raises(VectorIndexError),
    ):
        index.index_document(_source("new1 new2 new3"))
    assert _stored() == 4
    assert _found() == ["old1", "old2"]
    index.index_document(_source("new1 new2 new3"))
    assert _found() == ["new1", "new2", "new3"]
    assert _stored() == 3


@pytest.mark.unit
@pytest.mark.parametrize("moment", [_second_batch, _publication])
def test_overlapping_jobs_end_with_the_one_that_started_last(moment):
    index = QdrantVectorIndex()
    index.index_document(_source("old1 old2"), started_at=1.0)

    def later_job() -> None:
        index.index_document(_source("late1 late2 late3"), started_at=3.0)

    try:
        with _interrupt(moment, later_job):
            index.index_document(_source("early1 early2 early3"), started_at=2.0)
    except VectorIndexError:
        # The later job removed the hidden chunks of the earlier one; its retry then steps back.
        index.index_document(_source("early1 early2 early3"), started_at=2.0)
    assert _found() == ["late1", "late2", "late3"]
    assert _stored() == 3


@pytest.mark.unit
def test_earlier_job_does_not_touch_a_later_one_that_is_still_writing():
    index = QdrantVectorIndex()

    def earlier_job() -> None:
        index.index_document(_source("early1 early2 early3"), started_at=1.0)
        assert _found() == ["early1", "early2", "early3"]

    with _interrupt(_second_batch, earlier_job):
        index.index_document(_source("late1 late2 late3"), started_at=2.0)
    assert _found() == ["late1", "late2", "late3"]
    assert _stored() == 3


@pytest.mark.unit
def test_deletion_during_indexing_never_leaves_a_part():
    index = QdrantVectorIndex()

    def delete() -> None:
        index.delete_documents([7], owner_id=_OWNER)

    with _interrupt(_second_batch, delete), pytest.raises(VectorIndexError, match="Only 1 of 3"):
        index.index_document(_source("new1 new2 new3"))
    assert _stored() == 0


@pytest.mark.unit
def test_points_without_a_marker_stay_searchable_and_are_replaced():
    index = QdrantVectorIndex()
    index.ensure_collection(2)
    payload = {"document_id": 7, "owner_id": _OWNER, "text": "legacy", "index_version": "v"}
    index._request(
        "PUT",
        f"/collections/{index.collection}/points?wait=true",
        {"points": [{"id": str(uuid4()), "vector": [1.0, 0.0], "payload": payload}]},
        expected=(200, 201),
    )
    assert _found() == ["legacy"]
    assert _found(owner_id=_OWNER) == ["legacy"]
    index.index_document(_source("new1"))
    assert _found(owner_id=_OWNER) == ["new1"]
    assert _stored() == 1


@pytest.mark.unit
def test_other_documents_are_left_alone():
    index = QdrantVectorIndex()
    index.index_document(_source("other", file_id=8))
    index.index_document(_source("mine"))
    index.index_document(_source("  "))
    assert _found() == ["other"]


@pytest.mark.unit
@pytest.mark.parametrize(("stored", "used"), [(0, 1), (-5, 1), (3, 3), (100000, 1000)])
def test_live_batch_size_is_always_usable(stored, used):
    with patch.object(settings, "vector_upsert_batch_size", stored):
        assert upsert_batch_size() == used
        QdrantVectorIndex().index_document(_source("one two three"))
    assert _found() == ["one", "three", "two"]


@pytest.mark.unit
@pytest.mark.parametrize("value", ["0", "-1", "1001", "many"])
def test_settings_page_rejects_unusable_batch_sizes(value):
    from app.utils.settings_service import validate_setting_value

    assert validate_setting_value("vector_upsert_batch_size", value)[0] is False
    assert validate_setting_value("vector_upsert_batch_size", "100") == (True, None)


# ---------------------------------------------------------------------------
# The task around it
# ---------------------------------------------------------------------------


@pytest.fixture()
def document(db_session) -> Iterator[FileRecord]:
    """A stored document. Task sessions are real and separate, so an open one can be noticed."""
    from sqlalchemy.orm import sessionmaker

    record = FileRecord(
        filehash="hash",
        original_filename="letter.pdf",
        local_filename="/tmp/letter.pdf",
        file_size=1,
        owner_id=_OWNER,
        ocr_text="old1 old2",
    )
    db_session.add(record)
    db_session.commit()
    with patch("app.tasks.vector_index.SessionLocal", sessionmaker(bind=db_session.get_bind())):
        yield record


def _run(file_id: int) -> dict[str, Any]:
    from app.tasks.vector_index import index_document_vectors

    return index_document_vectors.run(file_id)


@pytest.mark.integration
def test_cleared_text_removes_the_old_chunks(db_session, document):
    assert _run(document.id)["chunks_indexed"] == 2
    document.ocr_text = ""
    db_session.commit()
    assert _run(document.id)["status"] == "skipped"
    assert _found() == []


@pytest.mark.integration
@pytest.mark.parametrize("change", ["deleted", "owner", "emptied"])
def test_document_that_changed_meanwhile_is_not_left_in_the_index(db_session, document, change):
    file_id = document.id

    def happen() -> None:
        if change == "deleted":
            db_session.delete(document)
        elif change == "owner":
            document.owner_id = "somebody@example.com"
        else:
            document.ocr_text = None
        db_session.commit()

    with _interrupt(_publication, happen):
        result = _run(file_id)
    assert result["status"] == "skipped"
    assert _stored() == 0


@pytest.mark.integration
def test_document_that_became_private_meanwhile_is_private_in_the_index(db_session, document):
    def hide() -> None:
        document.is_private = True
        db_session.commit()

    with _interrupt(_publication, hide):
        assert _run(document.id)["status"] == "success"
    assert QdrantVectorIndex().search("q", limit=5)[0]["payload"]["is_private"] is True


@pytest.mark.integration
def test_no_session_is_open_during_network_calls(document):
    from app.tasks import vector_index as tasks

    open_sessions: set[int] = set()
    factory = tasks.SessionLocal

    def tracked() -> Any:
        session = factory()
        close = session.close
        open_sessions.add(id(session))

        def closing() -> None:
            open_sessions.discard(id(session))
            close()

        session.close = closing
        return session

    def embed(texts: list[str], **_kwargs: Any) -> list[list[float]]:
        assert not open_sessions
        return [[1.0, 0.0]] * len(texts)

    with (
        patch.object(tasks, "SessionLocal", tracked),
        patch("app.utils.vector_index.generate_embeddings", side_effect=embed) as embedding,
    ):
        assert _run(document.id)["status"] == "success"
    embedding.assert_called_once()


@pytest.mark.unit
def test_reindex_is_queued_page_by_page():
    from app.tasks import vector_index as tasks

    with (
        patch.object(tasks, "REINDEX_PAGE_SIZE", 2),
        patch.object(tasks.index_document_vectors, "apply_async") as index,
        patch.object(tasks.queue_vector_reindex, "apply_async") as again,
    ):
        assert tasks.queue_vector_reindex.run([1, 2, 3]) == {"status": "success", "queued": 2, "remaining": 1}
        assert [call.kwargs for call in index.call_args_list] == [
            {"args": [1], "priority": 9},
            {"args": [2], "priority": 9},
        ]
        again.assert_called_once_with(args=[[3]], countdown=tasks.REINDEX_PAGE_DELAY_SECONDS)
        again.reset_mock()
        tasks.queue_vector_reindex.run([3])
        again.assert_not_called()


@pytest.mark.integration
def test_reindex_request_starts_one_background_task(client, db_session):
    for number, text in enumerate(["one", "two", None]):
        db_session.add(
            FileRecord(
                filehash=f"h{number}",
                original_filename="a.pdf",
                local_filename="/tmp/a.pdf",
                file_size=1,
                ocr_text=text,
            )
        )
    db_session.commit()
    ids = [row[0] for row in db_session.query(FileRecord.id).filter(FileRecord.ocr_text.isnot(None)).order_by("id")]
    with (
        patch("app.tasks.vector_index.queue_vector_reindex.delay") as background,
        patch("app.tasks.vector_index.index_document_vectors.delay") as direct,
    ):
        response = client.post("/api/knowledge/reindex")
        assert response.json() == {"status": "queued", "documents_queued": 2}
        background.assert_called_once_with(ids)
        client.post("/api/knowledge/reindex?limit=1")
        background.assert_called_with(ids[:1])
    direct.assert_not_called()
