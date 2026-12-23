"""Answer one question from a link without signing in (#1586)."""

import datetime as dt
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.middleware.csrf import ANSWER_LINK_PATH, CSRFMiddleware
from app.models import (
    AttentionAnswerLink,
    AttentionItem,
    AuditLog,
    DocumentReviewItem,
    FileRecord,
    UserProfile,
)
from app.utils import answer_links
from app.utils.attention_items import (
    NotAllowed,
    answer_question,
    describe,
    is_sensitive,
    produce_assign,
    produce_delivery,
    produce_fact_due,
    produce_review,
    produce_split,
)
from app.utils.log_masking import mask_feed_path
from tests.test_attention_items import _fact, _file, _inbox, _review, _split, db  # noqa: F401 - db is a fixture

SECRET = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "public_base_url", "http://localhost")
    monkeypatch.setattr(settings, "session_secret", SECRET)


def _token(db: Session, item: AttentionItem, person: str = "christian") -> str:  # noqa: F811
    return answer_links.issue_answer_link(db, item, person).rsplit("/", 1)[1]


def _post(client: TestClient, token: str, key: str, path: str = "", proof: str | None = None):
    data = {"answer_key": key, "csrf_token": answer_links.csrf_proof(token) if proof is None else proof}
    return client.post(f"/a/{token}{path}", data=data)


def _review_link(db: Session, **extra) -> tuple[AttentionItem, DocumentReviewItem, str]:  # noqa: F811
    record = _file(db, **extra)
    review = _review(db, record)
    item = produce_review(db, record, review)
    db.commit()
    return item, review, _token(db, item)


def test_opening_the_link_changes_nothing(client: TestClient, db: Session) -> None:  # noqa: F811
    item, review, token = _review_link(db)
    for path in (f"/a/{token}", f"/a/{token}?o=ok"):
        page = client.get(path)
        assert page.status_code == 200
        assert "Rechnung Stadtwerke" in page.text and "GEHEIMER" not in page.text
        assert page.headers["referrer-policy"] == "no-referrer" and page.headers["cache-control"] == "no-store"
    db.expire_all()
    assert (item.state, review.status) == ("open", "pending")
    assert db.query(AttentionAnswerLink).one().used_at is None


def test_answers_once(client: TestClient, db: Session) -> None:  # noqa: F811
    item, review, token = _review_link(db)
    done = _post(client, token, "ok")
    assert done.status_code == 200 and "Looks right" in done.text
    db.expire_all()
    assert (item.state, item.answered_by, item.answered_via) == ("answered", "christian", "link")
    assert review.status == "resolved"
    entry = db.query(AuditLog).filter(AuditLog.action == "attention_answered").one()
    assert entry.user == "christian" and json.loads(entry.details)["channel"] == "link"
    for response in (_post(client, token, "ok"), client.get(f"/a/{token}")):
        assert response.status_code == 404 and "no longer open" in response.text


def test_every_unusable_link_gets_the_same_page(client: TestClient, db: Session) -> None:  # noqa: F811
    item, review, token = _review_link(db)
    link = db.query(AttentionAnswerLink).one()
    unknown = client.get("/a/" + "x" * 43)
    link.expires_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    db.commit()
    expired = client.get(f"/a/{token}")
    assert unknown.text == expired.text and unknown.status_code == expired.status_code == 404
    assert _post(client, token, "ok").status_code == 404
    db.expire_all()
    assert (item.state, review.status, link.used_at) == ("open", "pending", None)


def test_wrong_answers_change_nothing(client: TestClient, db: Session) -> None:  # noqa: F811
    item, review, token = _review_link(db)
    # Not an answer, one that needs a sign-in, one of another kind of question, and an empty one.
    for key in ("nonsense", "open_web", "correct", ""):
        assert _post(client, token, key).status_code == 404
    db.expire_all()
    assert (item.state, review.status) == ("open", "pending")
    assert db.query(AttentionAnswerLink).one().used_at is None


def test_link_answers_only_its_own_question(client: TestClient, db: Session) -> None:  # noqa: F811
    first, first_review, token = _review_link(db)
    second, second_review, _ = _review_link(db)
    _post(client, token, "ok")
    db.expire_all()
    assert (first.state, first_review.status) == ("answered", "resolved")
    assert (second.state, second_review.status) == ("open", "pending")


def test_answered_elsewhere_closes_the_link(client: TestClient, db: Session) -> None:  # noqa: F811
    item, _, token = _review_link(db)
    answer_question(db, item.id, "ok", "christian", "web")
    assert client.get(f"/a/{token}").status_code == 404
    assert _post(client, token, "ok").status_code == 404
    assert item.answered_via == "web"


def test_blocked_people_and_trashed_documents_close_the_link(client: TestClient, db: Session) -> None:  # noqa: F811
    item, _, token = _review_link(db)
    profile = UserProfile(user_id="christian", is_blocked=True)
    db.add(profile)
    db.commit()
    assert client.get(f"/a/{token}").status_code == 404
    profile.is_blocked = False
    db.commit()
    assert client.get(f"/a/{token}").status_code == 200
    db.get(FileRecord, item.file_id).deleted_at = dt.datetime.now(dt.timezone.utc)
    db.commit()
    db.expire_all()
    assert client.get(f"/a/{token}").status_code == 404


def test_missing_or_foreign_csrf_token_is_refused(client: TestClient, db: Session) -> None:  # noqa: F811
    item, _, token = _review_link(db)
    _, _, other = _review_link(db)
    for proof in ("", "wrong", "ü", answer_links.csrf_proof(other)):
        assert _post(client, token, "ok", proof=proof).status_code == 403
        assert _post(client, token, "", "/undo", proof=proof).status_code == 403
    db.expire_all()
    assert item.state == "open"


def test_only_the_hash_is_stored(db: Session) -> None:  # noqa: F811
    _, _, token = _review_link(db)
    row = db.query(AttentionAnswerLink).one()
    stored = [str(getattr(row, column.name)) for column in AttentionAnswerLink.__table__.columns]
    assert row.token_hash == answer_links.hash_token(token) and len(token) >= 43
    assert not any(token in value for value in stored)


def test_no_session_is_created(client: TestClient, db: Session) -> None:  # noqa: F811
    _, _, token = _review_link(db)
    responses = [client.get(f"/a/{token}"), _post(client, token, "ok"), _post(client, token, "", "/undo")]
    assert [response.status_code for response in responses] == [200, 200, 200]
    assert not any("set-cookie" in response.headers for response in responses)


def test_csrf_middleware_leaves_the_session_alone() -> None:
    from fastapi import FastAPI, Request
    from starlette.middleware.sessions import SessionMiddleware

    app = FastAPI()

    @app.api_route("/a/{token}", methods=["GET", "POST"])
    @app.api_route("/other", methods=["GET", "POST"])
    def seen(request: Request) -> dict:
        return dict(request.session)

    class Config:
        auth_enabled = True

    app.add_middleware(CSRFMiddleware, config=Config())
    app.add_middleware(SessionMiddleware, secret_key=SECRET)
    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/a/abc").json() == {} and client.post("/a/abc").status_code == 200
        assert not client.cookies
        assert client.post("/other").status_code == 302
    for path in ("/a/", "/a/x/y", "/api/files", "/a/x/undo/more", "/account/delete"):
        assert not ANSWER_LINK_PATH.fullmatch(path)


def test_only_people_who_may_answer_get_a_link(db: Session) -> None:  # noqa: F811
    record = _file(db)
    item = produce_review(db, record, _review(db, record))
    inbox = produce_assign(db, _inbox(db))
    db.commit()
    for question, person in ((item, "julia"), (item, "mallory"), (inbox, "julia"), (inbox, "mallory")):
        with pytest.raises(NotAllowed):
            answer_links.issue_answer_link(db, question, person)
    assert db.query(AttentionAnswerLink).count() == 0
    assert answer_links.issue_answer_link(db, inbox, "christian").startswith("http://localhost/a/")


def test_right_is_checked_again_when_answering(client: TestClient, db: Session) -> None:  # noqa: F811
    from app.models import TribeMembership

    item = produce_assign(db, _inbox(db))
    db.commit()
    token = _token(db, item)
    db.query(TribeMembership).filter(TribeMembership.user_id == "christian").update({"role": "member"})
    db.commit()
    assert client.get(f"/a/{token}").status_code == 404
    assert _post(client, token, "person_1").status_code == 404
    assert item.state == "open"


def test_tax_answers_are_not_given_by_link(db: Session) -> None:  # noqa: F811
    record = _file(db)
    item = AttentionItem(
        kind="agent_question",
        owner_id="christian",
        file_id=record.id,
        question="Does it count?",
        options=json.dumps([{"key": "a1", "label": "Yes"}, {"key": "a2", "label": "No"}]),
        answerable_by='"owner"',
        context=json.dumps({"tax_item_id": 1}),
        state="open",
    )
    db.add(item)
    db.commit()
    with pytest.raises(NotAllowed):
        answer_links.issue_answer_link(db, item, "christian")
    item.context = None
    db.commit()
    assert answer_links.issue_answer_link(db, item, "christian")


def test_undo_restores_the_source(client: TestClient, db: Session) -> None:  # noqa: F811
    review_item, review, review_token = _review_link(db)
    split_file, fact_file = _file(db), _file(db)
    proposal, fact = _split(db, split_file), _fact(db, fact_file)
    split_item, fact_item = produce_split(db, split_file.id), produce_fact_due(db, fact, fact_file)
    db.commit()
    for token, key in (
        (review_token, "ok"),
        (_token(db, split_item), "wrong"),
        (_token(db, fact_item), "done"),
        (_token(db, fact_item), "remind_3d"),
    ):
        assert "Undo" in _post(client, token, key).text
        page = _post(client, token, "", "/undo")
        assert page.status_code == 200 and "taken back" in page.text
        assert client.get(f"/a/{token}").status_code == 200  # the link works again
        assert _post(client, token, "", "/undo").status_code == 404  # nothing to take back
    db.expire_all()
    assert [i.state for i in (review_item, split_item, fact_item)] == ["open"] * 3
    assert (review.status, proposal.review, fact.status) == ("pending", None, "open")
    assert fact_item.snooze_until is None


def test_undo_ends_after_a_day_and_when_answered_elsewhere(client: TestClient, db: Session) -> None:  # noqa: F811
    item, review, token = _review_link(db)
    _post(client, token, "ok")
    link = db.query(AttentionAnswerLink).one()
    link.used_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=25)
    db.commit()
    assert _post(client, token, "", "/undo").status_code == 404
    link.used_at = dt.datetime.now(dt.timezone.utc)
    item.answered_via = "web"
    db.commit()
    assert _post(client, token, "", "/undo").status_code == 404
    db.expire_all()
    assert (item.state, review.status) == ("answered", "resolved")


def test_nothing_that_was_sent_can_be_undone(client: TestClient, db: Session) -> None:  # noqa: F811
    item = produce_delivery(db, _file(db).id, "upload_to_dropbox")
    db.commit()
    token = _token(db, item)
    with patch("app.api.files._queue_upload_retry") as queued:
        page = _post(client, token, "retry")
    assert queued.called and page.status_code == 200 and "Undo" not in page.text
    assert _post(client, token, "", "/undo").status_code == 404


def test_private_and_sensitive_documents_are_not_named(client: TestClient, db: Session) -> None:  # noqa: F811
    for extra in (
        {"is_private": True},
        {"protection_level": "D1"},
        {"ai_metadata": json.dumps({"title": "Befund Klinikum"})},
        {"original": "Befund_Klinikum.pdf"},
    ):
        original = extra.pop("original", None)
        item, _, token = _review_link(db, **extra)
        if original:
            db.query(FileRecord).filter(FileRecord.id == item.file_id).update({"original_filename": original})
            db.commit()
        page = client.get(f"/a/{token}").text
        assert "private document" in page
        assert "Rechnung" not in page and "Befund" not in page
    assert not is_sensitive(_file(db, protection_level="C"))
    assert not is_sensitive(None)


def test_split_pages_are_shown_for_unprotected_documents_only(client: TestClient, db: Session) -> None:  # noqa: F811
    record = _file(db, protection_level="C")
    row = _split(db, record)
    row.parts = json.dumps({"parts": [{"start_page": 0, "end_page": 2}, {"start_page": 3, "end_page": 3}]})
    file_id = record.id
    token = _token(db, produce_split(db, file_id))
    assert "pages 1 to 3" in client.get(f"/a/{token}").text
    with (
        patch("app.tasks.document_split.source_pdf_path", return_value="/x.pdf"),
        patch("app.api.document_splits._cached_thumbnail", return_value=b"png") as render,
    ):
        assert client.get(f"/a/{token}/page/4").content == b"png"
        assert client.get(f"/a/{token}/page/2").status_code == 404  # not the start of a proposed document
        assert client.get("/a/unknown/page/1").status_code == 404
        for extra in (
            {"protection_level": None},
            {"protection_level": "D1"},
            {"protection_level": "C", "is_private": True},
        ):
            db.query(FileRecord).filter(FileRecord.id == file_id).update(extra)
            db.commit()
            assert client.get(f"/a/{token}/page/4").status_code == 404
            assert "/page/" not in client.get(f"/a/{token}").text
        assert render.call_count == 1


def test_questions_are_shown_in_the_language_of_the_person(client: TestClient, db: Session) -> None:  # noqa: F811
    item, _, token = _review_link(db)
    db.add(UserProfile(user_id="christian", preferred_language="de"))
    db.commit()
    assert describe(db, item, "de")[1][0]["label"] in client.get(f"/a/{token}").text
    fact = _fact(db, _file(db))
    question, _ = describe(db, produce_fact_due(db, fact, db.get(FileRecord, fact.file_id)), "en")
    assert "Zahlung" in question and "Rechnung Stadtwerke" in question


def test_rate_limit_counts_all_links_together(client: TestClient, db: Session, monkeypatch) -> None:  # noqa: F811
    from limits import parse

    from app.middleware import rate_limit

    monkeypatch.setattr(settings, "rate_limiting_enabled", True)
    monkeypatch.setattr(rate_limit, "_ANSWER_LINK_LIMIT", parse("2/minute"))
    codes = [client.get(f"/a/{'x' * 40}{number}").status_code for number in range(3)]
    assert codes == [404, 404, 429]


def test_secret_stays_out_of_the_logs() -> None:
    assert mask_feed_path('"GET /a/s3cret-Token_1?o=ok HTTP/1.1"') == '"GET /a/[REDACTED]?o=ok HTTP/1.1"'
    assert mask_feed_path("/a/s3cret/undo") == "/a/[REDACTED]/undo"
    assert mask_feed_path("/files/a/b") == "/files/a/b"
