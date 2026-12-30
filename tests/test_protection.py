"""Protection levels (#1577): rules, agent view, rights, limited tokens, sharing, backfill. All data is invented."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.api.api_tokens import generate_api_token, hash_token
from app.config import settings
from app.models import (
    ApiToken,
    Contract,
    ContractDocument,
    DocumentFact,
    DocumentMergeProposal,
    DocumentRecipient,
    FileProcessingStep,
    FileRecord,
    FileShare,
    SharedLink,
    TaxItem,
)
from app.tasks import extract_metadata_with_gpt as extract
from app.tasks import protection_backfill as backfill
from app.utils import protection_ai
from app.utils.agent_sidecar import render_month_index, render_sidecar, withdrawn_sidecar
from app.utils.metadata_prompt import build_metadata_prompt
from app.utils.protection import (
    LEVELS,
    agent_view,
    apply_automatic_level,
    content_allowed,
    derive_level,
    parse_ai_level,
    raise_from_metadata,
)
from app.utils.tribe_scope import ensure_tribe_membership

SUMMARY = "SECRET-SUMMARY"
TEXT = "SECRET-TEXT"


def record(level=None, source=None, **extra):
    meta = {"title": "Letter", "absender": "Sender", "summary": SUMMARY, "monetary_amounts": ["1,234.56 EUR"]}
    values = {
        "id": 7,
        "protection_level": level,
        "protection_level_source": source,
        "ai_metadata": json.dumps(meta),
        "original_filename": "a.pdf",
        "is_private": False,
        "ocr_text": TEXT,
        "created_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
    }
    return SimpleNamespace(**(values | extra))


# -- what agents see ----------------------------------------------------------


@pytest.mark.parametrize("level", ["A", "B", "C", "D1"])
def test_agent_view_has_summary_up_to_d1(level):
    view = agent_view(record(level))
    assert view["summary"] == SUMMARY
    assert view["amounts"] == ["1,234.56 EUR"]


@pytest.mark.parametrize("level", ["D2", None, "nonsense"])
def test_agent_view_of_d2_and_unclassified_is_header_only(level):
    view = agent_view(record(level))
    assert view["title"] == "Letter"
    assert SUMMARY not in str(view)
    assert view["content_allowed"] is False
    assert agent_view(record(level), "D2")["summary"] == SUMMARY


@pytest.mark.parametrize("limit", LEVELS)
def test_level_e_is_empty_for_every_limit(limit):
    assert agent_view(record("E"), limit) == {}
    assert content_allowed(record("E"), limit) is False


def test_companion_files_follow_the_level():
    assert SUMMARY in render_sidecar(record("D1"), base_url="")
    for hidden in (record("D2"), record(None), record("C", is_private=True)):
        text = render_sidecar(hidden, base_url="")
        assert "Letter" in text and SUMMARY not in text
    assert render_sidecar(record("E"), base_url="") is None
    assert "Letter" not in withdrawn_sidecar(record("E"))
    index = render_month_index(2026, 12, [(record("E", ai_metadata='{"title": "Hidden"}'), "x.pdf", None)])
    assert "Hidden" not in index and "x.pdf" not in index


# -- rules and AI -------------------------------------------------------------


@pytest.mark.parametrize(
    ("meta", "level"),
    [
        ({"document_type": "Invoice", "title": "Stromrechnung"}, "B"),
        ({"kommunikationsart": "Werbung", "title": "Angebote der Apotheke"}, "B"),
        ({"title": "Einkommensteuerbescheid 2025"}, "C"),
        ({"title": "Gehaltsabrechnung Mai"}, "C"),
        ({"title": "Kontoauszug 5/2026"}, "D1"),
        ({"title": "Laborbefund"}, "D1"),
        ({"title": "Rechnung", "absender": "Praxis für Psychotherapie"}, "D2"),
        ({"title": "Informationen zu Tadalafil 10 mg", "absender": "Muster-Apotheke"}, "D2"),
        ({"title": "Rechnung", "tags": ["Sexuelle Gesundheit"]}, "D2"),
        ({"title": "Specialist job application"}, "C"),
        ({"title": "Unfallverhütung im Betrieb"}, "C"),
        ({"filename": "2026-01-01_Mahnbescheid_Amtsgericht"}, "D2"),
        ({"title": "Zahlungsaufforderung", "absender": "Muster Inkasso GmbH"}, "D2"),
        ({"title": "Irgendwas"}, "C"),
        ({}, None),
    ],
)
def test_rules(meta, level):
    assert derive_level(meta) == level


def test_ai_only_raises_and_never_sets_e():
    assert parse_ai_level("E") is None
    assert parse_ai_level(" d1 ") == "D1"
    doc = record()
    assert apply_automatic_level(doc, {"title": "Stromrechnung", "document_type": "Invoice"}, "D1")
    assert (doc.protection_level, doc.protection_level_source) == ("D1", "ai_raised")
    assert not apply_automatic_level(doc, {"title": "Stromrechnung", "document_type": "Invoice"}, "A")
    assert doc.protection_level == "D1"
    doc = record()
    apply_automatic_level(doc, {"title": "Kontoauszug"}, "A")
    assert (doc.protection_level, doc.protection_level_source) == ("D1", "derived")


def test_correction_raises_but_does_not_classify():
    doc = record("B", "derived")
    assert raise_from_metadata(doc, {"title": "Kontoauszug"})
    assert doc.protection_level == "D1"
    assert not raise_from_metadata(record(None), {"title": "Kontoauszug"})


def test_prompt_asks_for_the_level_without_e():
    prompt = build_metadata_prompt("text")
    assert "**protection_level**" in prompt
    assert '"E"' not in prompt


# -- rights -------------------------------------------------------------------


def add_file(db, owner="alice", tribe="home", level="C", **extra):
    doc = FileRecord(
        filehash=f"h{db.query(FileRecord).count()}",
        original_filename="a.pdf",
        document_title="Letter",
        local_filename="a.pdf",
        owner_id=owner,
        tenant_id="default",
        tribe_id=tribe,
        file_size=1,
        ocr_text=TEXT,
        ai_metadata=json.dumps({"title": "Letter", "summary": SUMMARY}),
        protection_level=level,
        protection_level_source="derived" if level else None,
        **extra,
    )
    db.add(doc)
    db.commit()
    return doc


@pytest.fixture
def tribes(db_session, monkeypatch):
    """Alice and Bob share a Tribe, Mallory is in another one."""
    for user, tribe in (("alice", "home"), ("bob", "home"), ("mallory", "away")):
        ensure_tribe_membership(db_session, tenant_id="default", tribe_id=tribe, user_id=user, role="member")
    db_session.commit()
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.api.files.queue_sidecar_refresh", MagicMock())
    monkeypatch.setattr("app.api.files.queue_privacy_reconciliation", MagicMock())

    def login(user):
        monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})

    return login


def put_level(client, doc, level):
    return client.put(f"/api/files/{doc.id}/protection-level", json={"level": level})


@pytest.mark.security
def test_everyone_raises_only_the_owner_lowers(client, db_session, tribes):
    doc = add_file(db_session)
    tribes("bob")
    assert put_level(client, doc, "D2").status_code == 200
    assert put_level(client, doc, "C").status_code == 403
    db_session.refresh(doc)
    assert (doc.protection_level, doc.protection_level_source) == ("D2", "manual")
    tribes("alice")
    assert put_level(client, doc, "B").status_code == 200
    assert put_level(client, doc, "F").status_code == 422


def test_unclassified_document_preselects_d2(client, db_session, tribes):
    """Saving without choosing must not open a document that agents treat like D2 so far."""
    doc = add_file(db_session, level=None)
    tribes("alice")
    page = client.get(f"/files/{doc.id}").text
    assert "Not set yet" in page
    assert '<option value="D2" selected>' in page
    assert '<option value="A" selected>' not in page


@pytest.mark.security
def test_member_cannot_lower_an_unclassified_document(client, db_session, tribes):
    doc = add_file(db_session, level=None)
    tribes("bob")
    assert put_level(client, doc, "A").status_code == 403
    assert put_level(client, doc, "D2").status_code == 200


@pytest.mark.security
def test_other_tribe_cannot_see_or_change_the_level(client, db_session, tribes):
    doc = add_file(db_session)
    tribes("mallory")
    assert put_level(client, doc, "E").status_code == 404
    db_session.refresh(doc)
    assert doc.protection_level == "C"


def test_manual_level_survives_processing_again(client, db_session, tribes, monkeypatch):
    doc = add_file(db_session)
    tribes("alice")
    put_level(client, doc, "A")
    monkeypatch.setattr(extract, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    extract._store_protection_level(doc.id, {"title": "Kontoauszug"}, "D2")
    db_session.expire_all()
    assert db_session.get(FileRecord, doc.id).protection_level == "A"


@pytest.mark.security
def test_level_e_ends_sharing_and_stays_private(client, db_session, tribes):
    doc = add_file(db_session)
    db_session.add(SharedLink(token="t" * 20, file_id=doc.id, owner_id="alice"))
    db_session.commit()
    tribes("alice")
    assert put_level(client, doc, "E").json()["still_visible"] is True
    db_session.expire_all()
    assert db_session.get(FileRecord, doc.id).is_private is True
    link = db_session.query(SharedLink).one()
    assert link.is_active is False and link.revoked_at is not None
    assert client.put(f"/api/files/{doc.id}/privacy", json={"is_private": False}).status_code == 409
    assert client.post("/api/shared-links/", json={"file_id": doc.id}).status_code == 409
    share = client.post(f"/api/files/{doc.id}/shares", json={"shared_with_user_id": "bob", "role": "viewer"})
    assert share.status_code == 409
    tribes("bob")
    assert client.get(f"/api/files/{doc.id}").status_code == 404


@pytest.mark.parametrize("path", ["", "/detail"])
@pytest.mark.parametrize(("user", "choices"), [("alice", LEVELS), ("bob", ("D1", "D2", "E"))])
def test_document_pages_show_the_level(client, db_session, tribes, path, user, choices):
    doc = add_file(db_session, level="D1")
    tribes(user)
    page = client.get(f"/files/{doc.id}{path}")
    assert page.status_code == 200
    assert "D1: health and finances</span>" in page.text
    assert "/static/js/protection-level.js" in page.text
    form = page.text.split('id="protection-form"')[1].split("</select>")[0]
    assert [level for level in LEVELS if f'<option value="{level}"' in form] == list(choices)


# -- limited tokens -----------------------------------------------------------


@pytest.fixture
def token(db_session, monkeypatch):
    ensure_tribe_membership(db_session, tenant_id="default", tribe_id="home", user_id="alice", role="member")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind()))

    def make(*scopes):
        plain = generate_api_token()
        db_session.add(
            ApiToken(
                owner_id="alice",
                name="t",
                token_hash=hash_token(plain),
                token_prefix=plain[:12],
                scopes=json.dumps(scopes),
                expires_at=datetime.now(timezone.utc) + timedelta(days=30),
            )
        )
        db_session.commit()
        return {"Authorization": f"Bearer {plain}"}

    return make


@pytest.mark.security
@pytest.mark.parametrize("level", ["D2", None])
def test_limited_token_gets_header_data_only(client, db_session, token, level):
    doc = add_file(db_session, level=level)
    db_session.add(DocumentFact(file_id=doc.id, kind="payment", label="SECRET-LABEL", status="open"))
    db_session.commit()
    limited = token("read", "read_fulltext")
    paths = [f"/api/files/{doc.id}", "/api/files", f"/api/files/{doc.id}/facts", "/api/facts"]
    for path in paths:
        answer = client.get(path, headers=limited)
        assert answer.status_code == 200, path
        assert "SECRET" not in answer.text, path
    for path in ("preview?version=original", "download?version=original"):
        assert client.get(f"/api/files/{doc.id}/{path}", headers=limited).status_code == 403
    assert client.get(f"/api/knowledge/documents/{doc.id}", headers=limited).status_code == 403
    released = token("read", "read_fulltext", "read_sensitive")
    assert client.get(f"/api/knowledge/documents/{doc.id}", headers=released).status_code != 403


@pytest.mark.security
def test_level_e_is_invisible_to_limited_tokens_only(client, db_session, token):
    doc = add_file(db_session, level="E")
    limited = token("read", "read_fulltext", "read_sensitive")
    assert client.get("/api/files", headers=limited).json()["files"] == []
    for path in ("", "/facts", "/preview?version=original", "/download?version=original"):
        assert client.get(f"/api/files/{doc.id}{path}", headers=limited).status_code == 404, path
    assert client.get(f"/api/files/{doc.id}", headers=token("*")).status_code == 200


# -- backfill -----------------------------------------------------------------


@pytest.mark.parametrize("level", ["D2", None])
def test_limited_token_cannot_probe_the_text(client, db_session, token, monkeypatch, level):
    """Search and similarity leave out what the token may not read: a hit alone would tell what the text says."""
    hidden, shown = add_file(db_session, level=level), add_file(db_session, level="B")
    search = MagicMock(return_value={"results": [], "total": 0, "page": 1, "pages": 0, "query": "x"})
    monkeypatch.setattr("app.api.search.search_documents", search)
    monkeypatch.setattr("app.utils.hybrid_search.semantic_candidates", lambda *a, **k: [(hidden.id, 0.9)])
    limited = token("read")
    found = client.get("/api/search?q=diagnosis&mode=semantic", headers=limited).json()
    assert (found["mode"], found["results"]) == ("semantic", [])
    client.get("/api/search?q=diagnosis", headers=limited)
    assert search.call_args.kwargs["file_ids"] == [shown.id]
    client.get("/api/search?q=diagnosis", headers=token("read", "read_sensitive"))
    assert search.call_args.kwargs["file_ids"] == [hidden.id, shown.id]
    assert client.get(f"/api/files/{hidden.id}/similar", headers=limited).status_code == 403


def test_contract_with_a_level_e_document_is_hidden_from_limited_tokens(client, db_session, token):
    doc = add_file(db_session, level="E")
    contract = Contract(owner_id="alice", provider="SECRET-PROVIDER", provider_key="secret", status="active")
    db_session.add(contract)
    db_session.flush()
    db_session.add(ContractDocument(contract_id=contract.id, file_id=doc.id))
    db_session.commit()
    assert client.get("/api/contracts", headers=token("read")).json()["contracts"] == []
    assert len(client.get("/api/contracts", headers=token("*")).json()["contracts"]) == 1


@pytest.mark.parametrize(
    ("answer", "level"),
    [("D1", "D1"), ("**c**.", "C"), ("Level: D2", "D2"), ("B or C", None), ("E", None), ("", None), (None, None)]
    + [("A classification cannot be determined.", None), ("D1 or d2", None), ("Not sure, maybe B", None)],
)
def test_parse_answer(answer, level):
    assert protection_ai.parse_answer(answer) == level


def test_question_sends_text_only_without_description():
    assert TEXT not in str(protection_ai.build_messages(record()))
    assert TEXT in str(protection_ai.build_messages(record(ai_metadata='{"title": "Letter"}')))
    assert protection_ai.build_messages(record(ai_metadata=None, ocr_text="")) is None


def test_no_question_when_ai_is_off(monkeypatch):
    monkeypatch.setattr(protection_ai, "ai_enabled_for_file", lambda file_id: False)
    ask = MagicMock()
    monkeypatch.setattr(protection_ai, "ask_model", ask)
    assert protection_ai.suggest_level(record(), "standard") is None
    ask.assert_not_called()


@pytest.fixture
def run(db_session, monkeypatch):
    monkeypatch.setattr(backfill, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    monkeypatch.setattr(backfill, "queue_sidecar_refresh", MagicMock())
    monkeypatch.setattr(backfill, "BATCH_SIZE", 2)
    monkeypatch.setattr(backfill, "_redis", MagicMock())

    def start(suggest, **kwargs):
        with (
            patch.object(backfill, "suggest_level", side_effect=suggest),
            patch.object(backfill.run_protection_backfill, "delay") as delay,
        ):
            result = backfill.run_protection_backfill.run(**kwargs)
        db_session.expire_all()
        return result, delay

    return start


def test_backfill_goes_in_batches_and_keeps_classified_documents(db_session, run):
    docs = [add_file(db_session, level=level) for level in (None, None, None, "A")]
    result, delay = run(lambda *a: ("D1", "m"), days=90, limit=3)
    assert result["stored"] == 2
    assert [doc.protection_level for doc in docs] == [None, "D1", "D1", "A"]
    delay.assert_called_once_with(days=90, limit=1, level="standard", before_id=docs[1].id, failures=0)
    result, delay = run(lambda *a: ("D1", "m"), days=90, limit=1, before_id=docs[1].id)
    assert result["stored"] == 1
    delay.assert_not_called()


def test_backfill_leaves_unusable_answers_unclassified_and_uses_rules_without_ai(db_session, run):
    unclear, rules = add_file(db_session, level=None), add_file(db_session, level=None)
    result, _ = run(lambda doc, level: (None, "m") if doc.id == unclear.id else None)
    assert (result["unclear"], result["rules"]) == (1, 1)
    assert unclear.protection_level is None
    assert (rules.protection_level, rules.protection_level_source) == ("C", "derived")


def test_backfill_stops_after_failures_in_a_row_even_with_documents_the_rules_decide(db_session, run, monkeypatch):
    monkeypatch.setattr(backfill, "MAX_FAILURES", 3)
    docs = [add_file(db_session, level=None) for _ in range(6)]
    without_ai = docs[4].id

    def down(doc, level):
        if doc.id == without_ai:
            return None
        raise RuntimeError("down")

    result, delay = run(down)
    assert result["stopped"] is False and (result["failed"], result["rules"]) == (1, 1)
    again = delay.call_args.kwargs
    assert again["failures"] == 1
    result, delay = run(down, **again)
    assert result["stopped"] is True and result["last_id"] == docs[2].id
    delay.assert_not_called()


def test_backfill_writes_each_month_index_once(db_session, run):
    docs = [add_file(db_session, level=None) for _ in range(2)]
    run(lambda *a: ("C", "m"))
    calls = backfill.queue_sidecar_refresh.call_args_list
    assert [call.args[0] for call in calls] == [doc.id for doc in docs]
    assert [call.kwargs["index"] for call in calls] == [True, False]


def test_only_one_backfill_at_a_time(client, db_session, monkeypatch):
    monkeypatch.setattr("app.auth.require_admin", lambda request: {"is_admin": True})
    doc = add_file(db_session, level=None)
    url = "/api/admin/protection-backfill"
    assert client.post(url, json={"before_id": doc.id}).json()["documents"] == 0
    with (
        patch("app.api.protection_backfill.claim_run", return_value=False),
        patch("app.api.protection_backfill.run_protection_backfill.delay") as delay,
    ):
        assert client.post(url, json={"apply": True}).status_code == 409
        delay.assert_not_called()


def test_admin_api_counts_first_and_compares_without_storing(client, db_session, monkeypatch):
    monkeypatch.setattr("app.auth.require_admin", lambda request: {"is_admin": True})
    todo, done = add_file(db_session, level=None), add_file(db_session, level="B")
    add_file(db_session, level="E")
    url = "/api/admin/protection-backfill"
    with (
        patch("app.api.protection_backfill.claim_run", return_value=True),
        patch("app.api.protection_backfill.run_protection_backfill.delay") as delay,
    ):
        delay.return_value.id = "t"
        assert client.post(url, json={}).json()["documents"] == 1
        delay.assert_not_called()
        assert client.post(url, json={"apply": True}).json()["started"] is True
        delay.assert_called_once_with(days=90, limit=500, level="standard", before_id=None)
    assert client.get(f"{url}/progress").json()["all"] == {"none": 1, "B": 1, "E": 1}
    with patch("app.api.protection_backfill.suggest_level", return_value=("D1", "big")):
        items = client.post(f"{url}/compare", json={"model": "big"}).json()["items"]
    assert items == [{"id": done.id, "stored": "B", "rules": "C", "compare": "D1", "model": "big"}]
    db_session.expire_all()
    assert (todo.protection_level, done.protection_level) == (None, "B")


@pytest.mark.security
def test_admin_api_is_closed_to_members(client, db_session, tribes):
    tribes("bob")
    url = "/api/admin/protection-backfill"
    assert client.post(url, json={"apply": True}).status_code == 403
    assert client.post(f"{url}/compare", json={}).status_code == 403
    assert client.get(f"{url}/progress").status_code == 403


# -- companion files already delivered ----------------------------------------


def test_only_delivered_companion_files_are_taken_back(db_session):
    from app.tasks.agent_sidecar import _was_written

    doc = add_file(db_session, level="E")
    assert not _was_written(db_session, doc.id, "agent_sidecar_1")
    db_session.add(FileProcessingStep(file_id=doc.id, step_name="agent_sidecar_1", status="success"))
    db_session.commit()
    assert _was_written(db_session, doc.id, "agent_sidecar_1")


def test_withdrawal_is_tried_again_until_it_worked(db_session, monkeypatch):
    from app.tasks import agent_sidecar

    monkeypatch.setattr(agent_sidecar, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    monkeypatch.setattr(agent_sidecar, "_load_destination", lambda db, integration_id: (object(), {}))
    waiting, done, other = (add_file(db_session, level=level) for level in ("E", "E", "C"))
    for doc, status in ((waiting, "failure"), (done, agent_sidecar.WITHDRAWN), (other, "success")):
        db_session.add(FileProcessingStep(file_id=doc.id, step_name="agent_sidecar_4", status=status))
    db_session.commit()
    with patch.object(agent_sidecar.deliver_agent_sidecar, "delay") as delay:
        assert agent_sidecar.withdraw_agent_sidecars.run() == {"queued": 1}
    delay.assert_called_once_with(waiting.id, 4)


# -- level E does not leak through copies, old shares and recipients ------------------


def share(db, doc, user):
    db.add(FileShare(file_id=doc.id, owner_id=doc.owner_id, shared_with_user_id=user, role="viewer"))
    db.commit()


@pytest.mark.security
def test_old_share_does_not_show_tax_entries_of_private_documents(client, db_session, tribes):
    from app.utils.tax_folder import visible_rows

    open_doc, private, locked = (
        add_file(db_session, level="C"),
        add_file(db_session, level="C", is_private=True),
        add_file(db_session, level="E", is_private=True),
    )
    for doc in (open_doc, private, locked):
        share(db_session, doc, "bob")
        db_session.add(TaxItem(file_id=doc.id, owner_id="alice", tax_year=2026, category="other", status="confirmed"))
    db_session.commit()
    assert [rec.id for _, rec in visible_rows(db_session, "bob")] == [open_doc.id]
    assert len(visible_rows(db_session, "alice")) == 3


@pytest.mark.security
def test_level_e_goes_to_nobody_else(db_session, tribes):
    from app.utils.document_recipients import delivery_recipients
    from app.utils.tribe_inbox import assign

    doc = add_file(db_session, level="C")
    db_session.add(DocumentRecipient(file_id=doc.id, user_id="bob", tribe_id=doc.tribe_id, reason="carveout"))
    db_session.commit()
    assert delivery_recipients(db_session, doc.id) == ["bob"]
    doc.protection_level = "E"
    db_session.commit()
    assert delivery_recipients(db_session, doc.id) == []
    inbox = add_file(db_session, level="E", is_private=True, tribe_intake=True, assignment_pending=True)
    assert assign(db_session, inbox, audience="person", people=["alice", "bob"], reason="inbox") == ["alice"]
    db_session.commit()
    assert db_session.query(DocumentRecipient).filter_by(file_id=inbox.id).count() == 0


@pytest.mark.security
def test_copies_keep_level_and_privacy(db_session, tribes):
    from app.services.document_merge import protect_new_file

    page, locked = add_file(db_session, level="B"), add_file(db_session, level="E", is_private=True)
    locked.protection_level_source = "manual"
    db_session.add(
        DocumentMergeProposal(
            owner_id="alice",
            first_file_id=page.id,
            merge_key="k",
            file_ids=json.dumps([page.id, locked.id]),
            status="applied",
            merger_version=1,
            merged_filehash="merged",
        )
    )
    db_session.commit()

    def new(**extra):
        doc = FileRecord(filehash="x", owner_id="alice", is_private=False, local_filename="", file_size=1)
        for key, value in extra.items():
            setattr(doc, key, value)
        protect_new_file(db_session, doc)
        return doc.protection_level, doc.protection_level_source, doc.is_private

    assert new(filehash="merged") == ("E", "manual", True)
    assert new(filehash="merged", owner_id="bob") == (None, None, False)
    assert new(split_parent_id=locked.id) == ("E", "manual", True)
    # The automatic level of a stack says nothing about one part of it.
    assert new(split_parent_id=page.id) == (None, None, False)


@pytest.mark.security
def test_level_e_needs_an_owner(client, db_session, tribes, monkeypatch):
    doc = add_file(db_session, owner=None)
    monkeypatch.setattr(settings, "unowned_docs_visible_to_all", True)
    tribes("bob")
    assert put_level(client, doc, "D2").status_code == 200
    assert put_level(client, doc, "E").status_code == 409


@pytest.mark.security
def test_tax_note_is_withheld_from_limited_tokens(client, db_session, token):
    doc = add_file(db_session, level="D2")
    db_session.add(TaxItem(file_id=doc.id, owner_id="alice", tax_year=2026, category="health", note=TEXT, reason=TEXT))
    db_session.commit()
    for path in (f"/api/files/{doc.id}/tax-items", "/api/tax-items"):
        answer = client.get(path, headers=token("read", "tax:read"))
        assert answer.json()["items"][0]["category"] == "health"
        assert TEXT not in answer.text
        assert TEXT in client.get(path, headers=token("read", "tax:read", "read_sensitive")).text
