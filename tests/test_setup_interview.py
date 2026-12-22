"""The guided setup (#1607). Invented data."""

from __future__ import annotations

import itertools
import json
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import FileRecord, MobileDevice, UserContextProfile, UserImapAccount, UserIntegration, UserProfile
from app.services import setup_interview as si
from app.services.setup_interview import INTAKES, PLACES, InterviewAnswers, filing_folder, step_keys
from app.utils.start_page import load_checklist_state
from app.utils.tribe_scope import ensure_document_scope

TINE = "tine@example.com"
BEN = "ben@example.com"
URL = "/api/onboarding/interview"
ANSWERS = {"places": ["paper", "mail"], "intake": "scanner_mail", "self_employed": True, "filing": "recommended"}


@pytest.fixture
def session(monkeypatch):
    """Requests come from the person in ``session["user"]``."""
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_context_mirror", lambda *a, **k: 0)
    data: dict = {"user": {"sub": TINE, "email": TINE}}
    with (
        patch("starlette.requests.Request.session", new_callable=lambda: property(lambda self: data)),
        patch.object(settings, "auth_enabled", True),
        patch.object(settings, "multi_user_enabled", True),
        patch("app.auth.get_current_user", side_effect=lambda request: data.get("user")),
    ):
        yield data


def _destination(db, folder: str | None, owner: str = TINE, itype: str = "DROPBOX", **kwargs) -> int:
    key = {"S3": "folder_prefix", "ONEDRIVE": "folder_path"}.get(itype, "folder")
    row = UserIntegration(
        owner_id=owner,
        direction=kwargs.pop("direction", "DESTINATION"),
        integration_type=itype,
        name=f"Ziel {itype}",
        config=json.dumps({"extra": 1} if folder is None else {key: folder, "extra": 1}),
        **{"is_active": True, **kwargs},
    )
    db.add(row)
    db.commit()
    return int(row.id)


def _config(db, integration_id: int) -> dict:
    db.expire_all()
    return json.loads(db.get(UserIntegration, integration_id).config)


def _profile(db, owner: str = TINE) -> UserProfile:
    db.expire_all()
    return db.query(UserProfile).filter(UserProfile.user_id == owner).one()


# -- answers to steps ----------------------------------------------------------


@pytest.mark.unit
def test_every_combination_of_answers_gives_the_expected_steps():
    combinations = [
        (places, intake)
        for size in range(len(PLACES) + 1)
        for places in itertools.combinations(PLACES, size)
        for intake in INTAKES
    ]
    assert len(combinations) == 16 * 3
    for places, intake in combinations:
        expected = [intake] if intake != "phone" else []
        expected += ["app"] if intake == "phone" or "photos" in places else []
        expected += ["small_stack"] if "paper" in places else []
        expected += ["forward_mails"] if "mail" in places else []
        expected += ["old_files"] if "cloud" in places else []
        for self_employed, filing in itertools.product((True, False), ("simple", "recommended")):
            answers = InterviewAnswers(places=places, intake=intake, self_employed=self_employed, filing=filing)
            assert step_keys(answers) == expected, (places, intake)
            assert expected, "there is always something to do"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("folder", "simple", "recommended"),
    [
        ("/Post", "/Post/{Eingangsjahr}", "/Post/{Standardablage}"),
        ("/Post/", "/Post/{Eingangsjahr}", "/Post/{Standardablage}"),
        ("/", "/{Eingangsjahr}", "/{Standardablage}"),
        ("", "/{Eingangsjahr}", "/{Standardablage}"),
        ("/Post/2026ff", "/Post/{Eingangsjahr}ff", "/Post/{Standardablage}"),
        ("/2026/Post", "/{Eingangsjahr}/Post", "/Post/{Standardablage}"),
        ("/Post/{Eingangsjahr}ff", None, "/Post/{Standardablage}"),
        ("/Post/{Standardablage}", "/Post/{Eingangsjahr}", None),
        ("/Post/{default_tree}", "/Post/{Eingangsjahr}", None),
        # Built by hand: never replaced.
        ("/Post/{Bereich}", None, None),
        ("/Post/{Eingangsjahr}/{Monat}", None, None),
        ("/Post/{Dokumentjahr}", None, None),
    ],
)
def test_filing_folder(folder, simple, recommended):
    assert filing_folder(folder, "simple") == simple
    assert filing_folder(folder, "recommended") == recommended


# -- API -----------------------------------------------------------------------


@pytest.mark.integration
class TestInterview:
    def test_questions_before_the_answers(self, client, session):
        view = client.get(URL, headers={"Accept-Language": "de"}).json()
        assert [question["key"] for question in view["questions"]] == ["places", "intake", "self_employed", "filing"]
        assert view["questions"][0]["title"] == "Wo liegen deine Unterlagen heute?"
        assert (view["answers"], view["steps"], view["filing"]) == (None, [], None)

    def test_answers_are_kept_with_the_journey_and_give_steps(self, client, session, db_session):
        db_session.add(
            UserProfile(
                user_id=TINE,
                onboarding_journey_state=json.dumps({"completed": ["profile"], "start_checklist": {"dismissed": True}}),
            )
        )
        target = _destination(db_session, "/Post")
        view = client.put(URL, json=ANSWERS).json()
        assert view["answers"] == ANSWERS
        assert [step["key"] for step in view["steps"]] == ["scanner_mail", "small_stack", "forward_mails"]
        assert not any(step["done"] for step in view["steps"])
        assert view["filing"] == {
            "confirmed": False,
            "destinations": [
                {"id": target, "name": "Ziel DROPBOX", "current": "/Post", "folder": "/Post/{Standardablage}"}
            ],
        }
        profile = _profile(db_session)
        journey = json.loads(profile.onboarding_journey_state)
        assert journey["interview"] == ANSWERS and journey["completed"] == ["profile"]
        assert load_checklist_state(profile)["dismissed"] is False
        # Nothing else changed yet.
        assert profile.filing_structure is None
        assert _config(db_session, target)["folder"] == "/Post"
        # The older steps of the wizard keep the answers.
        assert client.post("/api/onboarding/progress", json={"current_step": 2}).status_code == 200
        assert client.get(URL).json()["answers"] == ANSWERS

    @pytest.mark.parametrize(
        "change",
        [{"places": ["attic"]}, {"intake": "fax"}, {"filing": "topics"}, {"self_employed": None}, {"more": 1}],
    )
    def test_unknown_answers_are_refused(self, client, session, change):
        assert client.put(URL, json={**ANSWERS, **change}).status_code == 422

    def test_steps_are_done_by_what_exists(self, client, session, db_session):
        db_session.add_all(
            [
                UserImapAccount(owner_id=TINE, name="Post", host="imap.example.com", username=TINE, password="x"),
                MobileDevice(owner_id=TINE, push_token="t", platform="ios"),
                FileRecord(owner_id=BEN, filehash="b", local_filename="b.pdf", file_size=1),
            ]
        )
        _destination(db_session, "/Alt", itype="WATCH_FOLDER", direction="SOURCE")
        body = {**ANSWERS, "places": list(PLACES)}
        done = {step["key"]: step["done"] for step in client.put(URL, json=body).json()["steps"]}
        assert done == {
            "scanner_mail": True,
            "app": True,
            "small_stack": False,  # someone else's document does not count
            "forward_mails": True,
            "old_files": True,
        }

    def test_needs_a_sign_in(self, client, session):
        session.pop("user")
        assert client.get(URL, follow_redirects=False).status_code in (302, 401)
        assert client.put(URL, json=ANSWERS, follow_redirects=False).status_code in (302, 401)
        assert client.post(f"{URL}/filing", json={}, follow_redirects=False).status_code in (302, 401)


@pytest.mark.integration
class TestFiling:
    def test_by_year_sets_the_template_after_the_confirmation(self, client, session, db_session):
        dropbox = _destination(db_session, "/Post")
        unset = _destination(db_session, None)
        s3 = _destination(db_session, "", itype="S3")
        own = _destination(db_session, "/Post/{Bereich}")
        off = _destination(db_session, "/Aus", is_active=False)
        source = _destination(db_session, "/Quelle", itype="WATCH_FOLDER", direction="SOURCE")
        view = client.put(URL, json={**ANSWERS, "filing": "simple", "self_employed": False}).json()
        shown = {item["id"]: item["folder"] for item in view["filing"]["destinations"]}
        assert shown == {dropbox: "/Post/{Eingangsjahr}", unset: "/DocuElevate/{Eingangsjahr}", s3: "{Eingangsjahr}"}
        assert _config(db_session, dropbox)["folder"] == "/Post", "nothing changes without a click"

        # S3 stays as it is: the person took the tick away.
        body = {"destinations": [{"id": key, "folder": shown[key]} for key in (dropbox, unset)]}
        after = client.post(f"{URL}/filing", json=body).json()
        assert after["filing"]["confirmed"] is True
        assert _config(db_session, dropbox) == {"folder": "/Post/{Eingangsjahr}", "extra": 1}
        assert _config(db_session, unset)["folder"] == "/DocuElevate/{Eingangsjahr}"
        assert _config(db_session, s3)["folder_prefix"] == ""
        assert _config(db_session, own)["folder"] == "/Post/{Bereich}"
        assert _config(db_session, off)["folder"] == "/Aus"
        assert _config(db_session, source)["folder"] == "/Quelle"
        assert _profile(db_session).filing_structure == "simple"

    def test_recommended_and_self_employed_open_the_business_folders(self, client, session, db_session):
        client.put(URL, json=ANSWERS)
        assert client.post(f"{URL}/filing", json={}).status_code == 200
        assert _profile(db_session).filing_structure == "recommended"
        assert db_session.query(UserContextProfile).filter_by(owner_id=TINE).one().has_business is True
        # A changed answer has to be confirmed again, any other change does not.
        assert client.put(URL, json={**ANSWERS, "places": []}).json()["filing"]["confirmed"] is True
        assert client.put(URL, json={**ANSWERS, "self_employed": False}).json()["filing"]["confirmed"] is False

    def test_only_what_was_shown_is_written(self, client, session, db_session):
        target = _destination(db_session, "/Post")
        assert client.post(f"{URL}/filing", json={}).status_code == 409, "no answers yet"
        client.put(URL, json=ANSWERS)
        body = {"destinations": [{"id": target, "folder": "/Elsewhere"}]}
        assert client.post(f"{URL}/filing", json=body).status_code == 409
        assert _config(db_session, target)["folder"] == "/Post"
        assert _profile(db_session).filing_structure is None

    @pytest.mark.security
    def test_other_people_are_out_of_reach(self, client, session, db_session):
        target = _destination(db_session, "/Post")
        client.put(URL, json=ANSWERS)
        session["user"] = {"sub": BEN, "email": BEN}
        assert client.get(URL).json()["answers"] is None
        assert client.put(URL, json=ANSWERS).json()["filing"]["destinations"] == []
        body = {"destinations": [{"id": target, "folder": "/Post/{Standardablage}"}]}
        assert client.post(f"{URL}/filing", json=body).status_code == 409
        assert _config(db_session, target)["folder"] == "/Post"


# -- pages ---------------------------------------------------------------------


@pytest.mark.integration
class TestPages:
    def test_page_shows_questions_and_own_documents(self, client, session, db_session):
        placed = {"ablage": {"sphere": "private", "file_kind": "permanent", "area": "insurance"}}
        for owner, title in ((TINE, "</script>Police"), (BEN, "Bens Brief")):
            tenant_id, tribe_id = ensure_document_scope(db_session, owner)
            db_session.add(
                FileRecord(
                    owner_id=owner,
                    tenant_id=tenant_id,
                    tribe_id=tribe_id,
                    filehash=title,
                    local_filename="x.pdf",
                    file_size=1,
                    document_title=title,
                    ai_metadata=json.dumps(placed),
                )
            )
        db_session.commit()
        page = client.get("/setup/guided", headers={"Accept-Language": "de"})
        assert page.status_code == 200
        assert "Wo liegen deine Unterlagen heute?" in page.text and "Jahr und Dauerakte" in page.text
        assert "Police" in page.text and "</script>Police" not in page.text
        assert "Bens Brief" not in page.text

    def test_examples_say_what_the_structure_does(self, client, session, db_session):
        request = type("R", (), {"state": None})()
        with patch.object(si, "_own_examples", return_value={"simple": [], "recommended": []}):
            found = si.examples(db_session, request, TINE, "de")
        assert found["recommended"]["private"][0] == "Privat › Dauerakte › Verträge und Abos › Mietvertrag.pdf"
        assert not any("Geschäftlich" in line for line in found["recommended"]["private"])
        assert "Geschäftlich" in found["recommended"]["business"][-1]
        assert found["simple"]["business"][-1].endswith("› Kundenrechnung.pdf")

    def test_start_page_leads_to_the_next_open_step(self, client, session, db_session):
        client.put(URL, json=ANSWERS)
        page = client.get("/", headers={"Accept-Language": "de"}).text
        assert "Scanner verbinden" in page and 'href="/setup/scanner"' in page
        db_session.add(
            UserImapAccount(owner_id=TINE, name="Post", host="imap.example.com", username=TINE, password="x")
        )
        db_session.commit()
        assert "Mit einem kleinen Stapel anfangen" in client.get("/", headers={"Accept-Language": "de"}).text

    def test_without_accounts_there_is_no_guided_setup(self, client):
        with patch.object(settings, "auth_enabled", False):
            response = client.get("/setup/guided", follow_redirects=False)
        assert response.status_code == 302 and response.headers["location"] == "/setup/overview"
