"""Data for the new screens of the iPhone app (#1759)."""

import pytest

from app.config import settings
from app.models import IntegrationDirection, UserIntegration, UserProfile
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
        assert (answer["letters"], answer["new_letters"]) == (1, 1)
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
