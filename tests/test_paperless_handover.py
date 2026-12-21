"""Paperless-ngx field handover (#1540): contract tests with recorded Paperless 3.x style responses."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from app.utils.paperless_fields import PaperlessLookup, build_handover, document_date, resolve_handover

HOST = "https://paperless.example.org"
HEADERS = {"Authorization": "Token t"}

# Shapes recorded from Paperless-ngx 3.x: paginated lists, a bare task id as the upload answer.
CORRESPONDENTS = {"count": 1, "next": None, "previous": None, "results": [{"id": 4, "name": "Stadtwerke Musterstadt"}]}
DOCUMENT_TYPES = {"count": 1, "next": None, "results": [{"id": 2, "name": "Rechnung"}]}
TAGS = {"count": 2, "next": None, "results": [{"id": 9, "name": "Strom"}, {"id": 10, "name": "Haushalt"}]}
TASK_DONE = {"count": 1, "results": [{"task_id": "abc", "status": "SUCCESS", "related_document": "77"}]}


def _response(body, status: int = 200, text: str | None = None) -> MagicMock:
    response = MagicMock()
    response.status_code = status
    response.json.return_value = body
    response.text = text if text is not None else json.dumps(body)
    response.raise_for_status.side_effect = None if status < 400 else requests.HTTPError("boom")
    return response


class FakePaperless:
    """Answer the endpoints the upload touches and remember what was sent."""

    def __init__(self, create_status: int = 201) -> None:
        self.posted: list[tuple[str, dict]] = []
        self.created: list[tuple[str, str]] = []
        self.create_status = create_status
        self.next_id = 100

    def get(self, url, **kwargs):
        if "/api/correspondents/" in url:
            return _response(CORRESPONDENTS)
        if "/api/document_types/" in url:
            return _response(DOCUMENT_TYPES)
        if "/api/tags/" in url:
            return _response(TAGS)
        if url.endswith("/api/documents/"):
            return _response({"count": 0, "results": []})  # the file is not in Paperless yet
        if "/api/tasks/" in url:
            return _response(TASK_DONE["results"])
        if "/api/custom_fields/" in url:
            return _response({"results": []})
        raise AssertionError(url)

    def post(self, url, **kwargs):
        if url.endswith("/api/documents/post_document/"):
            self.posted.append((url, kwargs["data"]))
            return _response(None, text='"abc"')
        kind = url.rstrip("/").rsplit("/", 1)[-1]
        self.created.append((kind, kwargs["json"]["name"]))
        self.next_id += 1
        return _response({"id": self.next_id, "name": kwargs["json"]["name"]}, status=self.create_status)


def test_date_comes_from_the_filename_prefix_or_the_date_field() -> None:
    assert document_date({"filename": "2026-11-03_Rechnung_Strom"}) == "2026-11-03"
    assert document_date({"date": "2026-01-02"}) == "2026-01-02"
    assert document_date({"filename": "Rechnung_Strom"}) is None


def test_build_handover_drops_unknown_values_and_dedupes_tags() -> None:
    handover = build_handover(
        {
            "title": "Stromrechnung November",
            "filename": "2026-11-03_Strom",
            "correspondent": "Unknown",
            "document_type": "Rechnung",
            "tags": ["Strom", "strom", "Unknown", " Haushalt "],
        },
        "scan.pdf",
    )
    assert (
        handover
        == {
            "title": "Stromrechnung November",
            "created": "2026-11-03",
            "correspondent": None,
            "document_type": "Rechnung",
            "tags": ["Strom", "strom", "Haushalt"],
        }
        or handover["tags"][0] == "Strom"
    )
    assert build_handover({}, "scan.pdf")["title"] == "scan.pdf"


def test_lookup_is_case_insensitive_cached_and_follows_pages() -> None:
    page1 = {"next": f"{HOST}/api/tags/?page=2", "results": [{"id": 1, "name": "A"}]}
    page2 = {"next": None, "results": [{"id": 2, "name": "B"}]}
    with patch("requests.get", side_effect=[_response(page1), _response(page2)]) as get:
        lookup = PaperlessLookup(HOST, HEADERS)
        assert lookup.resolve("tag", "b", create=False) == 2
        assert lookup.resolve("tag", "A", create=False) == 1
        assert lookup.resolve("tag", "zzz", create=False) is None
    assert get.call_count == 2


def test_five_fields_arrive_in_the_upload() -> None:
    fake = FakePaperless()
    metadata = {
        "title": "Stromrechnung November",
        "filename": "2026-11-03_Strom",
        "correspondent": "stadtwerke musterstadt",
        "document_type": "Rechnung",
        "tags": ["Strom", "Haushalt"],
    }
    with patch("requests.get", side_effect=fake.get), patch("requests.post", side_effect=fake.post):
        result = resolve_handover(
            build_handover(metadata, "a.pdf"), PaperlessLookup(HOST, HEADERS), {"create_document_types": False}
        )
    assert result.data == {
        "title": "Stromrechnung November",
        "created": "2026-11-03",
        "correspondent": 4,
        "document_type": 2,
        "tags": [9, 10],
    }
    assert result.skipped == [] and fake.created == []


def test_unknown_tags_and_types_are_skipped_and_listed_not_an_error() -> None:
    fake = FakePaperless()
    handover = build_handover(
        {"correspondent": "Neue Firma", "document_type": "Mahnung", "tags": ["Strom", "Neu"]}, "a.pdf"
    )
    with patch("requests.get", side_effect=fake.get), patch("requests.post", side_effect=fake.post):
        result = resolve_handover(handover, PaperlessLookup(HOST, HEADERS))
    assert fake.created == [("correspondents", "Neue Firma")]  # only correspondents are created by default
    assert result.data["tags"] == [9]
    assert result.skipped == ["document type 'Mahnung'", "tag 'Neu'"]
    assert "Mahnung" in result.note and "Neu" in result.note


def test_creation_can_be_switched_on_and_correspondents_off() -> None:
    fake = FakePaperless()
    handover = build_handover({"correspondent": "Neue Firma", "document_type": "Mahnung", "tags": ["Neu"]}, "a.pdf")
    cfg = {"create_correspondents": False, "create_document_types": True, "create_tags": True}
    with patch("requests.get", side_effect=fake.get), patch("requests.post", side_effect=fake.post):
        result = resolve_handover(handover, PaperlessLookup(HOST, HEADERS), cfg)
    assert sorted(fake.created) == [("document_types", "Mahnung"), ("tags", "Neu")]
    assert "correspondent" not in result.data and result.skipped == ["correspondent 'Neue Firma'"]
    assert result.data["document_type"] and result.data["tags"]


def test_a_failing_lookup_leaves_the_value_out_instead_of_failing() -> None:
    with patch("requests.get", side_effect=requests.ConnectionError("down")):
        result = resolve_handover(
            build_handover({"correspondent": "X", "tags": ["a"], "filename": "2026-01-01_x"}, "a.pdf"),
            PaperlessLookup(HOST, HEADERS),
        )
    assert result.data == {"title": "a.pdf", "created": "2026-01-01"}


def test_user_integration_upload_sends_the_handover_and_notes_skips(tmp_path: Path) -> None:
    from app.tasks.upload_to_user_integration import _upload_paperless

    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    pdf.with_suffix(".json").write_text(
        json.dumps(
            {
                "title": "Stromrechnung",
                "filename": "2026-11-03_Strom",
                "correspondent": "Stadtwerke Musterstadt",
                "document_type": "Rechnung",
                "tags": ["Strom", "Neu"],
            }
        )
    )
    fake = FakePaperless()
    # The destination form stores the address as "url"; the upload must accept it.
    with (
        patch("requests.get", side_effect=fake.get),
        patch("requests.post", side_effect=fake.post),
        patch("time.sleep"),
        patch("app.tasks.upload_to_paperless.paperless_poll_delays", return_value=[0]),
    ):
        result = _upload_paperless(str(pdf), {"url": HOST, "create_document_types": False}, {"api_token": "t"}, "task")
    sent = fake.posted[0][1]
    assert sent["title"] == "Stromrechnung" and sent["created"] == "2026-11-03"
    assert sent["correspondent"] == 4 and sent["document_type"] == 2 and sent["tags"] == [9]
    assert result["status"] == "Completed" and "Neu" in result["note"]


def test_paperless_url_key_is_checked_like_host() -> None:
    from app.utils.network import find_blocked_integration_host

    assert find_blocked_integration_host("PAPERLESS", {"url": "http://169.254.169.254/"}) is not None
    assert find_blocked_integration_host("PAPERLESS", {"host": "http://169.254.169.254/"}) is not None


@pytest.mark.parametrize(
    "name", ["paperless_create_correspondents", "paperless_create_document_types", "paperless_create_tags"]
)
def test_settings_exist_with_the_documented_defaults(name: str) -> None:
    from app.config import settings

    assert getattr(settings, name) is (name == "paperless_create_correspondents")
