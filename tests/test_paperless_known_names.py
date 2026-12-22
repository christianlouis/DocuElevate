"""Read-only Paperless hints for metadata extraction (#1735)."""

import io
import json
import socket
import threading
import time
from collections.abc import Iterator
from unittest.mock import Mock, patch

import pytest
import requests

from app.utils import known_names
from app.utils import paperless_fields as fields
from app.utils.paperless_fields import PaperlessLookup

HOST = "https://archive.example:8123/paperless"


def _page(*names: str, next_page: str | None = None) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    body = {"results": [{"name": name} for name in names], "next": next_page}
    response.raw = io.BytesIO(json.dumps(body).encode())
    return response


@pytest.fixture
def send() -> Iterator[Mock]:
    # Mock below requests.get so that streaming, redirects and response hooks are exercised.
    with patch("requests.adapters.HTTPAdapter.send") as mock_send:
        yield mock_send


def test_original_spelling_across_kinds_and_pages(send: Mock) -> None:
    send.side_effect = [
        _page("Stadtwerke München", next_page="?page=2"),
        _page("Öko AG"),
        _page("Rechnung"),
        _page("Strom", "Haushalt"),
    ]
    with patch("app.utils.network.is_private_ip", return_value=False) as check:
        assert PaperlessLookup.original_names(HOST, "test") == {
            "correspondent": ["Stadtwerke München", "Öko AG"],
            "document_type": ["Rechnung"],
            "tags": ["Strom", "Haushalt"],
        }
    assert check.call_count == 4
    check.assert_called_with("archive.example")
    assert [call.args[0].url for call in send.call_args_list] == [
        f"{HOST}/api/correspondents/?page_size=500",
        f"{HOST}/api/correspondents/?page=2",
        f"{HOST}/api/document_types/?page_size=500",
        f"{HOST}/api/tags/?page_size=500",
    ]
    for call in send.call_args_list:
        assert call.args[0].headers["Authorization"] == "Token test"
        assert call.kwargs["stream"]
        assert 0 < call.kwargs["timeout"] <= 3


@pytest.mark.parametrize("allowed", [None, "10.0.0.0/8,paperless.home.lan"])
def test_private_host_is_blocked_unless_the_operator_allows_it(send: Mock, allowed: str | None) -> None:
    with (
        patch.object(fields.settings, "integration_allowed_private_hosts", allowed),
        pytest.raises(ValueError),
    ):
        PaperlessLookup.original_names("http://127.0.0.1:8123", "test")
    send.assert_not_called()


def test_private_host_allowed_by_the_operator_is_read_like_in_delivery(send: Mock) -> None:
    send.side_effect = [_page("Sender"), _page("Type"), _page("Tag")]
    with patch.object(fields.settings, "integration_allowed_private_hosts", "127.0.0.1"):
        names = PaperlessLookup.original_names("http://127.0.0.1:8123", "test")
    assert names == {"correspondent": ["Sender"], "document_type": ["Type"], "tags": ["Tag"]}


def test_unresolved_host_is_blocked_without_logging_destination(send: Mock, caplog: pytest.LogCaptureFixture) -> None:
    with patch("socket.getaddrinfo", side_effect=socket.gaierror("sensitive details")), pytest.raises(ValueError):
        PaperlessLookup.original_names(HOST, "test")
    send.assert_not_called()
    assert "gaierror" in caplog.text
    assert "archive.example" not in caplog.text and "sensitive details" not in caplog.text


def test_recheck_the_actual_hostname_before_each_connection(send: Mock) -> None:
    send.return_value = _page("A", next_page="?page=2")
    with patch("app.utils.network.is_private_ip", side_effect=[False, True]) as check, pytest.raises(ValueError):
        PaperlessLookup.original_names("https://münchen.example", "test")
    check.assert_called_with("xn--mnchen-3ya.example")
    assert send.call_count == 1


def test_operator_host_can_be_private(send: Mock) -> None:
    send.side_effect = [_page(), _page("Letter"), _page()]
    names = PaperlessLookup.original_names("http://127.0.0.1:8123", "test", trusted=True)
    assert names["document_type"] == ["Letter"]


@pytest.mark.parametrize(
    "host", ["file:///etc", "ftp://archive.example", "https://user@example.com", "archive.example"]
)
def test_invalid_hosts_never_receive_token(send: Mock, host: str) -> None:
    with pytest.raises(ValueError):
        PaperlessLookup.original_names(host, "test", trusted=True)
    send.assert_not_called()


def test_redirect_does_not_send_token_or_buffer_redirect_body(send: Mock) -> None:
    redirect = _page()
    redirect.status_code = 302
    redirect.headers["Location"] = "https://other.example/"
    redirect.raw = Mock()
    send.side_effect = [redirect, _page("Invoice"), _page("Power")]
    names = PaperlessLookup.original_names(HOST, "test", trusted=True)
    assert names == {"document_type": ["Invoice"], "tags": ["Power"]}
    assert [call.args[0].url for call in send.call_args_list] == [
        f"{HOST}/api/{endpoint}/?page_size=500" for endpoint in ("correspondents", "document_types", "tags")
    ]
    redirect.raw.stream.assert_not_called()
    redirect.raw.close.assert_called_once()


@pytest.mark.parametrize("next_page", ["//other.example/", "http://archive.example:8123/", "https://archive.example/"])
def test_next_link_cannot_change_host_scheme_or_port(send: Mock, next_page: str) -> None:
    send.side_effect = [_page("Sender"), _page("Invoice", next_page=next_page), _page("Power")]
    names = PaperlessLookup.original_names(HOST, "test", trusted=True)
    assert names == {"correspondent": ["Sender"], "tags": ["Power"]}
    assert send.call_count == 3
    assert send.call_args.args[0].url == f"{HOST}/api/tags/?page_size=500"


def test_forbidden_list_keeps_other_lists_and_retries_after_five_minutes(send: Mock) -> None:
    forbidden = _page()
    forbidden.status_code = 403
    send.side_effect = [
        _page("Sender"),
        _page("Discard", next_page="?page=2"),
        forbidden,
        _page("Power"),
        _page("Sender"),
        _page("Invoice"),
        _page("Power"),
    ]
    now = time.monotonic()

    def cached() -> dict[str, list[str]]:
        return known_names._paperless_names("owner", None, HOST, "test", known_names.monotonic() + 3)

    with patch.object(known_names, "_cache", {}), patch.object(known_names, "monotonic", return_value=now) as clock:
        partial = {"correspondent": ["Sender"], "tags": ["Power"]}
        assert cached() == partial
        clock.return_value = now + 299
        assert cached() == partial
        assert send.call_count == 4
        clock.return_value = now + 301
        complete = {**partial, "document_type": ["Invoice"]}
        assert cached() == complete
        clock.return_value += 3599
        assert cached() == complete
        assert send.call_count == 7


def test_connection_error_stops_lookup_and_keeps_completed_lists(send: Mock) -> None:
    send.side_effect = [requests.ConnectionError(), _page("Sender"), requests.ConnectionError()]
    with pytest.raises(requests.ConnectionError):
        PaperlessLookup.original_names(HOST, "test", trusted=True)
    assert PaperlessLookup.original_names(HOST, "test", trusted=True) == {"correspondent": ["Sender"]}
    assert send.call_count == 3


def test_oversized_and_unusable_pages_discard_only_their_own_lists(send: Mock) -> None:
    invalid = _page()
    invalid.raw = io.BytesIO(b"not valid JSON")
    send.side_effect = [_page("x" * fields._MAX_PAGE_BYTES), _page("First", next_page="?page=2"), invalid, _page("Tag")]
    assert PaperlessLookup.original_names(HOST, "test", trusted=True) == {"tags": ["Tag"]}
    assert send.call_count == 4


def test_page_limit_applies_to_each_kind(send: Mock) -> None:
    send.side_effect = [_page("A", next_page="?page=2") for _ in range(3 * fields._MAX_PAGES)]
    names = PaperlessLookup.original_names(HOST, "test", trusted=True)
    assert names == {"correspondent": ["A"], "document_type": ["A"], "tags": ["A"]}
    assert send.call_count == 3 * fields._MAX_PAGES


def test_bound_the_cached_list_and_omit_long_names(send: Mock) -> None:
    send.side_effect = [
        _page("A" * 101, "B" * 100),
        _page(*(str(i) for i in range(600))),
        _page(*("Tag" for _ in range(500))),
    ]
    names = PaperlessLookup.original_names(HOST, "test", trusted=True)
    assert names == {"correspondent": ["B" * 100], "tags": ["Tag"]}


def test_expired_deadline_never_starts_another_destination(send: Mock) -> None:
    with pytest.raises(TimeoutError):
        PaperlessLookup.original_names(HOST, "test", trusted=True, deadline=time.monotonic() - 0.1)
    send.assert_not_called()


def test_one_budget_for_all_kinds_and_pages(send: Mock) -> None:
    clock = Mock()
    clock.monotonic.return_value = 0.0

    def page(*args: object, **kwargs: object) -> requests.Response:
        clock.monotonic.return_value += 1
        return _page(next_page="?page=2" if send.call_count == 1 else None)

    send.side_effect = page
    with patch.object(fields, "time", clock):
        assert PaperlessLookup.original_names(HOST, "test", trusted=True) == {"correspondent": []}
    assert [call.kwargs["timeout"] for call in send.call_args_list] == [3, 2, 1]


def test_timeout_in_third_list_returns_stable_snapshot(send: Mock) -> None:
    slots = threading.BoundedSemaphore(1)
    release = threading.Event()
    started = threading.Event()

    def page(*args: object, **kwargs: object) -> requests.Response:
        if send.call_count == 3:
            started.set()
            release.wait(1.5)
        return _page(["Sender", "Invoice", "Late"][send.call_count - 1])

    send.side_effect = page
    # Freeze the worker's clock so it can finish the last list even after the caller times out.
    clock = Mock()
    clock.monotonic.return_value = 0.0
    with (
        patch.object(fields, "time", clock),
        patch.object(fields, "_LOOKUP_SLOTS", slots),
        patch.object(fields, "_LOOKUP_TIMEOUT", 0.2),
    ):
        try:
            names = PaperlessLookup.original_names(HOST, "test", trusted=True)
            assert started.is_set()
            assert names == {"correspondent": ["Sender"], "document_type": ["Invoice"]}
        finally:
            release.set()
            assert slots.acquire(timeout=1)
    assert names == {"correspondent": ["Sender"], "document_type": ["Invoice"]}


@pytest.mark.parametrize("slow_dns", [True, False])
def test_stalled_dns_or_stream_cannot_hold_up_extraction_or_spawn_unbounded_threads(send: Mock, slow_dns: bool) -> None:
    slots = threading.BoundedSemaphore(1)
    release = threading.Event()
    started = threading.Event()

    def stall() -> None:
        assert threading.current_thread().daemon
        started.set()
        release.wait(1.5)

    def private(host: str) -> bool:
        if slow_dns:
            stall()
        return False

    def drip(chunk_size: int) -> Iterator[bytes]:
        yield b"["
        stall()
        yield b"]"

    response = _page()
    response.iter_content = drip
    send.return_value = response
    with (
        patch("app.utils.network.is_private_ip", side_effect=private),
        patch.object(fields, "_LOOKUP_SLOTS", slots),
        patch.object(fields, "_LOOKUP_TIMEOUT", 0.15),
    ):
        try:
            start = time.monotonic()
            with pytest.raises(TimeoutError):
                PaperlessLookup.original_names(HOST, "test")
            assert started.is_set()
            with pytest.raises(TimeoutError):
                PaperlessLookup.original_names(HOST, "test")
            assert time.monotonic() - start < 1
        finally:
            release.set()
            assert slots.acquire(timeout=1)
    assert send.call_count == (0 if slow_dns else 1)
