"""Every way a document can get stuck on /admin/queue: the reason is there, and every button can help."""

import html
import json
import re
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord, IntegrationDirection, ProcessingLog, UserIntegration
from app.tasks.batch_tasks import AUTO_REPROCESS_STEP, MAX_AUTO_REPROCESS_ATTEMPTS
from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt
from app.utils.ai_quality import default_level
from app.utils.attention import FAILURE_CAUSES, failure_details
from app.utils.document_progress import build_progress
from app.utils.failure_reasons import (
    _AI_KIND_BY_CODE,
    _AI_KIND_BY_ERROR,
    _DECIDING,
    AI_SERVICES,
    AREA_AI,
    AREA_OCR,
    OCR_SERVICES,
    WAYS,
    describe_ai_failure,
    explain,
)
from app.utils.i18n import translate
from app.utils.ocr_provider import _PROVIDER_MAP
from app.utils.pdf_security import ENCRYPTED_PDF_MESSAGE, INVALID_PDF_MESSAGE, PAGE_TOO_LARGE_MESSAGE, ZIP_PDF_MESSAGE
from app.utils.settings_sections import SECTIONS
from app.utils.stuck_documents import _SETTINGS
from app.utils.tribe_scope import ensure_document_scope

_USER = {"sub": "alice", "id": "alice", "email": "alice@example.com", "is_admin": True}
_OCR = "process_with_ocr"
_AI = "extract_metadata_with_gpt"
_AI_FAILED = "AI provider classification failed"
_TIMEOUT = "Step timeout after 600 seconds. Processing did not complete."
_NEW_FILE = ["upload", "trash"]
_ACCESS = ["settings", "retry_after"]


def _all_failed(*errors: str) -> str:
    return "All OCR providers failed for x.pdf: " + "; ".join(errors)


# step, short message, detail in the processing log -> kind, buttons, words that must be on the page
SITUATIONS = {
    "locked": ("check_text", ENCRYPTED_PDF_MESSAGE, "", "password", ["password"], "locked"),
    "broken PDF": ("check_text", INVALID_PDF_MESSAGE, "", "damaged", _NEW_FILE, "damaged"),
    "ZIP called PDF": ("check_text", ZIP_PDF_MESSAGE, "", "wrong_type", _NEW_FILE, "Unpack"),
    "poster page": (_OCR, PAGE_TOO_LARGE_MESSAGE, "", "too_complex", _NEW_FILE, "too large or too complex"),
    "OCR, no page": (
        _OCR,
        "OCR failed for x.pdf",
        _all_failed(
            "AzureOCRProvider: (InvalidRequest) The file is corrupted or format is unsupported.",
            "TesseractOCRProvider: The PDF contains no readable page. It is empty or damaged",
        ),
        "damaged",
        _NEW_FILE,
        "Microsoft Azure Document Intelligence",
    ),
    "OCR, key": (
        _OCR,
        "OCR failed for x.pdf",
        _all_failed("AzureOCRProvider: (401) Access denied due to invalid subscription key"),
        "sign_in",
        _ACCESS,
        "access refused",
    ),
    "OCR, no key": (
        _OCR,
        "OCR failed for x.pdf",
        _all_failed("MistralOCRProvider: MISTRAL_API_KEY must be set when using the Mistral OCR provider."),
        "setup",
        _ACCESS,
        "Mistral OCR",
    ),
    "OCR, down": (
        _OCR,
        "OCR failed for x.pdf",
        _all_failed("AzureOCRProvider: Connection timed out", "TesseractOCRProvider: language data files are missing"),
        "unreachable",
        ["retry"],
        "on your server",
    ),
    "OCR, quota": (
        _OCR,
        "OCR failed for x.pdf",
        _all_failed("AzureOCRProvider: Azure OCR upstream rate limit"),
        "busy",
        ["retry"],
        "quota",
    ),
    "OCR, too large": (
        _OCR,
        "OCR failed for x.pdf",
        _all_failed("AzureOCRProvider: (InvalidContentLength) The input image is too large"),
        "too_large",
        _NEW_FILE,
        "smaller or split",
    ),
    "OCR, odd": (
        _OCR,
        "OCR failed for x.pdf",
        _all_failed("TesseractOCRProvider: odd thing"),
        "other",
        ["retry"],
        "odd thing",
    ),
    "OCR, not stored": (_OCR, "OCR failed for x.pdf", "", "unknown", ["retry"], "did not keep the reason"),
    "OCR, time": (_OCR, _TIMEOUT, "", "timeout", ["retry"], "10 minutes"),
    "AI, old entry": (_AI, _AI_FAILED, "BadRequestError", "refused", ["step_up", *_ACCESS], "refused the request"),
    "AI, characters": (_AI, _AI_FAILED, "UnicodeEncodeError", "characters", ["retry"], "characters"),
    "AI, too long": (
        _AI,
        _AI_FAILED,
        "service=litellm; model=reader; error=BadRequestError; status=400; code=context_length_exceeded",
        "too_long",
        ["step_up", *_ACCESS],
        "LiteLLM, reader",
    ),
    "AI, filter": (
        _AI,
        _AI_FAILED,
        "service=openai; model=m; error=BadRequestError; status=400; code=content_filter",
        "content",
        ["step_up", *_ACCESS],
        "content filter",
    ),
    "AI, key": (_AI, _AI_FAILED, "service=openai; model=m; error=AuthenticationError", "sign_in", _ACCESS, "OpenAI, m"),
    "AI, no model": (_AI, _AI_FAILED, "service=openai; model=m; error=NotFoundError", "setup", _ACCESS, "OpenAI, m"),
    "AI, down for long": (
        _AI,
        _TIMEOUT,
        "service=openai; model=m; error=InternalServerError; status=503",
        "unreachable",
        ["retry"],
        "could not be reached",
    ),
    "AI, answer": (_AI, "Invalid JSON in response", "", "answer", ["step_up", "retry"], "unusable answer"),
    "AI, own error": (_AI, _AI_FAILED, "service=openai; model=m; error=KeyError", "other", ["retry"], "KeyError"),
    "AI, not stored": (_AI, _AI_FAILED, "", "unknown", ["retry"], "did not keep the reason"),
    "naming": ("embed_metadata_into_pdf", "Exception: disk full", "", "other", ["retry"], "disk full"),
    "working copy": (
        "embed_metadata_into_pdf",
        "File not found",
        "",
        "lost_copy",
        ["retry"],
        "original is still there",
    ),
    "converter down": (
        "convert_to_pdf",
        "Exception: Connection refused",
        "",
        "unreachable",
        ["retry"],
        "turns files into PDFs",
    ),
    "converter missing": ("convert_to_pdf", "Gotenberg URL not configured", "", "setup", _ACCESS, "not set up"),
    "not convertible": (
        "convert_to_pdf",
        "Conversion failed: Status code: 500",
        "",
        "conversion",
        _NEW_FILE,
        "could not be turned into a PDF",
    ),
}


@pytest.fixture(autouse=True)
def _signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "allow_file_delete", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: _USER)
    monkeypatch.setattr("app.views.queue.get_current_owner_id", lambda request: "alice")
    monkeypatch.setattr("app.tasks.batch_tasks._reprocess_source_path", lambda record: "/there.pdf")


def _document(db: Session, steps: dict[str, str], errors: dict[str, str] | None = None, owner: str = "alice") -> int:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash="x",
        original_filename="x.pdf",
        local_filename="x.pdf",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
        created_at=datetime.now(timezone.utc),
    )
    db.add(record)
    db.flush()
    for step, status in steps.items():
        db.add(
            FileProcessingStep(
                file_id=record.id,
                step_name=step,
                status=status,
                updated_at=datetime.now(timezone.utc),
                error_message=(errors or {}).get(step),
            )
        )
    db.commit()
    return int(record.id)


def _failed(db: Session, step: str, message: str, detail: str = "") -> int:
    # A document that was never converted still waits for all steps that count.
    steps = {"check_text": "pending", step: "failure"} if step == "convert_to_pdf" else {step: "failure"}
    file_id = _document(db, steps, {step: message})
    if detail:
        db.add(ProcessingLog(file_id=file_id, step_name=step, status="failure", message=message, detail=detail))
        db.commit()
    return file_id


def _problems(db: Session) -> list[dict]:
    request = Request({"type": "http", "headers": [], "session": {"user": _USER}})
    with patch("app.api.files.get_current_owner_id", return_value="alice"):
        attention = build_progress(db, request, "alice")["sections"][0]
    return [problem for row in attention["rows"] for problem in row["problems"]]


def _quality(level: str | None = "gruendlich", allowed: bool = True):
    entry = {"next_quality_level": level, "ai_allowed": allowed, "uses_own_key": False}
    return patch("app.utils.document_progress.quality_info", side_effect=lambda db, all_: {r.id: entry for r in all_})


@pytest.mark.parametrize("name", SITUATIONS)
def test_every_failure_says_why_and_offers_only_what_helps(client: TestClient, db_session: Session, name: str) -> None:
    step, message, detail, kind, ways, words = SITUATIONS[name]
    _failed(db_session, step, message, detail)
    with _quality():
        (problem,) = _problems(db_session)
        page = client.get("/admin/queue", params={"part": "list"}).text
    assert (problem["kind"], [way["key"] for way in problem["ways"]]) == (kind, ways)
    assert problem["recommended"] == ways[0]
    assert words in page and problem["text"] in page.replace("&#39;", "'")
    assert "failure_reason." not in page and page.count("data-way=") == len(ways)


def test_every_kind_has_texts_in_both_languages() -> None:
    kinds = set(_AI_KIND_BY_ERROR.values()) | set(_AI_KIND_BY_CODE.values()) | set(_DECIDING)
    assert kinds | set(FAILURE_CAUSES) <= set(WAYS)
    keys = set(WAYS) | {f"service_{kind}" for kind in kinds | {"answer"}}
    for way in {way for ways in WAYS.values() for way in ways}:
        keys |= {f"way_{way}", f"way_{way}_text"}
    for key in keys:
        for locale in ("en", "de"):
            assert not translate(f"failure_reason.{key}", locale).startswith("failure_reason."), key


def test_every_service_has_a_name() -> None:
    assert set(OCR_SERVICES) == {provider.__name__ for provider in _PROVIDER_MAP.values()}
    assert {"openai", "azure", "anthropic", "gemini", "ollama", "openrouter", "portkey", "litellm"} == set(AI_SERVICES)


def test_trying_again_is_gone_after_the_automatic_attempts(db_session: Session) -> None:
    for message, detail in (("Exception: disk full", ""), ("OCR failed", "AzureOCRProvider: Connection timed out")):
        file_id = _failed(db_session, _OCR if detail else "embed_metadata_into_pdf", message, detail)
        for _ in range(MAX_AUTO_REPROCESS_ATTEMPTS):
            db_session.add(ProcessingLog(file_id=file_id, step_name=AUTO_REPROCESS_STEP, status="pending"))
    db_session.commit()
    found = {problem["kind"]: problem for problem in _problems(db_session)}
    assert [way["key"] for way in found["other"]["ways"]] == _NEW_FILE and "3 times" in found["other"]["text"]
    # A service can be back at any time, so its document may always be tried again.
    assert [way["key"] for way in found["unreachable"]["ways"]] == ["retry"]


def test_a_document_that_cannot_be_read_again_has_no_such_button(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _failed(db_session, _OCR, "OCR failed for x.pdf")
    with _quality(allowed=False):
        (problem,) = _problems(db_session)
    assert problem["ways"] == [] and problem["notes"] == [translate("ai_quality.disabled", "en")]
    monkeypatch.setattr("app.tasks.batch_tasks._reprocess_source_path", lambda record: None)
    (problem,) = _problems(db_session)
    assert (problem["kind"], problem["recommended"]) == ("missing_file", "upload")


def test_without_a_higher_level_the_settings_come_first(db_session: Session) -> None:
    _failed(db_session, _AI, _AI_FAILED, "BadRequestError")
    with _quality(level=None):
        (problem,) = _problems(db_session)
    assert problem["recommended"] == "settings"


def test_a_side_job_is_not_the_reason(db_session: Session) -> None:
    file_id = _document(
        db_session,
        {_OCR: "failure", "compute_embedding": "failure"},
        {_OCR: "OCR failed for x.pdf", "compute_embedding": "Exception: boom"},
    )
    assert failure_details(db_session, [file_id])[file_id]["step"] == _OCR


def test_messages_show_no_folders_and_no_signed_addresses() -> None:
    detail = (
        "MistralOCRProvider: 500 Server Error for url: https://api.example.com/v1/files?token=abc /workdir/tmp/x.pdf"
    )
    (service,) = explain(_OCR, "OCR failed", detail).services
    assert service.message == "500 Server Error for url: https://api.example.com x.pdf"


# -- storages ------------------------------------------------------------------


def _undelivered(db: Session, error: str, *, active: bool = True, kind: str = "NOTION", config: str = "{}") -> str:
    place = UserIntegration(
        owner_id="alice",
        direction=IntegrationDirection.DESTINATION,
        integration_type=kind,
        name="Archive",
        config=config,
        is_active=active,
    )
    db.add(place)
    db.flush()
    step = f"upload_to_user_integration_{place.id}"
    _document(db, {"check_text": "success", "send_to_user_destinations": "success", step: "failure"}, {step: error})
    return step


_TOO_LARGE = (
    "Upload to NOTION 'Archive' failed: Notion PDF attachment exceeds the workspace upload limit (6.0 MB, limit 5.0 MB)"
)
_NOTION = json.dumps({"attach_pdf": True, "document_url_base": "https://docs.example.com"})


@pytest.mark.parametrize(
    ("error", "extra", "ways", "words"),
    [
        (_TOO_LARGE, {"config": _NOTION}, ["shrink", "split", "link", "skip"], "it has 6.0 MB"),
        ("401 Unauthorized", {}, ["connect", "retry", "skip"], "refuses the sign-in"),
        ("Connection timed out", {}, ["retry", "skip"], "could not be reached"),
        ("Paperless processing failed", {}, ["retry", "skip"], "did not keep the exact reason"),
        ("odd", {}, ["retry", "skip"], "refused the document"),
        ("odd", {"active": False}, ["skip"], "no longer connected"),
        ("Notion page creation outcome is unknown; inspect Notion before retrying", {}, ["retry", "skip"], "in Notion"),
        ("SMTP delivery outcome is unknown; resend suppressed", {"kind": "EMAIL"}, ["skip"], "check the mailbox"),
    ],
)
def test_every_failed_storage_offers_what_helps(
    db_session: Session, error: str, extra: dict, ways: list[str], words: str
) -> None:
    step = _undelivered(db_session, error, **extra)
    (problem,) = _problems(db_session)
    assert [way["key"] for way in problem["ways"]] == ways
    assert problem["place"] == "Archive" and words in problem["text"]
    for way in problem["ways"]:
        if way["key"] in ("shrink", "split", "link"):
            assert way["send"]["body"] == {"destination": step, "mode": way["key"]}


def test_the_buttons_carry_their_request(client: TestClient, db_session: Session) -> None:
    step = _undelivered(db_session, _TOO_LARGE)
    page = client.get("/admin/queue", params={"part": "list"}).text
    bodies = [json.loads(html.unescape(body)) for body in re.findall(r'data-body="([^"]*)"', page)]
    assert [body["destination"] for body in bodies] == [step]


def test_a_missing_notion_page_is_really_sent_again(client: TestClient, db_session: Session) -> None:
    _undelivered(db_session, "Notion page creation outcome is unknown; inspect Notion before retrying")
    (problem,) = _problems(db_session)
    path = problem["ways"][0]["send"]["path"]
    with (
        patch("app.api.files.get_current_owner_id", return_value="alice"),
        patch("app.api.files.stored_delivery_source", return_value="/there.pdf"),
        patch("app.tasks.upload_to_user_integration.upload_to_user_integration.delay") as sent,
    ):
        sent.return_value.id = "t"
        assert client.post(path.replace("&confirmed_missing=true", "")).status_code == 409
        assert client.post(path).status_code == 200
    sent.assert_called_once()


def test_somebody_elses_document_is_neither_shown_nor_changed(client: TestClient, db_session: Session) -> None:
    file_id = _failed(db_session, _OCR, "OCR failed for x.pdf")
    db_session.query(FileRecord).filter_by(id=file_id).update({"owner_id": "bob"})
    db_session.commit()
    assert _problems(db_session) == []
    with patch("app.api.files.get_current_owner_id", return_value="alice"):
        assert client.post(f"/api/files/{file_id}/reprocess").status_code == 404


# -- what the AI step keeps ----------------------------------------------------


class _Refused(Exception):
    status_code = 400
    code = "context_length_exceeded"


def test_the_stored_ai_reason_never_quotes_the_document() -> None:
    kept = describe_ai_failure(_Refused("private words; maximum context length"), "openai", "m;x\n")
    assert kept == "service=openai; model=m x ; error=_Refused; status=400; code=context_length_exceeded"
    assert explain(_AI, _AI_FAILED, kept).kind == "too_long"


def _read(text: str, error: Exception | None = None, retries: int = 0) -> tuple[list, MagicMock]:
    provider = MagicMock()
    provider.chat_completion.side_effect = error
    if error is None:
        provider.chat_completion.return_value = '{"filename": "a"}'
    extract_metadata_with_gpt.push_request(id="t", retries=retries)
    try:
        with (
            patch("app.tasks.extract_metadata_with_gpt.embed_metadata_into_pdf"),
            patch("app.tasks.extract_metadata_with_gpt.log_task_progress") as log,
            patch("app.tasks.extract_metadata_with_gpt.get_ai_provider", return_value=provider),
            patch("app.tasks.extract_metadata_with_gpt.is_ai_provider_configured", return_value=True),
            patch("app.tasks.extract_metadata_with_gpt.ai_enabled_for_file", return_value=True),
            patch("app.tasks.extract_metadata_with_gpt._task_choice", return_value=(default_level(), None, None)),
        ):
            try:
                extract_metadata_with_gpt.__wrapped__("doc.pdf", text, 8)
            except ConnectionError:
                pass
    finally:
        extract_metadata_with_gpt.pop_request()
    return log.call_args_list, provider


@pytest.mark.parametrize(("retries", "status"), [(0, "in_progress"), (3, "failure")])
def test_an_ai_that_does_not_answer_is_named(retries: int, status: str) -> None:
    last = _read("text", ConnectionError("private"), retries)[0][-1]
    assert last.args[2] == status
    assert re.fullmatch(r"service=\w+; model=[^;]+; error=ConnectionError", last.kwargs["detail"])


def test_half_characters_no_longer_stop_the_ai() -> None:
    _, provider = _read("Invoice \ud83d of \ud83d\ude00")
    sent = str(provider.chat_completion.call_args.kwargs["messages"][-1]["content"])
    sent.encode("utf-8")
    assert "Invoice \ufffd of \U0001f600" in sent


def section_of(anchor: str) -> str:
    """Section of the settings page that shows the category with this anchor."""
    return next(
        section.key
        for section in SECTIONS
        for category in section.categories
        if anchor == "category-" + category.lower().replace(" ", "-").replace("/", "-")
    )


@pytest.mark.parametrize("area", [AREA_OCR, AREA_AI])
def test_the_settings_link_opens_the_right_category(area: str) -> None:
    path, _, anchor = _SETTINGS[area].partition("#")
    assert section_of(anchor) == path.rsplit("/", 1)[1]
