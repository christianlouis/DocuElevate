"""Data for the new screens of the iPhone app (#1759)."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app.config import settings
from app.models import AttentionItem, DocumentRecipient, FileShare, IntegrationDirection, UserIntegration, UserProfile
from tests.next_pages import make_letter, make_tribe, signed_in

PATHS = ("/api/mobile/start", "/api/mobile/questions", "/api/mobile/tribe", "/api/mobile/letters?person=anna")


@pytest.fixture(autouse=True)
def multi_user(client, monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)


@pytest.fixture
def tribes(db_session):
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe Sommer"}, admin="zoe")


def get(client, user_id: str, path: str, status: int = 200) -> dict:
    with signed_in(client, user_id) as session:
        answer = session.get(path)
    assert answer.status_code == status, answer.text
    return answer.json()


class TestWhichScreens:
    @pytest.mark.parametrize(
        ("mode", "choice", "interface", "switchable"),
        [
            ("off", "next", "classic", False),
            ("nonsense", "next", "classic", False),
            ("optional", None, "classic", True),
            ("optional", "next", "next", True),
            ("default_new", None, "next", True),
            ("default_new", "classic", "classic", True),
        ],
    )
    def test_whoami_names_the_interface(self, client, db_session, monkeypatch, mode, choice, interface, switchable):
        monkeypatch.setattr(settings, "ui_interface_mode", mode)
        db_session.add(UserProfile(user_id="anna", preferred_interface=choice))
        db_session.commit()
        answer = get(client, "anna", "/api/mobile/whoami")
        assert (answer["interface"], answer["interface_switchable"]) == (interface, switchable)

    def test_the_account_switches_in_both_directions(self, client, db_session):
        for choice in ("next", "classic"):
            with signed_in(client, "anna") as session:
                assert session.patch("/api/profile", json={"preferred_interface": choice}).status_code == 200
            assert get(client, "anna", "/api/mobile/whoami")["interface"] == choice

    @pytest.mark.parametrize("path", PATHS)
    def test_nothing_is_served_while_the_interface_is_off(self, client, tribes, monkeypatch, path):
        get(client, "anna", path)
        monkeypatch.setattr(settings, "ui_interface_mode", "off")
        get(client, "anna", path, 404)

    @pytest.mark.parametrize("path", PATHS)
    def test_strangers_get_nothing(self, client, path):
        client.cookies.clear()
        assert client.get(path, follow_redirects=False).status_code == 401


class TestStart:
    def test_compartments_hold_only_letters_the_caller_may_see(self, client, db_session, tribes):
        shared = make_letter(db_session, "ben", "Shared", "sonntag")
        make_letter(db_session, "ben", "Secret", "sonntag", is_private=True)
        make_letter(db_session, "zoe", "Foreign", "other")
        answer = get(client, "anna", "/api/mobile/start")
        found = {one["person"]["id"]: [row["file_id"] for row in one["letters"]] for one in answer["compartments"]}
        assert found == {"anna": [], "ben": [shared]}
        assert (answer["letters"], answer["new_letters"], answer["added"]) == (1, 0, 1)
        assert "Secret" not in str(answer)


class TestTribe:
    def test_storages_of_others_are_for_admins(self, client, db_session, tribes):
        for user_id in ("anna", "ben"):
            db_session.add(
                UserIntegration(
                    owner_id=user_id,
                    direction=IntegrationDirection.DESTINATION,
                    integration_type="DROPBOX",
                    name=f"Dropbox {user_id}",
                    is_active=True,
                )
            )
        db_session.commit()

        def storages(user_id: str) -> dict[str, list[str]]:
            answer = get(client, user_id, "/api/mobile/tribe")
            return {one["person"]["id"]: one["storages"] for one in answer["compartments"]}

        assert storages("anna") == {"anna": ["Dropbox anna"], "ben": ["Dropbox ben"]}
        assert storages("ben") == {"anna": [], "ben": ["Dropbox ben"]}

    def test_another_tribe_cannot_be_opened(self, client, tribes):
        assert get(client, "anna", "/api/mobile/tribe?tribe=other")["id"] == "sonntag"

    def test_somebody_without_a_tribe(self, client):
        assert get(client, "solo", "/api/mobile/tribe")["compartments"] == []


class TestLetters:
    def test_one_compartment(self, client, db_session, tribes):
        make_letter(db_session, "anna", "Mine", "sonntag")
        make_letter(db_session, "ben", "Shared", "sonntag")
        make_letter(db_session, "ben", "Secret", "sonntag", is_private=True)
        answer = get(client, "anna", "/api/mobile/letters?person=ben")
        assert [one["title"] for one in answer["letters"]] == ["Shared"]
        assert (answer["total"], answer["pages"]) == (1, 1)

    def test_people_of_other_tribes_are_unknown(self, client, db_session, tribes):
        make_letter(db_session, "zoe", "Foreign", "other")
        get(client, "anna", "/api/mobile/letters?person=zoe", 404)


def test_questions_have_the_same_content_as_the_page(client, db_session, tribes):
    file_id = make_letter(
        db_session, "ben", "Gap", "sonntag", page_completeness="incomplete", page_completeness_detail="{}"
    )
    assert get(client, "anna", "/api/mobile/questions")["questions"] == []
    answer = get(client, "ben", "/api/mobile/questions")
    assert [(one["kind"], one["file_id"]) for one in answer["questions"]] == [("page", file_id)]
    assert answer["total"] == 1


class TestLimits:
    """The compartment limited to new letters, open questions and letters that lie with several people."""

    def rows(self, client, user_id: str, person: str, show: str = "") -> dict:
        return get(client, user_id, f"/api/mobile/letters?person={person}&show={show}")

    def test_who_has_a_letter_what_is_new_and_what_is_asked(self, client, db_session, tribes):
        old = datetime.now(timezone.utc) - timedelta(days=30)
        today = json.dumps({"date": str(date.today())})
        shared = make_letter(db_session, "anna", "Both", "sonntag", ai_metadata=today)
        db_session.add(DocumentRecipient(file_id=shared, user_id="ben", tribe_id="sonntag", reason="sheet"))
        make_letter(db_session, "ben", "Old", "sonntag", created_at=old)
        asked = make_letter(db_session, "ben", "Asked", "sonntag", created_at=old)
        item = AttentionItem(
            kind="review", owner_id="ben", file_id=asked, answerable_by='"owner"', options="[]", question="?"
        )
        db_session.add(item)
        db_session.commit()

        def titles(user_id: str, show: str) -> list[str]:
            return [one["title"] for one in self.rows(client, user_id, "ben", show)["letters"]]

        answer = self.rows(client, "ben", "ben")
        assert answer["counts"] == {"all": 3, "new": 1, "added": 0, "open": 1, "shared": 1, "signed": 0}
        by_title = {one["title"]: one for one in answer["letters"]}
        assert [one["name"] for one in by_title["Both"]["people"]] == ["Ben Sonntag", "Anna Sonntag"]
        assert [one["name"] for one in by_title["Old"]["people"]] == ["Ben Sonntag"]
        assert by_title["Asked"]["question"] == {"kind": "review", "item_id": item.id}
        assert [title for title, one in by_title.items() if one["is_new"]] == ["Both"]
        assert (titles("ben", "new"), titles("ben", "shared")) == (["Both"], ["Both"])
        assert titles("ben", "open") == ["Asked"]
        assert self.rows(client, "ben", "ben", "open")["total"] == 1
        # Somebody else's question is not Anna's to answer.
        assert self.rows(client, "anna", "ben")["counts"]["open"] == 0
        assert titles("anna", "open") == []

    def test_only_people_of_the_own_tribes_are_named(self, client, db_session, tribes):
        make_tribe(db_session, "third", {"ben": "Ben", "zoe": "Zoe Sommer"})
        letter = make_letter(db_session, "ben", "Passed on", "sonntag")
        hidden = make_letter(db_session, "ben", "Private", "sonntag", is_private=True)
        for file_id in (letter, hidden):
            for taker in ("zoe", "anna"):
                db_session.add(FileShare(file_id=file_id, owner_id="ben", shared_with_user_id=taker, role="viewer"))
        db_session.commit()
        answer = self.rows(client, "anna", "ben")
        assert [one["title"] for one in answer["letters"]] == ["Passed on"]
        assert {one["id"] for one in answer["letters"][0]["people"]} == {"anna", "ben"}
        assert "zoe" not in str(answer).lower()
        private = next(one for one in self.rows(client, "ben", "ben")["letters"] if one["title"] == "Private")
        assert [one["id"] for one in private["people"]] == ["ben"]

    @pytest.mark.parametrize(
        ("metadata", "new"),
        [
            ({}, 0),
            ({"date": "2021-09-04"}, 0),
            ({"filename": "2021-09-04_Einreise"}, 0),
            ({"date": "unknown", "filename": "Einreise"}, 0),
            ({"date": date.today().isoformat(), "filename": "2021-09-04_x"}, 1),
            ({"filename": f"{date.today() - timedelta(days=5)}_Bill"}, 1),
            ({"date": str(date.today() - timedelta(days=9))}, 0),
            ({"date": str(date.today() + timedelta(days=9))}, 0),
            ("broken", 0),
        ],
    )
    def test_the_date_in_the_letter_says_whether_it_is_from_this_week(self, client, db_session, tribes, metadata, new):
        stored = metadata if isinstance(metadata, str) else json.dumps(metadata)
        make_letter(db_session, "ben", "Letter", "sonntag", ai_metadata=stored)
        start = get(client, "ben", "/api/mobile/start")
        assert (start["new_letters"], start["added"]) == (new, 1 - new)
        compartment = next(one for one in start["compartments"] if one["person"]["id"] == "ben")
        assert (compartment["new"], compartment["added"]) == (new, 1 - new)
        for show, number in (("new", new), ("added", 1 - new)):
            answer = self.rows(client, "ben", "ben", show)
            assert (answer["counts"][show], len(answer["letters"])) == (number, number)

    def test_without_readable_metadata_nothing_is_said_to_be_from_this_week(
        self, client, db_session, tribes, monkeypatch
    ):
        monkeypatch.setattr("app.utils.shelf.metadata_text", lambda *_: None)  # as before PostgreSQL 16
        make_letter(db_session, "ben", "Letter", "sonntag", ai_metadata=json.dumps({"date": str(date.today())}))
        start = get(client, "ben", "/api/mobile/start")
        assert (start["new_letters"], start["added"]) == (0, 1)
        assert self.rows(client, "ben", "ben")["counts"]["added"] == 1


@pytest.mark.parametrize(
    ("display_name", "greeting"),
    [("Anna Sonntag", "Anna"), (None, ""), ("ea9604703b31", ""), ("anna@example.com", "")],
)
def test_the_id_of_an_account_is_no_name(client, db_session, display_name, greeting):
    """The app's token knows only the account's id, which single sign-on makes a long hash."""
    db_session.add(UserProfile(user_id="ea9604703b31", display_name=display_name))
    db_session.commit()
    with signed_in(client, "ea9604703b31", id="ea9604703b31", preferred_username="ea9604703b31") as session:
        assert session.get("/api/mobile/start").json()["greeting_name"] == greeting
