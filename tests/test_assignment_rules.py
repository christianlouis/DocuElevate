"""Rules in one's own words, why a letter was assigned, and learning from mistakes. All names are invented."""

import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    AssignmentHit,
    AssignmentRule,
    DocumentRecipient,
    DocumentSplitProposal,
    FileRecord,
    FileShare,
    Project,
    ProjectDocument,
    RecipientProfile,
    TaxItem,
    TaxPerson,
    Tribe,
)
from app.tasks.assignment_rules import apply_rules
from app.utils import assignment_rules as ar
from app.utils import rule_words
from app.utils import tax_places as tp
from app.utils.document_transfer import transfer
from app.utils.projects import DocumentText, _normal_lines, replace_property_objects
from app.utils.tax_items import replace_ai_items
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

pytestmark = pytest.mark.integration
API = "/api/assignment-rules"


def cond(kind: str, value: str) -> dict[str, str]:
    return {"kind": kind, "value": value}


def some(*groups, exceptions=()) -> dict:
    return {"any": [list(one) for one in groups], "except": list(exceptions)}


TO_ROSE = some([cond("recipient", "Rosa")], [cond("address", "Gartenweg 5")])


@pytest.fixture(autouse=True)
def queued(monkeypatch, db_session):
    """Two Tribes may be used at once, and nothing goes to a real queue."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_sidecar_refresh", lambda *a, **k: None)
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_context_mirror", lambda owner: None)
    monkeypatch.setattr("app.tasks.assignment_rules.SessionLocal", lambda: nullcontext(db_session))
    calls: list[tuple] = []
    monkeypatch.setattr("app.api.assignment_rules.queue_rules", lambda *a: calls.append(a) or True)
    return calls


@pytest.fixture
def home(db_session: Session) -> dict[str, str]:
    """Jan scans, Tom is in his Tribe, Grandma Rosa has no account. Zoe is in another Tribe."""
    make_tribe(db_session, "muster", {"jan": "Jan Muster", "tom": "Tom Muster"}, admin="jan")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")
    tp.replace_people(db_session, "jan", [{"name": "Rosa Muster", "names": ["Muster, Rosa"]}])
    rose = db_session.query(TaxPerson).one()
    flat = {"name": "Flat", "address": "Birkenweg 7", "kind": "rental", "tax_person_id": rose.id}
    replace_property_objects(db_session, "jan", [flat])
    db_session.commit()
    return {"rose": tp.person_key_of(rose.id), "flat": tp.property_key(db_session.query(Project).one().id)}


def letter(db: Session, text: str = "Hello", to: str = "Jan Muster", sender: str = "City Power", owner="jan", **more):
    title = more.pop("title", f"{sender} {to} {db.query(FileRecord).count()}")
    meta = {"title": title, "correspondent": sender, "empfaenger": to, "document_type": "Rechnung"}
    meta |= {"date": "2025-05-12", **more.pop("meta", {})}
    more = {"is_private": False, "ocr_text": f"{to}\n\n{text}", **more}
    file_id = make_letter(
        db, owner, title, "muster" if owner == "jan" else "other", ai_metadata=json.dumps(meta), **more
    )
    return db.get(FileRecord, file_id)


def rule(db: Session, conditions: dict, target: str, action: str = "about", owner: str = "jan", **more):
    row = AssignmentRule(
        owner_id=owner, sentence="", conditions=json.dumps(conditions), action=action, target=target, **more
    )
    db.add(row)
    db.commit()
    return row


def about(db: Session, record: FileRecord) -> list[str]:
    return ar.targets_now(db, "jan", [record.id]).get(record.id, [])


def paper(text: str = "", to: str = "", sender: str = "", reference: str = "") -> ar.Letter:
    return ar.Letter(DocumentText(_normal_lines(text), text, sender, to, reference, ""))


class TestMatching:
    """Conditions are compared by fixed rules."""

    @pytest.mark.parametrize(
        ("kind", "value", "found", "missed"),
        [
            ("recipient", "Rosa", paper(to="Frau Rosa Muster"), paper("Dear Jan, Rosa was here", to="Jan Muster")),
            ("sender", "City Power", paper(sender="City Power Ltd"), paper("City Power", sender="Bank")),
            ("address", "Gartenweg 5", paper("Objekt Gartenweg 5, 1. OG"), paper("Objekt Gartenweg 5a")),
            ("address", "Dorfstraße 12", paper("Dorfstr. 12"), paper("Dorfstr. 121")),
            ("number", "AB-123 456", paper("Vertrag AB123456"), paper("Vertrag AB1234567")),
            ("text", "heating", paper("Your HEATING bill"), paper("Your water bill")),
        ],
    )
    def test_kinds(self, kind, value, found, missed):
        one = ar.Condition(kind, value)
        assert ar.condition_matches(one, found)
        assert not ar.condition_matches(one, missed)

    def test_groups_and_exceptions(self):
        both = [cond("recipient", "Rosa"), cond("sender", "Bank")]
        conditions = ar.read_conditions(some(both, exceptions=[cond("text", "advert")]))
        assert ar.match(conditions, paper("x", "Rosa", "Bank"))
        assert not ar.match(conditions, paper("x", "Rosa", "Shop"))
        assert not ar.match(conditions, paper("an advert", "Rosa", "Bank"))

    @pytest.mark.parametrize(
        ("data", "reason"),
        [
            ({}, "condition"),
            (some(), "empty"),
            (some([cond("text", "ab")]), "short"),
            (some([cond("address", "Gartenweg")]), "address"),
            (some([cond("number", "12")]), "number"),
            (some([cond("colour", "blue")]), "condition"),
            (some(*[[cond("text", f"word{at}")] for at in range(21)]), "many"),
        ],
    )
    def test_refuses_what_matches_everything(self, data, reason):
        with pytest.raises(ar.RuleError, match=reason):
            ar.read_conditions(data)

    def test_prefilter_never_hides_a_match(self, db_session, home):
        """The narrowing in the database must be wider than the exact comparison."""
        texts = {
            "Dorfstraße 12": "Objekt: Dorfstr. 12",
            "Dorfstr. 12": "Objekt: Dorfstraße 12",
            "Große Straße 4": "Grosse Strasse 4",
            "Hütten 9": "Huetten 9",
            "Am Alten Weg 3": "am alten Weg 3",
        }
        for value, text in texts.items():
            record = letter(db_session, text)
            conditions = ar.read_conditions(some([cond("address", value)]))
            assert ar.match(conditions, ar.letter_of(record)), value
            assert record.id in {row.id for row in ar.candidates(db_session, "jan", [conditions])}, value


class TestAbout:
    """ "Is about" notes something, and gives nobody access."""

    def test_new_letter_and_archive(self, db_session, home):
        old = letter(db_session, "Objekt Gartenweg 5")
        row = rule(db_session, TO_ROSE, home["rose"])
        assert ar.note_all(db_session, "jan") == 1
        assert ar.note_all(db_session, "jan") == 0
        new = letter(db_session, to="Rosa Muster")
        assert ar.note_letter(db_session, new)
        assert about(db_session, old) == about(db_session, new) == [home["rose"]]
        assert db_session.query(FileShare).count() == db_session.query(DocumentRecipient).count() == 0
        row.enabled = False
        db_session.commit()
        ar.note_all(db_session, "jan")
        assert about(db_session, old) == []

    def test_the_more_precise_rule_counts_then_the_newer(self, db_session, home):
        record = letter(db_session, "heating", sender="City Power")
        rule(db_session, some([cond("sender", "City Power")]), home["rose"])
        rule(db_session, some([cond("text", "heating")]), "me")
        ar.note_all(db_session, "jan")
        assert about(db_session, record) == [home["rose"]]
        rule(db_session, some([cond("sender", "City")]), "me")
        ar.note_all(db_session, "jan")
        assert about(db_session, record) == ["me"]

    def test_person_and_property_are_two_questions(self, db_session, home):
        record = letter(db_session, "heating")
        rule(db_session, some([cond("sender", "City Power")]), home["rose"])
        row = rule(db_session, some([cond("text", "heating")]), home["flat"])
        ar.note_all(db_session, "jan")
        assert set(about(db_session, record)) == {home["rose"], home["flat"]}
        link = db_session.query(ProjectDocument).one()
        assert (link.file_id, link.status, link.source) == (record.id, "confirmed", "words")
        ar.mark_wrong(db_session, "jan", record, row)
        db_session.commit()
        assert about(db_session, record) == [home["rose"]]
        assert db_session.query(ProjectDocument).count() == 0

    def test_a_rejected_property_stays_rejected(self, db_session, home):
        record = letter(db_session, "heating")
        project_id = int(home["flat"].removeprefix(ar.PROPERTY_PREFIX))
        db_session.add(ProjectDocument(project_id=project_id, file_id=record.id, status="rejected", source="user"))
        rule(db_session, some([cond("text", "heating")]), home["flat"])
        ar.note_all(db_session, "jan")
        assert db_session.query(ProjectDocument).one().status == "rejected"

    def test_open_tax_suggestions_follow(self, db_session, home, monkeypatch):
        meta = {"tax": 1}
        records = [letter(db_session, "Repair", sender="Plumber", meta=meta) for _ in range(2)]
        for record in records:
            suggestion = {"tax_year": 2025, "category": "household_services", "amount_cents": 100, "confidence": 0.8}
            replace_ai_items(db_session, record, {**suggestion, "note": None}, json.loads(record.ai_metadata))
        items = db_session.query(TaxItem).order_by(TaxItem.id).all()
        items[1].status, items[1].source = "confirmed", "user"
        before = items[1].person_owner_id
        rule(db_session, some([cond("sender", "Plumber")]), home["rose"])
        apply_rules("jan")
        db_session.expire_all()
        assert items[0].person_owner_id == home["rose"]
        assert items[1].status == "confirmed"
        assert items[1].person_owner_id == before != home["rose"]


class TestAddress:
    """ "Gets a letter": like a letter that is addressed to the member."""

    def test_new_letter_goes_to_the_member(self, db_session, home):
        rule(db_session, some([cond("address", "Lindenallee 12")]), "member:tom", "address")
        record = letter(db_session, "Objekt Lindenallee 12")
        assert ar.address_by_rules(db_session, record.id) == ["tom"]
        assert ar.address_by_rules(db_session, record.id) == []
        assert {row.shared_with_user_id for row in db_session.query(FileShare)} == {"tom"}
        assert db_session.get(FileRecord, record.id).owner_id == "jan"

    @pytest.mark.parametrize("why", ["old", "private", "stack", "decided", "wrong", "other"])
    def test_what_never_goes(self, db_session, home, why):
        row = rule(db_session, some([cond("address", "Lindenallee 12")]), "member:tom", "address")
        record = letter(
            db_session, "Lindenallee 12", is_private=why == "private", owner="zoe" if why == "other" else "jan"
        )
        if why == "old":
            record.created_at = datetime.now(timezone.utc) - timedelta(days=30)
        elif why == "stack":
            db_session.add(DocumentSplitProposal(file_id=record.id, status="proposed", detector_version=1))
        elif why == "decided":
            db_session.add(
                DocumentRecipient(file_id=record.id, user_id="jan", tribe_id="muster", reason=ar.REASON_ADDRESSEE)
            )
        elif why == "wrong":
            ar.mark_wrong(db_session, "jan", record, row)
        db_session.commit()
        assert ar.address_by_rules(db_session, record.id) == []
        assert db_session.query(FileShare).count() == 0

    def test_existing_only_when_asked(self, db_session, home):
        record = letter(db_session, "Lindenallee 12", created_at=datetime.now(timezone.utc) - timedelta(days=90))
        private = letter(db_session, "Lindenallee 12", is_private=True)
        row = rule(db_session, some([cond("address", "Lindenallee 12")]), "member:tom", "address")
        apply_rules("jan")
        assert db_session.query(FileShare).count() == 0
        apply_rules("zoe", row.id)
        assert db_session.query(FileShare).count() == 0
        apply_rules("jan", row.id)
        assert [one.file_id for one in db_session.query(FileShare)] == [record.id] != [private.id]

    def test_wrong_takes_the_letter_back_for_good(self, client, db_session, home):
        row = rule(db_session, some([cond("address", "Lindenallee 12")]), "member:tom", "address")
        record = letter(db_session, "Lindenallee 12")
        ar.address_by_rules(db_session, record.id)
        with signed_in(client, "jan"):
            body = {"rule_id": row.id}
            answer = client.post(f"/api/files/{record.id}/assignment/wrong", json=body)
        assert answer.status_code == 200, answer.text
        assert db_session.query(FileShare).count() == 0
        ar.address_existing(db_session, row)
        assert db_session.query(FileShare).count() == 0

    def test_bringing_back_by_hand_teaches_too(self, client, db_session, home):
        rule(db_session, some([cond("address", "Lindenallee 12")]), "member:tom", "address")
        record = letter(db_session, "Lindenallee 12")
        ar.address_by_rules(db_session, record.id)
        with signed_in(client, "jan"):
            assert client.post(f"/api/files/{record.id}/bring-back").status_code == 200
        db_session.expire_all()
        assert db_session.query(AssignmentHit).one().status == "wrong"

    def test_a_new_owner_starts_without_the_old_answers(self, db_session, home):
        record = letter(db_session, to="Rosa Muster")
        rule(db_session, TO_ROSE, home["rose"])
        ar.note_all(db_session, "jan")
        tribe = db_session.get(Tribe, "muster")
        transfer(db_session, [record], actor_id="jan", tribe=tribe, target_id="tom", visibility="private")
        db_session.commit()
        assert db_session.query(AssignmentHit).count() == 0


class TestWithoutARule:
    """The explanation also names what else brought a letter to a member."""

    @pytest.mark.parametrize(
        ("text", "sheet", "cause", "values"),
        [
            ("Tom Muster\nLindenallee 12\n20000 Hamburg\n\nYour bill", None, "address", ["Tom Muster"]),
            ("Tom Muster\nLindenallee 12\n20000 Hamburg\n\nYour bill", "sheet-1", "sheet", []),
            ("Your bill", None, "hand", []),
        ],
    )
    def test_names_the_cause(self, client, db_session, home, text, sheet, cause, values):
        names = {"tribe_id": "muster", "kind": "person", "label": "Tom", "names": json.dumps(["Tom Muster"])}
        db_session.add(RecipientProfile(user_id="tom", **names))
        record = letter(db_session, ocr_text=text)
        entry = {"tribe_id": "muster", "reason": ar.REASON_ADDRESSEE, "sheet_id": sheet}
        db_session.add(DocumentRecipient(file_id=record.id, user_id="tom", **entry))
        db_session.commit()
        with signed_in(client, "jan"):
            answer = client.get(f"/api/files/{record.id}/assignment").json()
        assert answer["rules"] == []
        assert answer["others"] == [{"cause": cause, "target": "Tom Muster", "values": values}]


class TestLearning:
    """After a mistake the page says which rule it was, why it matched, and how to change it."""

    @pytest.fixture
    def mistake(self, db_session, home):
        """The bank writes to Rosa's address, but about Jan. Two letters of the bank were wrong already."""
        for _ in range(3):
            letter(db_session, "Gartenweg 5", sender="City Power")
        bank = [letter(db_session, "Gartenweg 5", to="Jan Muster", sender="Savings Bank") for _ in range(3)]
        row = rule(db_session, TO_ROSE, home["rose"])
        ar.note_all(db_session, "jan")
        for record in bank[:2]:
            ar.mark_wrong(db_session, "jan", record, row)
        db_session.commit()
        return bank[2], row

    def test_explains_corrects_and_learns(self, client, db_session, home, mistake, queued):
        record, row = mistake
        path = f"/api/files/{record.id}/assignment"
        with signed_in(client, "jan"):
            data = client.get(path).json()
            assert [(one["rule_id"], one["state"]) for one in data["rules"]] == [(row.id, "applied")]
            assert data["rules"][0]["reasons"] == [cond("address", "Gartenweg 5")]
            assert data["changes"] == []
            data = client.post(f"{path}/wrong", json={"rule_id": row.id}).json()
            assert (data["rules"][0]["state"], data["about"]) == ("wrong", [])
            best = data["changes"][0]
            assert (best["why"], best["value"], best["letters"], best["solved"]) == (
                "except_sender",
                "Savings Bank",
                0,
                3,
            )
            by_why = {one["why"]: one for one in data["changes"]}
            assert by_why["except_recipient"]["letters"] == by_why["drop"]["letters"] == 3
            body = {key: best[key] for key in ("conditions", "action", "target")}
            assert client.put(f"{API}/{row.id}", json=body).status_code == 200
        assert queued[-1] == ("jan", None)
        apply_rules("jan")
        another = letter(db_session, "Gartenweg 5", sender="Savings Bank")
        assert not ar.note_letter(db_session, another)
        assert db_session.query(AssignmentHit).filter_by(status="applied").count() == 3

    def test_taking_it_back(self, client, db_session, home, mistake):
        record, row = mistake
        with signed_in(client, "jan"):
            for wrong, expected in ((True, []), (False, [home["rose"]])):
                body = {"rule_id": row.id, "wrong": wrong}
                data = client.post(f"/api/files/{record.id}/assignment/wrong", json=body).json()
                assert [one["key"] for one in data["about"]] == expected

    def test_own_answer_counts_and_suggests_a_rule(self, client, db_session, home):
        record = letter(db_session, sender="Garden Club")
        for _ in range(2):
            letter(db_session, sender="Garden Club")
        path = f"/api/files/{record.id}/assignment"
        with signed_in(client, "jan"):
            data = client.put(path, json={"target": home["rose"]}).json()
            assert data["answer"] == home["rose"]
            new = {one["why"]: one for one in data["new_rules"]}["new_sender"]
            assert (new["value"], new["letters"]) == ("Garden Club", 2)
            assert client.put(path, json={"target": "taxperson:999"}).status_code == 422
        rule(db_session, some([cond("sender", "Garden Club")]), "me")
        ar.note_all(db_session, "jan")
        assert about(db_session, record) == [home["rose"]]

    def test_only_a_mention(self, db_session, home):
        """A name found anywhere can be tightened to the recipient."""
        record = letter(db_session, "Rosa sends her love")
        row = rule(db_session, some([cond("text", "Rosa")]), home["rose"])
        ar.note_all(db_session, "jan")
        assert "only_recipient" in {one.why for one in ar.proposals_for(db_session, "jan", record, row)}


class TestAccess:
    """Everybody only reaches their own rules and letters."""

    def test_others_get_nothing(self, client, db_session, home):
        row = rule(db_session, TO_ROSE, home["rose"])
        record = letter(db_session, "Gartenweg 5")
        body = {"conditions": TO_ROSE, "target": "me"}
        for person in ("tom", "zoe"):
            with signed_in(client, person):
                data = client.get(API).json()
                assert data["rules"] == []
                assert home["rose"] not in {one["key"] for one in data["targets"]}
                assert client.put(f"{API}/{row.id}", json=body).status_code == 404
                assert client.delete(f"{API}/{row.id}").status_code == 404
                assert client.get(f"{API}/{row.id}/letters").status_code == 404
                path = f"/api/files/{record.id}/assignment"
                assert client.get(path).status_code == 404
                assert client.put(path, json={"target": "me"}).status_code == 404
                assert client.post(f"{path}/wrong", json={"rule_id": row.id}).status_code == 404
                assert client.post(f"{API}/preview", json={"conditions": TO_ROSE}).json()["count"] == 0
                assert client.get(f"/account/rules?letter={record.id}").status_code == 404
                stolen = {"conditions": TO_ROSE, "target": home["rose"]}
                assert client.post(API, json=stolen).status_code == 422
                assert client.post(API, json={**body, "target": "member:jan", "action": "address"}).status_code == (
                    201 if person == "tom" else 422
                )

    def test_only_members_get_letters(self, client, db_session, home):
        with signed_in(client, "jan"):
            for target in ("me", home["rose"], home["flat"], "member:zoe"):
                body = {"conditions": TO_ROSE, "action": "address", "target": target}
                assert client.post(API, json=body).status_code == 422

    def test_limited_token(self, client, home, monkeypatch):
        monkeypatch.setattr("app.api.assignment_rules.is_limited_token", lambda request: True)
        with signed_in(client, "jan"):
            assert client.get(API).status_code == 403

    def test_store_change_delete(self, client, db_session, home, queued):
        record = letter(db_session, "Birkenweg 7 heating")
        body = {
            "sentence": "Heating is the flat",
            "conditions": some([cond("text", "heating")]),
            "target": home["flat"],
        }
        with signed_in(client, "jan"):
            made = client.post(API, json=body)
            assert made.status_code == 201, made.text
            rule_id = made.json()["id"]
            apply_rules("jan")
            assert client.get(API).json()["rules"][0]["letters"] == 1
            assert client.get(f"{API}/{rule_id}/letters").json()[0]["id"] == record.id
            assert db_session.query(ProjectDocument).count() == 1
            assert client.delete(f"{API}/{rule_id}").status_code == 204
        db_session.expire_all()
        assert db_session.query(AssignmentRule).count() == db_session.query(AssignmentHit).count() == 0
        assert db_session.query(ProjectDocument).count() == 0
        assert len(queued) == 2


class TestWords:
    """The AI only turns a sentence into a form."""

    TEXT = "Was an Rosa oder Gartenweg 5 geht, betrifft Oma. Lindenallee 12 ist für Tom."

    @pytest.fixture
    def model(self, monkeypatch):
        monkeypatch.setattr(settings, "assignment_rules_ai_enabled", True)
        asked = []

        def ask(record, messages, level):
            asked.append(messages[1]["content"])
            return "```json\n" + json.dumps(asked_answer["value"]) + "\n```", "test"

        asked_answer = {"value": {}}
        monkeypatch.setattr(rule_words, "ask_model", ask)
        return asked, asked_answer

    def test_off_by_default(self, client, home):
        assert type(settings).model_fields["assignment_rules_ai_enabled"].default is False
        with signed_in(client, "jan"):
            assert client.get(API).json()["ai"] is False
            assert client.post(f"{API}/understand", json={"text": self.TEXT}).status_code == 422

    def test_two_rules_from_one_text(self, client, db_session, home, model):
        asked, answer = model
        answer["value"] = {
            "rules": [
                {"sentence": "Was an Rosa", **TO_ROSE, "action": "about", "target": "P2", "wanted": ""},
                {**some([cond("address", "Lindenallee 12")]), "action": "", "target": "P3"},
            ],
            "left": "",
        }
        with signed_in(client, "jan"):
            data = client.post(f"{API}/understand", json={"text": self.TEXT}).json()
        assert [(one["target"], one["action"]) for one in data["rules"]] == [
            (home["rose"], "about"),
            ("member:tom", ""),
        ]
        assert data["rules"][0]["conditions"] == TO_ROSE
        assert "member:tom" not in asked[0]
        assert db_session.query(AssignmentRule).count() == 0

    def test_invented_conditions_are_dropped(self, home, db_session):
        targets = ar.targets_of(db_session, "jan")
        rules = [
            {**some([cond("recipient", "Rosa")], [cond("sender", "Invented Ltd")]), "target": "P9", "wanted": "Oma"},
            {**some([cond("recipient", "Rosa"), cond("sender", "Invented Ltd")]), "target": "P2"},
            "nonsense",
        ]
        drafts, _left = rule_words.read_answer(json.dumps({"rules": rules}), self.TEXT, targets, [])
        assert [one.conditions.to_dict() for one in drafts] == [some([cond("recipient", "Rosa")])]
        assert (drafts[0].target, drafts[0].wanted) == ("", "Oma")

    @pytest.mark.parametrize(
        ("value", "kept"),
        [
            ("Stadtwerke Musterstadt", True),
            ("Stadtwerken Musterstadt", True),
            ("Mahnung", True),
            ("Gartenweg 7", False),
            ("Stadtwerke Beispielstadt", False),
        ],
    )
    def test_a_word_may_lose_its_ending(self, value, kept):
        said = "Alles von den Stadtwerken Musterstadt im Gartenweg 51, außer Mahnungen"
        raw = json.dumps({"rules": [some([cond("text", value)])]})
        drafts, _left = rule_words.read_answer(raw, said, [], [])
        assert bool(drafts) is kept

    def test_two_senders_mean_either(self):
        senders = [cond("sender", "Finanzamt"), cond("sender", "Stadtwerke")]
        raw = json.dumps({"rules": [some([*senders, cond("recipient", "Rosa")])]})
        drafts, _left = rule_words.read_answer(raw, "Finanzamt und Stadtwerke an Rosa", [], [])
        expected = some(*([one, cond("recipient", "Rosa")] for one in senders))
        assert drafts[0].conditions.to_dict() == expected

    @pytest.mark.parametrize("raw", ["", "I am sorry", "[1]", '{"rules": 3}', '{"rules": [{"any": 1}]}', "{broken}"])
    def test_unusable_answers(self, raw):
        assert rule_words.read_answer(raw, "text", [], []) == ([], "")

    def test_correcting_a_rule_in_own_words(self, client, db_session, home, model):
        asked, answer = model
        row = rule(db_session, TO_ROSE, home["rose"])
        record = letter(db_session, "Gartenweg 5 SECRET", sender="Savings Bank")
        changed = some(*TO_ROSE["any"], exceptions=[cond("sender", "Savings Bank")])
        answer["value"] = {"rules": [{**changed, "action": "about", "target": "P2"}]}
        body = {"text": "Nicht, wenn es von der Bank kommt", "rule_id": row.id, "file_id": record.id}
        with signed_in(client, "jan"):
            data = client.post(f"{API}/understand", json=body).json()
        assert (data["rules"][0]["rule_id"], data["rules"][0]["conditions"]) == (row.id, changed)
        assert "Savings Bank" in asked[0]
        assert "SECRET" not in asked[0]
        record.protection_level = "E"
        db_session.commit()
        assert rule_words._known_letter(db_session, record) == []


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _open(browser, address: str, path: str, width: int = 1100):
    page = browser.new_context(viewport={"width": width, "height": 1000}).new_page()
    page.problems = []
    page.on("pageerror", lambda error: page.problems.append(str(error)))
    page.goto(f"{address}{path}")
    page.locator("#rules").wait_for(state="attached")
    return page


@pytest.fixture
def pages(monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")


@pytest.mark.parametrize("interface", ["classic", "next"])
def test_writing_a_rule_in_the_browser(client, db_session, home, monkeypatch, browser, pages, interface):
    """A sentence becomes a form, the person says what is open, and only then something is stored."""
    monkeypatch.setattr(settings, "assignment_rules_ai_enabled", True)
    letter(db_session, "Objekt Lindenallee 12", title="Water bill")
    said = {**some([cond("address", "Lindenallee 12")]), "action": "", "target": "P3"}
    monkeypatch.setattr(rule_words, "ask_model", lambda *a: (json.dumps({"rules": [said], "left": ""}), "test"))
    with signed_in(client, "jan", interface=interface), live_app(client) as address:
        page = _open(browser, address, "/account/rules", 390 if interface == "next" else 1100)
        page.locator("#rule-text").fill("Lindenallee 12 is for Tom")
        page.get_by_role("button", name="Show how it is understood").click()
        draft = page.locator("#drafts form")
        draft.get_by_text("Matches 1 of your letters.").wait_for()
        save = draft.get_by_role("button", name="Save rule")
        assert save.is_disabled()  # noting it and giving the letter away are not the same
        assert db_session.query(AssignmentRule).count() == 0
        draft.get_by_text("They get the letter.").click()
        save.click()
        page.get_by_text("Tom Muster gets a letter when the address “Lindenallee 12” is in it.").wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert page.problems == []
    row = db_session.query(AssignmentRule).one()
    assert (row.action, row.target, row.sentence) == ("address", "member:tom", "Lindenallee 12 is for Tom")


def test_correcting_at_the_letter_in_the_browser(client, db_session, home, browser, pages):
    """From the letter to the rule, why it matched, and the change that would have avoided it."""
    row = rule(db_session, TO_ROSE, home["rose"])
    record = letter(db_session, "Gartenweg 5", sender="Savings Bank", title="<b>Statement</b>")
    ar.note_all(db_session, "jan")
    with signed_in(client, "jan"):
        html = client.get(f"/files/{record.id}").text
        assert f'href="/account/rules?letter={record.id}"' in html
        assert "Rosa Muster" in html
        with live_app(client) as address:
            page = _open(browser, address, f"/account/rules?letter={record.id}")
            why = page.locator("#why")
            why.get_by_text("Applied because the address “Gartenweg 5” is in it.").wait_for()
            why.get_by_role("button", name="That is wrong").click()
            why.get_by_text("Leave out letters from “Savings Bank”").wait_for()
            why.get_by_role("button", name="Do it like this").first.click()
            page.get_by_text("Except when it comes from “Savings Bank”.").first.wait_for()
            page.locator("#letter-about").select_option("me")
            page.get_by_text("Noted for this letter.", exact=True).wait_for()
            assert page.problems == []
    db_session.expire_all()
    assert json.loads(row.conditions)["except"] == [cond("sender", "Savings Bank")]
    assert about(db_session, record) == ["me"]


def test_others_do_not_see_whom_a_letter_is_about(client, db_session, home, pages):
    record = letter(db_session, to="Rosa Muster")
    rule(db_session, TO_ROSE, home["rose"])
    ar.note_all(db_session, "jan")
    with signed_in(client, "tom"):
        answer = client.get(f"/files/{record.id}")
    assert answer.status_code == 200
    assert "/account/rules?letter=" not in answer.text
