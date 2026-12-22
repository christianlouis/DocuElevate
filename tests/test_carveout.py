"""Recipient profiles, the deterministic recipient check and the carve-out dry run (#1143, #1145)."""

import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import (
    FileRecord,
    RecipientClassification,
    RecipientProfile,
    Tenant,
    Tribe,
    TribeMembership,
    UserProfile,
)
from app.tasks.carveout import classify_batch, report
from app.utils.recipient_classifier import Profile, category_of, classify

JULIA = Profile(label="Julia", user_id="julia", names=["Julia Krakau"], identifiers=["KV-123456789"])
EMMA = Profile(label="Emma", user_id="emma", names=["Emma Krakau"], emails=["emma@example.org"])
CHRISTIAN = Profile(label="Christian", user_id="christian", names=["Christian Krakau"])
FAMILY = Profile(label="Familie", kind="household", names=["Familie Krakau"], member_ids=["christian", "julia", "emma"])
PROFILES = [JULIA, EMMA, CHRISTIAN, FAMILY]
BODY = "\n".join(["Lorem ipsum dolor sit amet."] * 60)


def _letter(addressee: str, body: str = BODY) -> str:
    return f"Stadtwerke GmbH, Postfach 1, 20095 Hamburg\n{addressee}\nMusterweg 1\n20000 Hamburg\n\n{body}"


@pytest.mark.unit
class TestClassify:
    def test_single_addressee_is_auto(self):
        result = classify(_letter("Frau Julia Krakau"), PROFILES)
        assert result.decision == "auto" and result.recipients == ["julia"]
        assert result.evidence[0]["signal"] == "name_in_address"

    def test_reversed_name_and_umlaut_folding(self):
        assert classify(_letter("Krakau, Julia"), PROFILES).recipients == ["julia"]

    def test_identifier_anywhere_is_strong(self):
        result = classify(_letter("Krankenkasse Kundenservice", BODY + "\nVersichertennummer KV 123456789"), PROFILES)
        assert result.decision == "auto" and result.recipients == ["julia"] and result.confidence == 0.95

    def test_household_label_is_shared(self):
        result = classify(_letter("Familie Krakau"), PROFILES)
        assert result.decision == "shared" and result.recipients == ["christian", "emma", "julia"]

    def test_two_people_on_tax_return_are_shared(self):
        result = classify(_letter("Herrn Christian Krakau und Frau Emma Krakau"), PROFILES)
        assert result.decision == "shared" and result.recipients == ["christian", "emma"]

    def test_sensitive_two_people_go_to_review(self):
        text = _letter("Herrn Christian Krakau und Frau Emma Krakau", "Ihr Befund vom Labor\n" + BODY)
        result = classify(text, PROFILES)
        assert result.category == "health" and result.decision == "review"

    def test_name_only_in_body_is_review(self):
        result = classify(_letter("Herrn Max Muster", BODY + "\nIhre Tochter Emma Krakau"), PROFILES)
        assert result.decision == "review" and result.recipients == ["emma"]

    def test_nothing_is_unmatched(self):
        assert classify(_letter("Herrn Max Muster"), PROFILES).decision == "unmatched"

    def test_call_list_is_for_nobody(self):
        """A phone export of the owner names the people they called."""
        rows = "sep=;\nTyp; Datum; Name; Rufnummer; Dauer\n1;23.01.2018 17:14;Julia Krakau;0170000000;00:01"
        assert classify(rows, PROFILES).decision == "unmatched"

    @pytest.mark.parametrize(
        ("line", "decision"),
        [
            ("Kundennummer 14123", "review"),
            ("Kundennummer: 14 123", "unmatched"),
            ("Artikel 9914123", "unmatched"),
            ("Betrag 141 23,00 EUR, Stand 14.12.3000", "unmatched"),
        ],
    )
    def test_short_identifier_is_only_a_hint(self, line, decision):
        profile = Profile(label="Julia", user_id="julia", identifiers=["14123"])
        assert classify(_letter("Herrn Max Muster", BODY + "\n" + line), [profile]).decision == decision

    def test_long_identifier_inside_a_longer_number_is_no_match(self):
        text = _letter("Kundenservice", BODY + "\nReferenz 99KV1234567890")
        assert classify(text, PROFILES).decision == "unmatched"

    def test_category(self):
        assert category_of("Kontoauszug Nr. 5") == "finance"
        assert category_of("Rechnung", document_type="Arztrechnung") == "health"
        assert category_of("Einladung zum Sommerfest") == "other"

    def test_first_name_alone_is_no_signal(self):
        assert classify(_letter("An Julia"), PROFILES).decision == "unmatched"


TRIBE = "family"


@pytest.fixture
def tribe(db_session: Session) -> Session:
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add(Tribe(id=TRIBE, tenant_id="default", name="Familie"))
    db_session.flush()
    for user, role in (("christian", "admin"), ("julia", "member"), ("emma", "member")):
        db_session.add(TribeMembership(tenant_id="default", tribe_id=TRIBE, user_id=user, role=role))
    db_session.commit()
    return db_session


def _doc(db: Session, owner: str, text: str, **kwargs) -> FileRecord:
    record = FileRecord(
        filehash=f"h{text[:10]}",
        original_filename="a.pdf",
        local_filename="a.pdf",
        file_size=1,
        owner_id=owner,
        ocr_text=text,
        **kwargs,
    )
    db.add(record)
    db.commit()
    return record


@pytest.mark.unit
class TestDryRun:
    def test_classifies_only_own_documents_and_reports(self, tribe):
        tribe.add(RecipientProfile(tribe_id=TRIBE, label="Julia", user_id="julia", names='["Julia Krakau"]'))
        tribe.add(RecipientProfile(tribe_id=TRIBE, label="Emma", user_id="emma", names='["Emma Krakau"]'))
        tribe.commit()
        a = _doc(tribe, "christian", _letter("Frau Julia Krakau"))
        _doc(tribe, "christian", _letter("Herrn Max Muster"))
        other = _doc(tribe, "julia", _letter("Frau Emma Krakau"))

        count, last_id = classify_batch(tribe, TRIBE, "christian", 0, 50)
        assert count == 2
        stored = {row.file_id: row for row in tribe.query(RecipientClassification)}
        assert other.id not in stored
        assert stored[a.id].decision == "auto" and json.loads(stored[a.id].recipients) == ["julia"]

        data = report(tribe, TRIBE, "christian")
        assert data["total"] == 2
        assert data["by_decision"] == {"auto": 1, "unmatched": 1}
        assert data["per_person"] == {"julia": {"auto": 1}}

        # Idempotent: a second run overwrites instead of adding rows.
        classify_batch(tribe, TRIBE, "christian", 0, 50)
        assert tribe.query(RecipientClassification).count() == 2

    @pytest.mark.parametrize(
        ("display_name", "decision"),
        [("Christian Krakau", "review"), ("Christian", "auto"), (None, "auto")],
    )
    def test_owner_without_profile_counts_as_addressee(self, tribe, display_name, decision):
        """A health letter to the owner and a member must not be handed over unseen."""
        tribe.add(RecipientProfile(tribe_id=TRIBE, label="Julia", user_id="julia", names='["Julia Krakau"]'))
        tribe.add(UserProfile(user_id="christian", display_name=display_name))
        tribe.commit()
        _doc(tribe, "christian", _letter("Herrn Christian Krakau\nFrau Julia Krakau", "Ihr Befund\n" + BODY))
        classify_batch(tribe, TRIBE, "christian", 0, 50)
        assert tribe.query(RecipientClassification.decision).scalar() == decision

    def test_own_profile_wins_over_the_display_name(self, tribe):
        tribe.add(
            RecipientProfile(tribe_id=TRIBE, label="Christian", user_id="christian", names='["Christian Muster"]')
        )
        tribe.add(UserProfile(user_id="christian", display_name="Christian Krakau"))
        tribe.commit()
        _doc(tribe, "christian", _letter("Herrn Christian Krakau"))
        classify_batch(tribe, TRIBE, "christian", 0, 50)
        assert tribe.query(RecipientClassification.decision).scalar() == "unmatched"

    def test_split_stack_is_represented_by_its_parts(self, tribe):
        parent = _doc(tribe, "christian", _letter("Frau Julia Krakau") + " stack")
        _doc(tribe, "christian", _letter("Frau Julia Krakau") + " part", split_parent_id=parent.id)
        count, _ = classify_batch(tribe, TRIBE, "christian", 0, 50)
        assert count == 1
        assert tribe.query(RecipientClassification.file_id).one()[0] != parent.id


@pytest.mark.integration
class TestApi:
    @pytest.fixture(autouse=True)
    def _as_christian(self, monkeypatch):
        monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: "christian")

    def test_profiles_crud_and_validation(self, client: TestClient, tribe):
        base = f"/api/tribes/{TRIBE}/carveout/profiles"
        created = client.post(base, json={"label": "Julia", "user_id": "julia", "names": ["Julia Krakau"]})
        assert created.status_code == 201 and created.json()["names"] == ["Julia Krakau"]
        assert client.post(base, json={"label": "X", "user_id": "stranger"}).status_code == 400
        household = {"kind": "household", "label": "Familie", "names": ["Familie Krakau"], "member_ids": ["julia"]}
        assert client.post(base, json=household).status_code == 201
        assert len(client.get(base).json()) == 2
        pid = created.json()["id"]
        updated = client.put(f"{base}/{pid}", json={"label": "Julia K.", "user_id": "julia", "aliases": ["J. Krakau"]})
        assert updated.json()["aliases"] == ["J. Krakau"]
        assert client.delete(f"{base}/{pid}").status_code == 204

    def test_member_is_not_admin(self, client: TestClient, tribe, monkeypatch):
        monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: "julia")
        assert client.get(f"/api/tribes/{TRIBE}/carveout/profiles").status_code == 403
        assert client.get(f"/api/tribes/{TRIBE}/carveout/report").status_code == 403

    def test_dry_run_needs_a_profile_then_queues(self, client: TestClient, tribe):
        url = f"/api/tribes/{TRIBE}/carveout/dry-run"
        assert client.post(url).status_code == 409
        tribe.add(RecipientProfile(tribe_id=TRIBE, label="Julia", user_id="julia", names='["Julia Krakau"]'))
        tribe.commit()
        with patch("app.api.carveout.carveout_dry_run.delay", return_value=MagicMock(id="t1")) as delay:
            response = client.post(url)
        assert response.status_code == 202
        assert delay.call_args.kwargs == {"tribe_id": TRIBE, "run_by": "christian"}

    def test_results_show_evidence(self, client: TestClient, tribe):
        tribe.add(RecipientProfile(tribe_id=TRIBE, label="Julia", user_id="julia", names='["Julia Krakau"]'))
        tribe.commit()
        _doc(tribe, "christian", _letter("Frau Julia Krakau"))
        classify_batch(tribe, TRIBE, "christian", 0, 50)
        rows = client.get(f"/api/tribes/{TRIBE}/carveout/results?decision=auto&person=julia").json()
        assert len(rows) == 1 and rows[0]["evidence"][0]["value"] == "Julia Krakau"
        assert client.get(f"/api/tribes/{TRIBE}/carveout/report").json()["by_decision"] == {"auto": 1}


@pytest.mark.integration
def test_page_only_for_tribe_admins(client: TestClient, tribe, monkeypatch):
    from app.views.tribe_manage import TRIBE_MANAGE_PATH

    monkeypatch.setattr("app.views.tribe_manage.get_current_owner_id", lambda request: "christian")
    response = client.get(f"{TRIBE_MANAGE_PATH}/{TRIBE}/carveout")
    assert response.status_code == 200 and "carveout()" in response.text
    monkeypatch.setattr("app.views.tribe_manage.get_current_owner_id", lambda request: "julia")
    assert client.get(f"{TRIBE_MANAGE_PATH}/{TRIBE}/carveout", follow_redirects=False).status_code == 302
