"""Combined ranking of keyword search and search by meaning (#871).

Runs with small stand-ins. Set ``SEARCH_TEST_MEILI_URL`` and ``VECTOR_TEST_QDRANT_URL`` to run the same tests
against a real Meilisearch and a real Qdrant.
"""

import json
import math
import os
import re
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest

from app.config import settings
from app.models import FileRecord, UserProfile
from app.utils import hybrid_search
from app.utils.hybrid_search import DocumentFields, hybrid_rank, keyword_only_reason
from tests.fake_qdrant import FakeQdrant

# Words with the same meaning share a dimension.
_CONCEPTS = [
    {"car", "motor", "vehicle", "automobile"},
    {"insurance", "policy", "cover"},
    {"heating", "boiler", "radiator"},
    {"invoice", "bill"},
    {"dentist", "teeth"},
]


def _embed(text: str) -> list[float]:
    words = set(re.findall(r"[a-z]+", text.casefold()))
    vector = [float(len(words & concept) > 0) for concept in _CONCEPTS] + [0.1]
    length = math.sqrt(sum(value * value for value in vector))
    return [value / length for value in vector]


# ---------------------------------------------------------------------------
# The ranking on its own
# ---------------------------------------------------------------------------


def _order(*args: Any, **kwargs: Any) -> list[int]:
    return [entry.file_id for entry in hybrid_rank(*args, **kwargs)]


@pytest.mark.unit
def test_document_found_both_ways_comes_first():
    ranked = hybrid_rank("car", [(1, 0.9), (2, 0.8)], [(2, 0.95), (3, 0.7)])
    assert [entry.file_id for entry in ranked] == [2, 1, 3]
    assert ranked[0].components["keyword"] == {"rank": 2, "raw_score": 0.8, "points": round(0.55 * 61 / 62, 6)}
    assert set(ranked[0].components) == {"keyword", "semantic"}


@pytest.mark.unit
def test_semantic_weight_decides_between_the_two_searches():
    for weight, first in ((0.0, 1), (1.0, 2), (7.0, 2), (-3.0, 1)):
        with patch.object(settings, "hybrid_search_semantic_weight", weight):
            assert _order("car", [(1, 0.9)], [(2, 0.9)])[0] == first


@pytest.mark.unit
@pytest.mark.parametrize(
    ("query", "fields", "bonus"),
    [
        ("lease contract", DocumentFields(title="Lease contract flat 3"), {"title": 0.15}),
        ("Posteingang 0012", DocumentFields(filename="Posteingang_0012.pdf"), {"title": 0.15}),
        ("letter Stadtwerke", DocumentFields(sender="Stadtwerke Bonn"), {"sender": 0.05}),
        ("RE-2026-0012", DocumentFields(reference="RE 2026/0012"), {"reference": 0.2}),
        ("invoice 1.234,56", DocumentFields(amount="1,234.56 EUR"), {"amount": 0.2}),
        ("invoice 89 euro", DocumentFields(amount="89.00"), {"amount": 0.2}),
        ("invoice 1234", DocumentFields(amount="12.34"), {}),
        ("a of", DocumentFields(title="A of B"), {}),
    ],
)
def test_field_bonuses(query, fields, bonus):
    found = hybrid_search._field_bonuses(query, fields)
    assert found == pytest.approx(bonus)


@pytest.mark.unit
def test_amounts_are_read_in_both_notations():
    assert hybrid_search._cents("1.234,56") == hybrid_search._cents("1,234.56") == {123456}
    assert hybrid_search._cents("1.234 and 89, 7.5") == {123400, 8900, 750}
    assert hybrid_search._cents("... , .") == set()


@pytest.mark.security
def test_hostile_text_is_handled_quickly():
    started = time.monotonic()
    assert hybrid_search._cents("1" * 200_000 + "." + "1," * 100_000) == set()
    assert hybrid_search._has_quoted_phrase("„" * 200_000) is False
    assert time.monotonic() - started < 1


@pytest.mark.unit
def test_recency_is_off_by_default_and_prefers_newer_documents_when_on():
    now = datetime(2026, 12, 24, tzinfo=timezone.utc)
    fields = {1: DocumentFields(created_at=now - timedelta(days=3650)), 2: DocumentFields(created_at=now)}
    keyword = [(1, 0.9), (2, 0.9)]
    assert _order("car", keyword, [], fields, now=now) == [1, 2]
    with patch.object(settings, "hybrid_search_recency_weight", 0.1):
        assert _order("car", keyword, [], fields, now=now) == [2, 1]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("mode", "query", "sort_by", "ai", "reason"),
    [
        ("on_request", "car insurance", "relevance", True, None),
        ("off", "car insurance", "relevance", True, "disabled"),
        ("always", "car insurance", "created_at", True, "sorted"),
        ("always", 'the "motor policy" letter', "relevance", True, "quoted"),
        ("always", "der „Bescheid 2025“ vom Amt", "relevance", True, "quoted"),
        ("always", "the “motor policy” letter", "relevance", True, "quoted"),
        ("always", '15" monitor', "relevance", True, None),
        ("always", "car insurance", "relevance", False, "ai_disabled"),
    ],
)
def test_when_a_search_stays_a_keyword_search(mode, query, sort_by, ai, reason):
    with patch.object(settings, "hybrid_search_mode", mode):
        assert keyword_only_reason(query, sort_by, ai_enabled=ai) == reason


# ---------------------------------------------------------------------------
# Whole searches, one per kind of query
# ---------------------------------------------------------------------------

_DOCUMENTS: dict[str, dict[str, Any]] = {
    "motor": {"text": "Your motor policy starts in May.", "title": "Welcome", "absender": "Allianz"},
    "boiler": {"text": "The boiler was serviced.", "title": "Service report", "absender": "Heizung Meier"},
    "invoice": {
        "text": "Number RE-2026-0012. Please pay the bill of 1.234,56 EUR.",
        "title": "Invoice December",
        "absender": "Stadtwerke Bonn",
        "reference_number": "RE-2026-0012",
        "amount": "1234.56",
    },
    "invoice2": {
        "text": "Please pay the bill of 89,00 EUR. The invoice RE-2026-0012 of Stadtwerke was paid.",
        "title": "Invoice November",
        "absender": "Telekom",
        "amount": "89.00",
    },
    "lease": {"text": "The rent is due monthly.", "title": "Lease contract", "absender": "Landlord"},
}


class _FakeIndex:
    """Finds documents with any word of the query, those with most of them first."""

    def __init__(self) -> None:
        self.documents: dict[int, dict[str, Any]] = {}

    def search(self, query: str, params: dict[str, Any]) -> dict[str, Any]:
        words = set(re.findall(r"\w+", query.casefold()))
        hits = []
        for document in self.documents.values():
            if not all(self._passes(document, part) for part in params.get("filter", "").split(" AND ") if part):
                continue
            text = " ".join(str(document[key]) for key in ("document_title", "original_filename", "ocr_text", "sender"))
            share = len(words & set(re.findall(r"\w+", text.casefold()))) / len(words) if words else 1.0
            if share:
                hits.append({**document, "_rankingScore": share, "_formatted": dict(document)})
        hits.sort(key=lambda hit: -hit["_rankingScore"])
        offset = params.get("offset", 0)
        return {"hits": hits[offset : offset + params["limit"]], "estimatedTotalHits": len(hits)}

    @staticmethod
    def _passes(document: dict[str, Any], expression: str) -> bool:
        if match := re.fullmatch(r"file_id IN \[(.*)\]", expression):
            return document["file_id"] in {int(value) for value in match.group(1).split(",")}
        key, value = re.fullmatch(r'(\w+) = "(.*)"', expression).groups()
        return document[key] == value


@pytest.fixture()
def archive(db_session) -> Iterator[dict[str, int]]:
    """The documents above in the database and in both search indexes; returns their IDs by name."""
    from app.utils import meilisearch_client
    from app.utils.vector_index import QdrantVectorIndex

    meili, qdrant = os.environ.get("SEARCH_TEST_MEILI_URL"), os.environ.get("VECTOR_TEST_QDRANT_URL")
    name = f"test_{uuid4().hex}"
    ids: dict[str, int] = {}
    records = []
    for key, values in _DOCUMENTS.items():
        metadata = {name: value for name, value in values.items() if name != "text"}
        record = FileRecord(
            filehash=key,
            original_filename=f"{key}.pdf",
            local_filename=f"/tmp/{key}.pdf",
            file_size=1,
            document_title=values["title"],
            ocr_text=values["text"],
            ai_metadata=json.dumps(metadata),
        )
        db_session.add(record)
        db_session.commit()
        ids[key] = record.id
        records.append((record, metadata))

    index = _FakeIndex()
    fake = FakeQdrant(score=lambda query, vector: sum(a * b for a, b in zip(query, vector, strict=True)))
    patches = [
        patch.object(settings, "vector_index_enabled", True),
        patch.object(settings, "vector_index_collection", name),
        patch.object(settings, "meilisearch_index_name", name),
        patch("app.utils.vector_index.generate_embeddings", side_effect=lambda texts, **_: [_embed(t) for t in texts]),
        patch.object(settings, "vector_index_url", qdrant)
        if qdrant
        else patch.object(QdrantVectorIndex, "_request", side_effect=fake.request),
    ]
    if meili:
        patches += [patch.object(settings, "meilisearch_url", meili), patch.object(settings, "enable_search", True)]
    else:
        patches += [
            patch.object(meilisearch_client, "get_meilisearch_client", return_value=object()),
            patch.object(meilisearch_client, "_get_or_create_index", return_value=index),
        ]
    for item in patches:
        item.start()
    try:
        for record, metadata in records:
            QdrantVectorIndex().index_document(record)
            document = meilisearch_client._build_document(record, record.ocr_text, metadata)
            index.documents[record.id] = document
        if meili:
            meilisearch_client.index_documents([(record, record.ocr_text, metadata) for record, metadata in records])
            deadline = time.monotonic() + 15
            while len(meilisearch_client.search_ranked_ids("") or []) < len(records):
                assert time.monotonic() < deadline, "Meilisearch did not index the documents"
                time.sleep(0.1)
        yield ids
    finally:
        if qdrant:
            QdrantVectorIndex()._request("DELETE", f"/collections/{name}", expected=(200, 404))
        for item in reversed(patches):
            item.stop()


def _search(client: Any, query: str, **params: Any) -> dict[str, Any]:
    response = client.get("/api/search", params={"q": query, "mode": "hybrid", **params})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.integration
@pytest.mark.parametrize(
    ("kind", "query", "first"),
    [
        ("same meaning, other words", "car insurance", "motor"),
        ("question", "when was the heating serviced", "boiler"),
        ("title", "lease contract", "lease"),
        ("sender", "invoice Stadtwerke Bonn", "invoice"),
        ("reference number", "RE-2026-0012", "invoice"),
        ("amount", "invoice 89", "invoice2"),
        ("amount in English notation", "bill 1,234.56", "invoice"),
        ("file name", "boiler.pdf", "boiler"),
    ],
)
def test_first_result_for_each_kind_of_query(client, archive, kind, query, first):
    result = _search(client, query)
    assert result["mode"] == "hybrid"
    assert result["results"][0]["file_id"] == archive[first], kind


@pytest.mark.integration
def test_keyword_search_alone_misses_the_other_words(client, archive):
    assert _search(client, "car insurance", mode="keyword")["results"] == []
    hit = _search(client, "car insurance")["results"][0]
    assert hit["match_sources"] == ["semantic"]
    assert hit["original_filename"] == "motor.pdf"
    assert "ranking_score" not in hit


@pytest.mark.integration
def test_filters_also_apply_to_results_by_meaning(client, archive):
    assert _search(client, "car insurance", sender="Allianz")["total"] == 1
    assert _search(client, "car insurance", sender="Telekom")["results"] == []


@pytest.mark.integration
def test_pages_together_hold_every_result_once(client, archive):
    whole = _search(client, "invoice bill service", per_page=100)
    pages = [
        _search(client, "invoice bill service", per_page=1, page=number) for number in range(1, whole["total"] + 1)
    ]
    assert [page["results"][0]["file_id"] for page in pages] == [hit["file_id"] for hit in whole["results"]]
    assert {page["pages"] for page in pages} == {whole["total"]}


@pytest.mark.integration
def test_operator_decides_about_the_standard(client, archive):
    def mode(**params: Any) -> dict[str, Any]:
        return client.get("/api/search", params={"q": "car insurance", **params}).json()

    assert mode()["total"] == 0
    with patch.object(settings, "hybrid_search_mode", "always"):
        assert mode()["total"] == 1
        assert mode(mode="keyword")["total"] == 0
    with patch.object(settings, "hybrid_search_mode", "off"):
        assert mode(mode="hybrid")["keyword_only_reason"] == "disabled"


@pytest.mark.integration
def test_unavailable_ai_falls_back_to_keywords(client, archive):
    with patch("app.utils.vector_index.generate_embeddings", side_effect=RuntimeError("no provider")):
        result = _search(client, "lease contract")
    assert (result["mode"], result["keyword_only_reason"]) == ("keyword", "unavailable")
    assert result["results"][0]["file_id"] == archive["lease"]


@pytest.mark.integration
def test_stored_vectors_are_used_without_qdrant(client, db_session, archive):
    for record in db_session.query(FileRecord):
        record.embedding = json.dumps(_embed(record.ocr_text))
        record.embedding_model = "test"
    db_session.commit()
    with (
        patch.object(settings, "vector_index_enabled", False),
        patch("app.utils.hybrid_search.generate_embedding", side_effect=lambda text, **_: _embed(text)),
        patch("app.utils.hybrid_search.signature_matches_condition", return_value=FileRecord.id > 0),
    ):
        assert _search(client, "car insurance")["results"][0]["file_id"] == archive["motor"]


@pytest.mark.security
def test_only_administrators_see_the_parts_of_the_score(client, archive):
    with patch.object(settings, "auth_enabled", True):
        for admin, visible in ((None, False), ({"is_admin": True}, True)):
            with (
                patch("app.api.search.get_admin_user", return_value=admin),
                patch("app.auth.get_current_user", return_value={"id": "someone"}),
            ):
                hit = _search(client, "invoice", debug_ranking=True)["results"][0]
            assert ("ranking_components" in hit) is visible
    assert {"keyword", "semantic", "title"} <= set(hit["ranking_components"])


@pytest.mark.security
def test_other_peoples_documents_and_ai_objections_are_respected(client, db_session, archive):
    from app.utils.tribe_scope import ensure_document_scope

    for key, owner in (("motor", "alice"), ("invoice", "alice"), ("boiler", "bob"), ("lease", "bob")):
        record = db_session.get(FileRecord, archive[key])
        record.owner_id = owner
        record.tenant_id, record.tribe_id = ensure_document_scope(db_session, owner)
    db_session.commit()
    seen_everywhere = [(file_id, 0.9) for file_id in archive.values()]
    with (
        patch.object(settings, "multi_user_enabled", True),
        patch("app.api.search.get_current_owner_id", return_value="bob"),
        patch("app.utils.user_scope.get_current_owner_id", return_value="bob"),
        # Even an index that hands out everything must not widen the result.
        patch("app.utils.hybrid_search.semantic_candidates", return_value=seen_everywhere),
    ):
        found = {hit["file_id"] for hit in _search(client, "car insurance boiler invoice")["results"]}
        assert found == {archive["boiler"], archive["lease"]}

        db_session.add(UserProfile(user_id="bob", ai_processing_enabled=False))
        db_session.commit()
        assert _search(client, "boiler")["keyword_only_reason"] == "ai_disabled"
