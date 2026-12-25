"""Matters (#1936) with a database: linking, the question, a person's choice, owners, Tribes and older letters."""

import datetime as dt
import json
import re
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.api.api_tokens import generate_api_token, hash_token
from app.config import settings
from app.models import (
    ApiToken,
    AttentionItem,
    Contract,
    DocumentFact,
    DocumentReference,
    FileRecord,
    Matter,
    MatterDocument,
    SentLetter,
    Tenant,
    Tribe,
    TribeMembership,
)
from app.services import matters
from app.utils.attention_items import KIND_MATTER, answer_question, describe
from app.utils.decision_cards import card_details
from app.utils.token_scopes import ROUTE_SCOPES
from app.utils.tribe_scope import ensure_tribe_membership

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "matters" / "ten_matters.json").read_text("utf-8"))
TODAY = dt.date.today()
TRIBE = "family"


@pytest.fixture
def people(db_session: Session, monkeypatch) -> dict[str, str]:
    """Anna and Ben share a Tribe, Carla is in another one. Returns who is signed in under ``me``."""
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add_all(
        [Tribe(id=TRIBE, tenant_id="default", name="A"), Tribe(id="other", tenant_id="default", name="B")]
    )
    db_session.flush()
    for user, tribe in (("anna", TRIBE), ("ben", TRIBE), ("carla", "other")):
        db_session.add(TribeMembership(tenant_id="default", tribe_id=tribe, user_id=user, role="member"))
    db_session.commit()
    signed_in = {"me": "anna"}
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    for module in ("app.utils.user_scope", "app.services.matters"):
        monkeypatch.setattr(f"{module}.get_current_owner_id", lambda request: signed_in["me"])
    return signed_in


def _letter(
    db: Session,
    text: str,
    *,
    owner: str | None = "anna",
    sender: str = "Muster GmbH",
    day: dt.date | None = None,
    cents: int | None = None,
    attach: bool = True,
    **extra: object,
) -> FileRecord:
    day = day or TODAY
    metadata = {"absender": sender, "date": day.isoformat(), "document_type": extra.pop("kind", "Brief")}
    record = FileRecord(
        **{
            "filehash": "h",
            "original_filename": "brief.pdf",
            "local_filename": "brief.pdf",
            "document_title": text[:30],
            "file_size": 1,
            "owner_id": owner,
            "tenant_id": "default",
            "tribe_id": TRIBE,
            "is_private": False,
            "protection_level": "B",
            "ocr_text": text,
            "ai_metadata": json.dumps({**metadata, **extra.pop("metadata", {})}),
            **extra,
        }
    )
    db.add(record)
    db.commit()
    if cents:
        db.add(DocumentFact(file_id=record.id, owner_id=owner, kind="payment_due", label="x", amount_cents=cents))
        db.commit()
    if attach:
        matters.attach(db, record)
        db.commit()
    return record


def _invoice(db: Session, **values: object) -> FileRecord:
    return _letter(db, "Rechnungsnummer: RE-2026-471", **{"day": TODAY - dt.timedelta(days=20), **values})


def _reminder(db: Session, **values: object) -> FileRecord:
    return _letter(db, "Mahnung zu Rechnung Nr. RE 2026/471", **values)


def _matter_id(db: Session, record: FileRecord) -> int | None:
    matter = matters.linked_matter(db, record.id)
    return matter.id if matter else None


def _question(db: Session) -> AttentionItem:
    return db.query(AttentionItem).filter_by(kind=KIND_MATTER, state="open").one()


# -- linking ------------------------------------------------------------------


@pytest.mark.integration
def test_an_invoice_and_its_reminder_join(db_session: Session) -> None:
    invoice = _invoice(db_session)
    assert _matter_id(db_session, invoice) is None and db_session.query(Matter).count() == 0
    reminder = _reminder(db_session)
    matter = matters.linked_matter(db_session, invoice.id)
    assert matter is not None and matter.id == _matter_id(db_session, reminder)
    assert (matter.state, matter.owner_id, matter.title) == ("open", "anna", "Muster GmbH, RE 2026/471")
    link = db_session.query(MatterDocument).filter_by(file_id=reminder.id).one()
    assert json.loads(link.reason) == {"rule": "number", "numbers": ["RE 2026/471"]}
    assert db_session.query(AttentionItem).count() == 0


@pytest.mark.integration
def test_two_senders_or_two_owners_with_one_number_do_not_join(db_session: Session) -> None:
    _invoice(db_session)
    _invoice(db_session, sender="Fahrradladen Speiche")
    _reminder(db_session, owner="ben")
    _reminder(db_session, owner=None)
    assert db_session.query(Matter).count() == 0 and db_session.query(AttentionItem).count() == 0


@pytest.mark.integration
@pytest.mark.parametrize("case", FIXTURE["matters"] + FIXTURE["traps"], ids=lambda case: str(case["id"]))
def test_the_invented_letters_end_in_the_right_matters(db_session: Session, case: dict) -> None:
    records: dict[str, FileRecord] = {}
    for row in case["letters"]:
        record = records[row["id"]] = _letter(
            db_session,
            row["text"],
            owner=row["owner"],
            sender=row["sender"],
            day=dt.date.fromisoformat(row["date"]),
            cents=row.get("amount_cents"),
            kind=row["type"],
            attach=False,
        )
        expected = case["expected"][row["id"]]
        if reply_to := row.get("reply_to"):
            matters.bring_together(db_session, record, records[reply_to])
        else:
            assert matters.attach(db_session, record).do == expected["do"], row["id"]
        db_session.commit()
        if expected["do"] in ("start", "join"):
            together = {_matter_id(db_session, records[key]) for key in (row["id"], *expected["with"])}
            assert len(together) == 1 and None not in together, row["id"]
        else:
            assert _matter_id(db_session, record) is None, row["id"]
        assert bool(matters.hint_for(db_session, record)) >= bool(expected.get("hint")), row["id"]


@pytest.mark.integration
def test_the_number_of_a_contract_links_nothing(db_session: Session) -> None:
    db_session.add(
        Contract(owner_id="anna", provider="M", provider_key="m", reference="RE 2026 471", reference_key="re2026471")
    )
    _invoice(db_session)
    _reminder(db_session)
    assert db_session.query(Matter).count() == 0


@pytest.mark.integration
def test_an_account_statement_links_nothing_by_the_numbers_it_quotes(db_session: Session) -> None:
    text = "Rate Darlehen AZ 4711008150, Handwerker Re. Nr. R2026471"
    first = _letter(db_session, text, sender="Bank", kind="Account Statement", day=TODAY - dt.timedelta(days=30))
    second = _letter(db_session, text, sender="Bank", kind="Kontoauszug")
    invoice = _letter(db_session, "Rechnungsnummer: R2026471", sender="Handwerker")
    assert [_matter_id(db_session, record) for record in (first, second, invoice)] == [None, None, None]
    assert {row.file_id for row in db_session.query(DocumentReference)} == {invoice.id}
    assert db_session.query(AttentionItem).filter_by(kind=KIND_MATTER).count() == 0


@pytest.mark.integration
def test_copies_and_letters_without_a_person_stay_out(db_session: Session) -> None:
    _invoice(db_session)
    for values in ({"is_duplicate": True}, {"assignment_pending": True}, {"deleted_at": dt.datetime.now(dt.UTC)}):
        record = _reminder(db_session, attach=False, **values)
        assert matters.attach(db_session, record).do == "none"
    assert db_session.query(Matter).count() == 0


@pytest.mark.integration
def test_a_stack_that_was_split_makes_way_for_its_letters(db_session: Session) -> None:
    earlier = TODAY - dt.timedelta(days=9)
    letter = _letter(db_session, "Aktenzeichen: UKE-2026-4711", sender="Uniklinik", day=earlier)
    stack = _letter(db_session, "Unterlagen. Uniklinik, Aktenzeichen: UKE-2026-4711", sender="Marienkrankenhaus")
    question = _question(db_session)
    assert question.file_id == stack.id
    part = _letter(db_session, "Aktenzeichen: UKE-2026-4711", sender="Uniklinik", split_parent_id=stack.id)
    db_session.refresh(question)
    assert question.state == "obsolete"
    assert _matter_id(db_session, part) == _matter_id(db_session, letter) is not None
    assert not matters.takes_part(db_session, stack)
    assert matters.attach(db_session, stack).do == "none"  # also when the stack is processed again
    later = _letter(db_session, "Aktenzeichen: UKE-2026-4711", sender="Marienkrankenhaus")
    assert _matter_id(db_session, later) is None and _matter_id(db_session, stack) is None


def test_a_linked_stack_leaves_the_matter_when_its_letters_arrive(db_session: Session) -> None:
    invoice, stack = _invoice(db_session), _reminder(db_session)
    assert _matter_id(db_session, stack) is not None
    part = _reminder(db_session, split_parent_id=stack.id, day=TODAY - dt.timedelta(days=1))
    assert _matter_id(db_session, stack) is None
    assert _matter_id(db_session, part) == _matter_id(db_session, invoice) is not None


def test_a_letter_is_in_one_matter_at_most(db_session: Session) -> None:
    invoice = _invoice(db_session)
    _reminder(db_session)
    second = Matter(owner_id="anna", title="x")
    db_session.add(second)
    db_session.flush()
    db_session.add(MatterDocument(matter_id=second.id, file_id=invoice.id))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


@pytest.mark.integration
def test_the_pipeline_links_a_letter_before_its_details_are_stored(db_session: Session, monkeypatch) -> None:
    from app.tasks.extract_metadata_with_gpt import _attach_matter

    monkeypatch.setattr("app.tasks.extract_metadata_with_gpt.SessionLocal", lambda: nullcontext(db_session))

    first = _letter(db_session, "", attach=False, metadata={"absender": None})
    second = _letter(db_session, "", attach=False, metadata={"absender": None})
    details = {"absender": "Muster GmbH", "date": TODAY.isoformat()}
    _attach_matter(first.id, {**details, "document_type": "Rechnung"}, "Rechnungsnummer: RE-2026-471")
    _attach_matter(second.id, {**details, "document_type": "Mahnung"}, "Rechnungsnummer: RE-2026-471")
    assert _matter_id(db_session, first) == _matter_id(db_session, second) is not None
    with patch("app.tasks.extract_metadata_with_gpt.attach_matter", side_effect=RuntimeError):
        _attach_matter(second.id, details, "x")  # never stops the pipeline


# -- the question -------------------------------------------------------------


def _collector(db: Session, **values: object) -> FileRecord:
    text = "Auftraggeberin: Muster GmbH\nRechnungsnummer RE-2026-471\nAktenzeichen: NI-554421/26"
    return _letter(db, text, sender="Nordlicht Inkasso", **values)


@pytest.mark.integration
def test_yes_puts_both_letters_together(db_session: Session) -> None:
    invoice, letter = _invoice(db_session), _collector(db_session)
    item = _question(db_session)
    assert (item.owner_id, item.file_id) == ("anna", letter.id) and db_session.query(Matter).count() == 0
    assert "Rechnungsnummer: RE-2026-471" not in item.question  # the stored question goes to webhooks
    question, options = describe(db_session, item, "en")
    assert "Rechnungsnummer: RE-2026-471" in question and [o["key"] for o in options] == ["matter_yes", "matter_no"]
    card = card_details(db_session, item, letter, "en")
    assert "RE-2026-471" in card.background and set(card.consequences) == {"matter_yes", "matter_no"}
    answer_question(db_session, item.id, "matter_yes", "anna", "web")
    assert _matter_id(db_session, invoice) == _matter_id(db_session, letter) is not None
    assert item.state == "answered"


@pytest.mark.integration
def test_no_is_remembered_for_the_number_and_the_sender(db_session: Session) -> None:
    _invoice(db_session)
    letter = _collector(db_session)
    answer_question(db_session, _question(db_session).id, "matter_no", "anna", "web")
    matters.attach(db_session, letter)  # processed again
    again = _letter(db_session, "Muster GmbH, Rechnungsnummer RE-2026-471", sender="Nordlicht Inkasso")
    assert _matter_id(db_session, letter) is None and _matter_id(db_session, again) is None
    assert db_session.query(AttentionItem).filter_by(state="open").count() == 0
    # The sender's own file number still connects its letters, and the first sender's reminder still joins.
    last = _letter(
        db_session, "Aktenzeichen NI-554421/26", sender="Nordlicht Inkasso", day=TODAY - dt.timedelta(days=1)
    )
    assert _matter_id(db_session, last) == _matter_id(db_session, letter) is not None
    assert _matter_id(db_session, _reminder(db_session)) not in (None, _matter_id(db_session, letter))


@pytest.mark.integration
def test_a_number_from_long_ago_is_asked_about(db_session: Session) -> None:
    _invoice(db_session, day=TODAY - dt.timedelta(days=300))
    _reminder(db_session)
    assert db_session.query(Matter).count() == 0 and _question(db_session)


@pytest.mark.integration
def test_a_letter_that_fits_two_matters_asks_which(db_session: Session) -> None:
    first, second = _invoice(db_session), _invoice(db_session, day=TODAY - dt.timedelta(days=19))
    third = _letter(db_session, "Schadennummer: S-778812")
    matters.take_out(db_session, second)
    matters.bring_together(db_session, second, third)
    db_session.commit()
    matters.bring_together(db_session, first, _letter(db_session, "Allgemeines", sender="Muster"))
    db_session.commit()
    letter = _reminder(db_session)
    item = _question(db_session)
    question, options = describe(db_session, item, "de")
    assert question.startswith("Zu welchem Vorgang") and len(options) == 3
    titles = {matters.linked_matter(db_session, r.id).title for r in (first, second)}
    assert {option["label"] for option in options[:2]} == titles
    assert not titles & {option["label"] for option in json.loads(item.options)}
    hidden = describe(db_session, item, "de", hide_title=True)[1]
    assert [option["label"] for option in hidden[:2]] == ["Vorgang 1", "Vorgang 2"]
    chosen = json.loads(item.context)["matters"][1]
    answer_question(db_session, item.id, "matter_2", "anna", "web")
    assert _matter_id(db_session, letter) == chosen


@pytest.mark.integration
def test_a_sensitive_earlier_letter_is_not_named_in_the_question(db_session: Session) -> None:
    _invoice(db_session, protection_level="D2")
    letter = _collector(db_session)
    item = _question(db_session)
    assert "Rechnungsnummer: RE-2026-471" not in describe(db_session, item, "en")[0]
    assert "Rechnungsnummer: RE-2026-471" in card_details(db_session, item, letter, "en").background


@pytest.mark.integration
def test_at_most_five_questions_are_open_and_the_next_waits(db_session: Session) -> None:
    for number in range(6):
        reference = f"Rechnungsnummer AB-10{number}77"
        _letter(db_session, reference)
        _letter(db_session, f"Muster GmbH {reference}", sender="Nordlicht Inkasso")
    questions = db_session.query(AttentionItem).filter_by(kind=KIND_MATTER, state="open")
    assert questions.count() == 5
    assert matters.ask_waiting(db_session) == 1 and questions.count() == 5
    answer_question(db_session, questions.first().id, "matter_no", "anna", "web")
    assert questions.count() == 4
    matters.ask_waiting(db_session)
    assert questions.count() == 5 and matters.ask_waiting(db_session) == 0


# -- a person's choice, and states --------------------------------------------


@pytest.mark.integration
def test_a_manual_choice_survives_reprocessing(db_session: Session, client: TestClient, people) -> None:
    invoice, reminder = _invoice(db_session), _reminder(db_session)
    matter_id = _matter_id(db_session, invoice)
    assert client.put(f"/api/files/{reminder.id}/matter", json={}).json()["matter"] is None
    matters.attach(db_session, reminder)
    matters.attach(db_session, invoice)
    db_session.commit()
    assert _matter_id(db_session, reminder) is None and _matter_id(db_session, invoice) == matter_id
    later = _reminder(db_session)
    assert _matter_id(db_session, later) == matter_id and _matter_id(db_session, reminder) is None

    other = _letter(db_session, "Allgemeines")
    moved = client.put(f"/api/files/{later.id}/matter", json={"with_file_id": other.id}).json()["matter"]
    assert moved["id"] == matter_id and {letter["file_id"] for letter in moved["letters"]} == {
        invoice.id,
        later.id,
        other.id,
    }
    back = client.put(f"/api/files/{reminder.id}/matter", json={"matter_id": matter_id}).json()["matter"]
    assert reminder.id in {letter["file_id"] for letter in back["letters"]}
    assert client.put(f"/api/files/{later.id}/matter", json={"matter_id": 1, "with_file_id": 1}).status_code == 422


@pytest.mark.integration
def test_two_matters_become_one_when_a_person_says_so(db_session: Session) -> None:
    pairs = []
    for number in ("AB-10177", "AB-10277"):
        text = f"Rechnungsnummer {number}"
        pairs.append(
            [_letter(db_session, text, day=TODAY - dt.timedelta(days=9)), _letter(db_session, f"Mahnung {text}")]
        )
    matters.bring_together(db_session, pairs[0][0], pairs[1][0])
    db_session.commit()
    assert db_session.query(Matter).count() == 1
    assert len({_matter_id(db_session, record) for pair in pairs for record in pair}) == 1


@pytest.mark.integration
def test_quiet_matters_close_and_can_be_opened_again(db_session: Session, client: TestClient, people) -> None:
    old = TODAY - dt.timedelta(days=200)
    invoice = _invoice(db_session, day=old, cents=48000)
    _reminder(db_session, day=old + dt.timedelta(days=30))
    matter = matters.linked_matter(db_session, invoice.id)
    assert matters.close_quiet(db_session) == 0  # the payment is still open
    db_session.query(DocumentFact).update({"status": "done"})
    matter.state = "waiting"
    db_session.commit()
    assert matters.close_quiet(db_session) == 0  # never from waiting
    matter.state = "open"
    db_session.commit()
    assert matters.close_quiet(db_session) == 1
    db_session.commit()
    assert (matter.state, matter.done_reason, matter.state_source) == ("done", "quiet", "rule")

    assert client.patch(f"/api/matters/{matter.id}", json={"state": "open"}).json()["done_reason"] is None
    assert matters.close_quiet(db_session) == 0
    assert matters.close_quiet(db_session, TODAY + dt.timedelta(days=91)) == 1


@pytest.mark.integration
def test_a_new_letter_opens_a_matter_and_an_old_one_does_not(db_session: Session, client: TestClient, people) -> None:
    invoice = _invoice(db_session)
    _reminder(db_session, day=TODAY - dt.timedelta(days=5))
    matter = matters.linked_matter(db_session, invoice.id)
    url = f"/api/matters/{matter.id}"
    assert client.patch(url, json={"state": "done"}).json()["done_reason"] == "user"
    _reminder(db_session, day=TODAY - dt.timedelta(days=100))
    assert matter.state == "done"
    _reminder(db_session)
    assert (matter.state, matter.state_source, matter.done_reason) == ("open", "rule", None)

    assert client.patch(url, json={"state": "waiting"}).status_code == 422
    until = (TODAY + dt.timedelta(days=14)).isoformat()
    assert client.patch(url, json={"state": "waiting", "waiting_until": until}).json()["waiting_until"] == until
    _reminder(db_session, day=TODAY - dt.timedelta(days=1))
    assert (matter.state, matter.waiting_until) == ("open", None)


@pytest.mark.integration
def test_a_posted_letter_belongs_to_its_recipient(db_session: Session) -> None:
    _letter(db_session, "Aktenzeichen: 63-1/2025-0042", sender="Bauamt", day=TODAY - dt.timedelta(days=5))
    reply = _letter(
        db_session, "Ihr Az. 63-1/2025-0042", sender="Anna", metadata={"empfaenger": "Bauamt"}, attach=False
    )
    common = {"owner_id": "anna", "title": "x", "provider": "p", "options": "{}", "pages": 1, "sha256": "x"}
    db_session.add(
        SentLetter(
            **common, file_id=reply.id, reference="r", status="sent", is_test=False, created_at=dt.datetime.now(dt.UTC)
        )
    )
    db_session.commit()
    assert matters.attach(db_session, reply).do == "start"
    assert db_session.query(MatterDocument).filter_by(file_id=reply.id).one().direction == "out"


# -- owners and Tribes --------------------------------------------------------


@pytest.mark.integration
def test_others_see_a_matter_only_with_every_letter(db_session: Session, client: TestClient, people) -> None:
    invoice, reminder = _invoice(db_session), _reminder(db_session)
    url = f"/api/matters/{_matter_id(db_session, invoice)}"

    def sees(person: str) -> bool:
        people["me"] = person
        listed = client.get("/api/matters").json()["matters"]
        shown = client.get(url).status_code == 200
        of_letter = client.get(f"/api/files/{invoice.id}/matter").json().get("matter")
        assert bool(listed) == shown == bool(of_letter)
        return shown

    assert sees("anna") and sees("ben") and not sees("carla")
    people["me"] = "ben"
    assert client.get(url).json()["is_owner"] is False
    assert client.patch(url, json={"state": "done"}).status_code == 404
    assert client.put(f"/api/files/{invoice.id}/matter", json={}).status_code == 404

    reminder.is_private = True
    db_session.commit()
    assert sees("anna") and not sees("ben") and not sees("carla")
    people["me"] = "ben"
    assert client.get(f"/api/files/{invoice.id}/matter").json() == {"matter": None, "hint": None}

    reminder.is_private = False
    reminder.deleted_at = dt.datetime.now(dt.UTC)
    db_session.commit()
    assert sees("anna") and not sees("ben")
    people["me"] = "anna"
    assert [letter["file_id"] for letter in client.get(url).json()["letters"]] == [invoice.id]


@pytest.mark.integration
def test_a_letter_cannot_be_put_into_the_matter_of_somebody_else(
    db_session: Session, client: TestClient, people
) -> None:
    invoice = _invoice(db_session)
    _reminder(db_session)
    own = _letter(db_session, "Allgemeines", owner="ben")
    people["me"] = "ben"
    url = f"/api/files/{own.id}/matter"
    assert client.put(url, json={"matter_id": _matter_id(db_session, invoice)}).status_code == 404
    assert client.put(url, json={"with_file_id": invoice.id}).status_code == 404


@pytest.mark.integration
def test_a_new_owner_takes_the_letter_out_and_looks_again(db_session: Session, people) -> None:
    from app.utils.document_transfer import transfer

    invoice, reminder = _invoice(db_session), _reminder(db_session)
    bens = _invoice(db_session, owner="ben")
    transfer(
        db_session,
        [reminder],
        actor_id="anna",
        tribe=db_session.query(Tribe).filter_by(id=TRIBE).one(),
        target_id="ben",
        visibility="private",
    )
    db_session.commit()
    assert _matter_id(db_session, reminder) == _matter_id(db_session, bens) != _matter_id(db_session, invoice)
    assert db_session.query(MatterDocument).filter_by(file_id=reminder.id).count() == 1
    assert {row.owner_id for row in db_session.query(DocumentReference).filter_by(file_id=reminder.id)} == {"ben"}


@pytest.mark.integration
def test_a_letter_from_the_shared_intake_joins_once_its_person_is_known(db_session: Session, people) -> None:
    from app.utils.tribe_inbox import assign

    bens = _invoice(db_session, owner="ben")
    letter = _reminder(db_session, tribe_intake=True, assignment_pending=True)
    assert _matter_id(db_session, letter) is None
    assign(db_session, letter, audience="person", people=["ben"], reason="manual")
    db_session.commit()
    assert _matter_id(db_session, letter) == _matter_id(db_session, bens) is not None


@pytest.mark.integration
def test_without_accounts_the_one_person_sees_everything(db_session: Session, client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    invoice = _invoice(db_session, owner=None)
    _reminder(db_session, owner=None)
    listed = client.get("/api/matters").json()["matters"]
    assert [matter["id"] for matter in listed] == [_matter_id(db_session, invoice)] and listed[0]["is_owner"]


@pytest.mark.integration
def test_deleted_letters_leave_nothing_behind(db_session: Session) -> None:
    from app.utils.trash import delete_permanently

    records = [_invoice(db_session), _reminder(db_session)]
    with patch("app.utils.trash._drop_from_search"):
        delete_permanently(db_session, records)
    assert db_session.query(MatterDocument).count() == db_session.query(DocumentReference).count() == 0
    db_session.query(Matter).update({"created_at": dt.datetime.now(dt.UTC) - dt.timedelta(days=2)})
    assert matters.drop_empty(db_session) == 1


# -- older letters ------------------------------------------------------------


@pytest.mark.integration
def test_older_letters_are_only_linked_with_the_switch_on(db_session: Session, monkeypatch, people) -> None:
    from app.cli import cli

    reminder = _reminder(db_session, attach=False)  # came in before the invoice, but is the later letter
    invoice = _invoice(db_session, attach=False)
    _invoice(db_session, owner="ben", attach=False)
    ids = {reminder.id, invoice.id}
    call = ["matters-link", "--owner", "anna"]
    with patch("app.cli._get_token", return_value="t"), patch("app.database.SessionLocal", lambda: db_session):
        trial = json.loads(CliRunner().invoke(cli, call).output)
        assert trial["dry_run"] and trial["counts"]["start"] == 1 and trial["letters"] == 2
        assert set(trial["matters"][0]["letters"]) == ids
        assert db_session.query(Matter).count() == db_session.query(DocumentReference).count() == 0
        assert CliRunner().invoke(cli, [*call, "--apply"]).exit_code != 0
        monkeypatch.setattr(settings, "matters_backfill_enabled", True)
        assert json.loads(CliRunner().invoke(cli, [*call, "--apply"]).output)["counts"]["start"] == 1
        again = json.loads(CliRunner().invoke(cli, [*call, "--apply"]).output)
        assert again["counts"]["none"] == 2
        assert CliRunner().invoke(cli, ["matters-link", "--owner", "ben"]).exit_code != 0
    assert db_session.query(Matter).count() == 1
    assert {link.file_id for link in db_session.query(MatterDocument)} == ids


@pytest.mark.integration
def test_the_days_count_from_the_date_on_the_letter(db_session: Session) -> None:
    """An imported archive arrives in one week, but its letters are years old."""
    _invoice(db_session, day=TODAY - dt.timedelta(days=900), attach=False)
    recent = _invoice(db_session, attach=False)
    undated = _letter(db_session, "Ohne Datum", metadata={"date": None}, attach=False)
    since = TODAY - dt.timedelta(days=90)
    assert matters.link_older(db_session, "anna", since=since, apply=False)["letters"] == 2
    assert matters.link_older(db_session, "anna", since=None, apply=False)["letters"] == 3
    assert {recent.id, undated.id} <= {row.id for row in db_session.query(FileRecord)}


# -- limited tokens -----------------------------------------------------------


@pytest.mark.security
def test_a_limited_token_sees_no_matter_with_a_hidden_letter(
    db_session: Session, client: TestClient, monkeypatch
) -> None:
    ensure_tribe_membership(db_session, tenant_id="default", tribe_id=TRIBE, user_id="anna", role="member")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind()))
    headers = {}
    for name, scopes in (("limited", ["read", "read_fulltext"]), ("full", ["*"])):
        plain = generate_api_token()
        db_session.add(
            ApiToken(
                owner_id="anna",
                name=name,
                token_hash=hash_token(plain),
                token_prefix=plain[:12],
                scopes=json.dumps(scopes),
                expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(days=30),
            )
        )
        headers[name] = {"Authorization": f"Bearer {plain}"}
    invoice, reminder = _invoice(db_session), _reminder(db_session)
    url = f"/api/matters/{_matter_id(db_session, invoice)}"
    assert client.get(url, headers=headers["limited"]).status_code == 403  # no scope opens matters yet
    opened = (frozenset({"GET"}), re.compile(r"/api/matters(/\d+)?"), "read")
    monkeypatch.setattr("app.utils.token_scopes.ROUTE_SCOPES", (*ROUTE_SCOPES, opened))
    assert client.get(url, headers=headers["limited"]).status_code == 200
    for write in (
        client.patch(url, json={"state": "done"}, headers=headers["limited"]),
        client.put(f"/api/files/{invoice.id}/matter", json={}, headers=headers["limited"]),
    ):
        assert write.status_code == 403
    reminder.protection_level = "E"
    db_session.commit()
    assert client.get(url, headers=headers["limited"]).status_code == 404
    assert client.get("/api/matters", headers=headers["limited"]).json() == {"matters": []}
    assert client.get(url, headers=headers["full"]).status_code == 200
