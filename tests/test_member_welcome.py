"""Welcome page for invited members (#1597) and "Where your documents are" (#1598)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.api.local_auth import CURRENT_PRIVACY_VERSION, CURRENT_TERMS_VERSION
from app.config import settings
from app.models import Tribe, TribeInvitation, TribeMembership, UserImapAccount, UserIntegration, UserProfile
from app.services.document_places import describe_destination, places_for
from app.services.tribe_invitations import tribe_joined_as_guest
from app.utils.start_page import load_checklist_state
from app.utils.tribe_scope import ensure_personal_scope
from tests.test_tribes_api import _shared_tribe

JULIA = "julia@example.com"
NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
CONSENT = {
    "accept_terms": True,
    "accept_privacy": True,
    "terms_version": CURRENT_TERMS_VERSION,
    "privacy_version": CURRENT_PRIVACY_VERSION,
}


@pytest.fixture
def session():
    data: dict = {"user": {"sub": JULIA, "email": JULIA}}
    with (
        patch("starlette.requests.Request.session", new_callable=lambda: property(lambda self: data)),
        patch.object(settings, "auth_enabled", True),
        patch("app.auth.get_current_user", side_effect=lambda request: data.get("user")),
    ):
        yield data


@pytest.fixture
def tribe(db_session) -> Tribe:
    tribe = _shared_tribe(db_session)
    db_session.add_all(
        [
            UserProfile(user_id="admin", display_name="Christian"),
            UserProfile(user_id=JULIA, display_name="Julia"),
        ]
    )
    ensure_personal_scope(db_session, JULIA)
    db_session.commit()
    return tribe


def _join(db, tribe: Tribe, role: str = "member") -> None:
    db.add(TribeMembership(tenant_id=tribe.tenant_id, tribe_id=tribe.id, user_id=JULIA, role=role))
    db.commit()


def _destination(owner: str, config: dict, **kwargs) -> UserIntegration:
    return UserIntegration(
        owner_id=owner,
        direction="DESTINATION",
        integration_type=kwargs.pop("integration_type", "DROPBOX"),
        name=kwargs.pop("name", "Ablage"),
        config=json.dumps(config),
        **kwargs,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("itype", "config", "label", "url"),
    [
        ("DROPBOX", {"folder": "/Julia"}, "Dropbox › Julia", "https://www.dropbox.com/home/Julia"),
        ("DROPBOX", {}, "Dropbox › DocuElevate", "https://www.dropbox.com/home/DocuElevate"),
        (
            "DROPBOX",
            {"folder": "/Meine Post/{Eingangsjahr}ff/{Bereich}"},
            "Dropbox › Meine Post › 2026ff",
            "https://www.dropbox.com/home/Meine%20Post/2026ff",
        ),
        ("ONEDRIVE", {"folder_path": "Dokumente/Post"}, "OneDrive › Dokumente › Post", None),
        ("S3", {"bucket": "archiv", "folder_prefix": "post/"}, "Amazon S3 › archiv › post", None),
        (
            "WEBDAV",
            {"url": "https://user:secret@dav.example.com/remote", "folder": "/Post"},
            "WebDAV › dav.example.com › Post",
            None,
        ),
        ("GOOGLE_DRIVE", {"folder_id": "1aB_c-9"}, "Google Drive", "https://drive.google.com/drive/folders/1aB_c-9"),
        ("GOOGLE_DRIVE", {"folder_id": "x/../y"}, "Google Drive", None),
        ("SFTP", {"host": "nas.example.com", "folder": "/post"}, "SFTP › nas.example.com › post", None),
        ("EMAIL", {"recipient": "archiv@example.com"}, "E-Mail › archiv@example.com", None),
    ],
)
def test_describe_destination(itype: str, config: dict, label: str, url: str | None) -> None:
    assert describe_destination(itype, config, now=NOW) == (label, url)


@pytest.mark.integration
class TestPlaces:
    def test_only_own_active_destinations(self, db_session, tribe):
        db_session.add_all(
            [
                _destination(JULIA, {"folder": "/Julia"}),
                _destination(JULIA, {"folder": "/Alt"}, is_active=False),
                _destination("admin", {"folder": "/Christian"}),
                _destination(JULIA, {}, integration_type="VECTOR_DATABASE"),
            ]
        )
        db_session.commit()
        assert [place.label for place in places_for(db_session, JULIA)] == ["Dropbox › Julia"]
        assert places_for(db_session, None) == []

    def test_borrowed_folder_names_the_lender_and_has_no_link(self, client, session, db_session, tribe):
        db_session.add(_destination(JULIA, {"folder": "/Julia"}, credentials_owner_id="admin"))
        db_session.commit()
        place = places_for(db_session, JULIA)[0]
        assert (place.borrowed, place.lender, place.url) == (True, "Christian", None)

        with patch("app.database.SessionLocal") as factory:
            factory.return_value.__enter__.return_value = db_session
            page = client.get("/account/places")
        assert page.status_code == 200
        assert "Dropbox › Julia" in page.text
        assert "ask Christian to share it with you" in page.text
        assert "dropbox.com/home" not in page.text


@pytest.mark.integration
class TestWelcome:
    def test_invited_member_sees_the_welcome_without_plans(self, client, session, db_session, tribe):
        _join(db_session, tribe)
        db_session.add_all(
            [
                _destination(JULIA, {"folder": "/Julia"}),
                _destination("admin", {"folder": "/Geheim"}),
                UserImapAccount(
                    owner_id=JULIA, name="Post", host="imap.example.com", port=993, username="post@example.com"
                ),
            ]
        )
        db_session.commit()
        page = client.get("/onboarding")
        assert page.status_code == 200
        assert "memberWelcome()" in page.text and "Welcome, Julia!" in page.text
        assert tribe.name in page.text
        assert "Dropbox › Julia" in page.text and "Geheim" not in page.text
        assert "post@example.com" in page.text
        assert "/api/onboarding/plan" not in page.text

    def test_self_registered_user_gets_the_full_wizard(self, client, session, tribe):
        page = client.get("/onboarding")
        assert page.status_code == 200
        assert "memberWelcome()" not in page.text
        assert "/api/onboarding/plan" in page.text

    def test_who_counts_as_invited(self, db_session, tribe):
        assert tribe_joined_as_guest(db_session, JULIA) is None
        assert tribe_joined_as_guest(db_session, None) is None
        # The person who set up a Tribe in the wizard is its admin without an invitation.
        _join(db_session, tribe, role="admin")
        assert tribe_joined_as_guest(db_session, JULIA) is None
        db_session.add(
            TribeInvitation(
                tenant_id=tribe.tenant_id,
                tribe_id=tribe.id,
                invitee_id=JULIA,
                token_hash="t" * 64,
                invited_by="admin",
                accepted_by=JULIA,
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
        )
        db_session.commit()
        assert tribe_joined_as_guest(db_session, JULIA).id == tribe.id

    def test_finishing_records_consent_and_opens_the_documents(self, client, session, db_session, tribe):
        _join(db_session, tribe)
        session["post_onboarding_redirect"] = "/upload"
        with patch("app.api.onboarding.legal_pages_enabled", return_value=True):
            refused = client.post("/api/onboarding/complete", json={**CONSENT, "accept_terms": False})
            done = client.post("/api/onboarding/complete", json=CONSENT)
        assert refused.status_code == 422
        assert done.json() == {"success": True, "redirect_url": "/files"}
        profile = db_session.query(UserProfile).filter(UserProfile.user_id == JULIA).one()
        db_session.refresh(profile)
        assert profile.onboarding_completed is True
        assert profile.terms_accepted_version == CURRENT_TERMS_VERSION
        assert load_checklist_state(profile)["dismissed"] is True

    def test_own_post_leads_to_the_guided_setup_and_keeps_its_steps(self, client, session, db_session, tribe):
        """Somebody who lives at another address gets their own letters too."""
        _join(db_session, tribe)
        assert "Add my own post" in client.get("/onboarding").text
        done = client.post("/api/onboarding/complete", json={**CONSENT, "next_step": "guided"})
        assert done.json() == {"success": True, "redirect_url": "/setup/guided"}
        profile = db_session.query(UserProfile).filter(UserProfile.user_id == JULIA).one()
        db_session.refresh(profile)
        assert profile.onboarding_completed is True
        assert load_checklist_state(profile)["dismissed"] is False

    def test_finishing_the_full_wizard_leads_to_the_guided_setup(self, client, session, db_session, tribe):
        done = client.post("/api/onboarding/complete", json=CONSENT)
        assert done.json()["redirect_url"] == "/setup/guided"
        profile = db_session.query(UserProfile).filter(UserProfile.user_id == JULIA).one()
        assert load_checklist_state(profile)["dismissed"] is False


@pytest.mark.integration
def test_at_home_only_invited_people_accept_terms(client, db_session, session, monkeypatch):
    """The setup at home shows no terms, so it must end without them, also with open registration (#1151)."""
    monkeypatch.setattr(settings, "home_mode", True)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "allow_local_signup", True)
    nothing = {"accept_terms": False, "accept_privacy": False, "terms_version": "", "privacy_version": ""}

    assert client.post("/api/onboarding/complete", json=nothing).status_code == 200
    assert db_session.query(UserProfile).filter_by(user_id=JULIA).one().terms_accepted_at is None

    tribe = _shared_tribe(db_session)
    db_session.add(TribeMembership(tenant_id=tribe.tenant_id, tribe_id=tribe.id, user_id=JULIA, role="member"))
    db_session.commit()
    assert client.post("/api/onboarding/complete", json=nothing).status_code == 422
    assert client.post("/api/onboarding/complete", json=CONSENT).status_code == 200
