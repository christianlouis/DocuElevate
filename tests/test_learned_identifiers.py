"""Self-learning routing of the Tribe inbox by customer, contract, insurance numbers and IBANs (#1487)."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import DocumentRecipient, FileRecord, LearnedIdentifier, Tenant, Tribe, TribeMembership
from app.utils.learned_identifiers import extract, learn, match, route_or_learn, route_waiting, suggest

TRIBE = "family"
JULIA_LETTER = "Allianz\nIhre Versicherungsnummer 12 345678 A 901\nKundennummer: 4711-0815\nDatum 01.02.2024"
COMPANY_IBAN = "Bitte überweisen auf IBAN DE89 3704 0044 0532 0130 00"


@pytest.fixture
def family(db_session: Session) -> Session:
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add(Tribe(id=TRIBE, tenant_id="default", name="Familie"))
    db_session.flush()
    for user, role in (("christian", "admin"), ("julia", "member"), ("emma", "member")):
        db_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id=user, role=role))
    db_session.commit()
    return db_session


def _doc(db: Session, text: str, owner: str = "christian", pending: bool = True) -> FileRecord:
    record = FileRecord(
        filehash="h",
        original_filename="scan.pdf",
        local_filename="scan.pdf",
        file_size=10,
        owner_id=owner,
        tenant_id="default",
        tribe_id=TRIBE,
        tribe_intake=True,
        assignment_pending=pending,
        is_private=True,
        ocr_text=text,
    )
    db.add(record)
    db.commit()
    return record


@pytest.mark.unit
class TestExtract:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Kundennummer: 123 456 789\nIhre", [("customer", "123456789")]),
            ("Kundennummer 12345 vom 01.02.2024", [("customer", "12345")]),
            ("Ihre Versicherungsnummer 12 345678 A 901 bitte", [("insurance", "12345678A901")]),
            ("Vertrags-Nr. VK-2024/00815, Datum", [("contract", "VK202400815")]),
            ("Kd.-Nr.: 4711-0815 Datum 12.03.2024", [("customer", "47110815")]),
            ("Steuernummer 21/815/08150", [("tax", "2181508150")]),
            ("IBAN DE89 3704 0044 0532 0130 00", [("iban", "DE89370400440532013000")]),
            ("IBAN DE89 3704 0044 0532 0130 01", []),  # wrong check digits
            ("Kundennummer ABC", []),  # too few digits
            ("", []),
        ],
    )
    def test_numbers(self, text, expected):
        assert [(i.kind, i.value) for i in extract(text)] == expected

    def test_hint_and_digest_keep_the_number_out(self):
        ident = extract("Kundennummer 4711-0815")[0]
        assert ident.hint == "…0815"
        assert "47110815" not in ident.digest and len(ident.digest) == 64


@pytest.mark.unit
class TestLearnAndRoute:
    def test_learns_only_from_a_document_of_exactly_one_person(self, family):
        assigned = _doc(family, JULIA_LETTER, owner="julia", pending=False)
        assert learn(family, assigned) == 2
        family.commit()
        rows = family.query(LearnedIdentifier).all()
        assert {(r.user_id, r.kind, r.hint) for r in rows} == {
            ("julia", "insurance", "…A901"),
            ("julia", "customer", "…0815"),
        }

        waiting = _doc(family, JULIA_LETTER)
        assert learn(family, waiting) == 0
        shared = _doc(family, "Kundennummer 9999-1111", owner="julia", pending=False)
        family.add(DocumentRecipient(file_id=shared.id, user_id="emma", tribe_id=TRIBE, reason="separator_sheet"))
        family.commit()
        assert learn(family, shared) == 0

    def test_learning_twice_counts_hits(self, family):
        learn(family, _doc(family, JULIA_LETTER, owner="julia", pending=False))
        learn(family, _doc(family, JULIA_LETTER, owner="julia", pending=False))
        family.commit()
        assert {r.hits for r in family.query(LearnedIdentifier)} == {2}

    def test_waiting_document_goes_to_the_person_its_numbers_belong_to(self, family):
        learn(family, _doc(family, JULIA_LETTER, owner="julia", pending=False))
        family.commit()
        waiting = _doc(family, "Neue Beitragsrechnung\nKundennummer 4711-0815")
        assert route_waiting(family, waiting) == "julia"
        assert (waiting.owner_id, waiting.assignment_pending, waiting.is_private) == ("julia", False, True)

    def test_number_of_two_people_routes_nothing(self, family):
        learn(family, _doc(family, COMPANY_IBAN, owner="julia", pending=False))
        learn(family, _doc(family, COMPANY_IBAN, owner="emma", pending=False))
        family.commit()
        assert match(family, TRIBE, COMPANY_IBAN) == {}
        waiting = _doc(family, COMPANY_IBAN)
        assert route_waiting(family, waiting) is None and waiting.assignment_pending

    def test_numbers_of_different_people_route_nothing(self, family):
        learn(family, _doc(family, "Kundennummer 1111-2222", owner="julia", pending=False))
        learn(family, _doc(family, "Kundennummer 3333-4444", owner="emma", pending=False))
        family.commit()
        waiting = _doc(family, "Kundennummer 1111-2222\nMitglieds-Nr. 3333-4444")
        assert route_waiting(family, waiting) is None

    def test_person_who_left_is_not_routed_to(self, family):
        learn(family, _doc(family, JULIA_LETTER, owner="julia", pending=False))
        family.query(TribeMembership).filter_by(user_id="julia").delete()
        family.commit()
        waiting = _doc(family, JULIA_LETTER)
        assert route_waiting(family, waiting) is None and waiting.owner_id == "christian"

    def test_iban_alone_only_suggests(self, family):
        learn(family, _doc(family, COMPANY_IBAN, owner="julia", pending=False))
        family.commit()
        waiting = _doc(family, COMPANY_IBAN)
        assert suggest(family, waiting) == "julia"
        assert route_waiting(family, waiting) is None and waiting.assignment_pending

    def test_route_or_learn_never_raises(self, family):
        with patch("app.utils.learned_identifiers.route_waiting", side_effect=RuntimeError("boom")):
            assert route_or_learn(family, _doc(family, JULIA_LETTER).id) is None
        assert route_or_learn(family, None) is None

    def test_route_or_learn_routes_then_does_not_learn_from_its_own_guess(self, family):
        learn(family, _doc(family, "Kundennummer 4711-0815", owner="julia", pending=False))
        family.commit()
        waiting = _doc(family, "Kundennummer 4711-0815\nIBAN DE89 3704 0044 0532 0130 00")
        assert route_or_learn(family, waiting.id) == "julia"
        assert family.query(LearnedIdentifier).filter_by(kind="iban").count() == 0


@pytest.mark.integration
class TestApi:
    @pytest.fixture(autouse=True)
    def _as_christian(self, monkeypatch):
        monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: "christian")

    def test_assignment_teaches_and_the_inbox_suggests(self, client: TestClient, family):
        first = _doc(family, JULIA_LETTER)
        with patch("app.api.tribe_inbox._deliver_now", return_value=0):
            assert (
                client.post(f"/api/tribes/{TRIBE}/inbox/{first.id}/assign", json={"user_ids": ["julia"]}).status_code
                == 200
            )
        learned = client.get(f"/api/tribes/{TRIBE}/inbox/learned").json()
        assert {(r["user_id"], r["kind"], r["hint"], r["ambiguous"]) for r in learned} == {
            ("julia", "insurance", "…A901", False),
            ("julia", "customer", "…0815", False),
        }
        second = _doc(family, "Kundennummer 4711-0815 Mahnung")
        items = client.get(f"/api/tribes/{TRIBE}/inbox").json()["items"]
        assert next(i for i in items if i["file_id"] == second.id)["suggestion"] == "julia"

    def test_forget(self, client: TestClient, family):
        learn(family, _doc(family, JULIA_LETTER, owner="julia", pending=False))
        family.commit()
        row = family.query(LearnedIdentifier).first()
        assert client.delete(f"/api/tribes/{TRIBE}/inbox/learned/{row.id}").status_code == 204
        assert client.delete(f"/api/tribes/{TRIBE}/inbox/learned/{row.id}").status_code == 404

    def test_members_cannot_see_learned_numbers(self, client: TestClient, family, monkeypatch):
        monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: "julia")
        assert client.get(f"/api/tribes/{TRIBE}/inbox/learned").status_code == 403
