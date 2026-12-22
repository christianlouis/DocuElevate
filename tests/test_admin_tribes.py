"""Tests for shared Tribes: operator page (/admin/tribes) and Tribe admin page (/tribe), #1431."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.models import Tenant, Tribe, TribeMembership, UserProfile
from app.utils.tribe_scope import personal_tribe_id, shared_tribe_id

ADMIN = {"is_admin": True, "preferred_username": "operator"}


@pytest.fixture
def accounts(db_session):
    """Three accounts with personal Tribes, one shared Tribe and the quarantine."""
    db_session.add(Tenant(id="default", name="Default"))
    for user in ("christian", "julia", "kunde"):
        db_session.add(UserProfile(user_id=user))
        tribe_id = personal_tribe_id(user, "default")
        db_session.add(Tribe(id=tribe_id, tenant_id="default", name=f"Personal space for {user}"))
        db_session.add(TribeMembership(tenant_id="default", tribe_id=tribe_id, user_id=user, role="admin"))
    db_session.add(Tribe(id="default-quarantine", tenant_id="default", name="Unassigned intake quarantine"))
    db_session.add(Tribe(id="cust", tenant_id="default", name="Customer"))
    db_session.add(TribeMembership(tenant_id="default", tribe_id="cust", user_id="kunde", role="admin"))
    db_session.commit()


def _request(user: str = "operator") -> MagicMock:
    request = MagicMock()
    request.session = {"user": {"sub": user}}
    request.client = MagicMock(host="127.0.0.1")
    return request


def _call(fn, *args):
    with patch("app.api.admin_tribes.get_current_owner_id", return_value="operator"):
        return fn(_request(), *args)


@pytest.mark.unit
class TestOperatorApi:
    def test_list_hides_personal_and_quarantine(self, db_session, accounts):
        from app.api.admin_tribes import list_shared_tribes

        result = _call(list_shared_tribes, ADMIN, db_session)
        assert [t["id"] for t in result["tribes"]] == ["cust"]
        assert result["tribes"][0]["members"] == [{"user_id": "kunde", "role": "admin"}]
        assert result["tribes"][0]["ai_key"]["configured"] is False
        assert {"christian", "julia", "kunde"} <= set(result["users"])

    def test_create_add_and_remove_members(self, db_session, accounts):
        from app.api.admin_tribes import (
            TribeCreate,
            TribeMemberAdd,
            add_tribe_member,
            create_shared_tribe,
            remove_tribe_member,
        )

        created = _call(
            create_shared_tribe, TribeCreate(name="  Familie  Louis ", admin_user_id="christian"), ADMIN, db_session
        )
        tribe_id = shared_tribe_id("Familie Louis", "default")
        assert created["id"] == tribe_id
        assert created["name"] == "Familie Louis"
        assert created["members"] == [{"user_id": "christian", "role": "admin"}]

        result = _call(add_tribe_member, tribe_id, TribeMemberAdd(user_id="julia"), ADMIN, db_session)
        assert {"user_id": "julia", "role": "member"} in result["members"]
        with pytest.raises(HTTPException) as exc:
            _call(add_tribe_member, tribe_id, TribeMemberAdd(user_id="julia"), ADMIN, db_session)
        assert exc.value.status_code == 409

        # The last admin stays.
        with pytest.raises(HTTPException) as exc:
            _call(remove_tribe_member, tribe_id, "christian", ADMIN, db_session)
        assert exc.value.status_code == 409
        result = _call(remove_tribe_member, tribe_id, "julia", ADMIN, db_session)
        assert result["members"] == [{"user_id": "christian", "role": "admin"}]

    def test_create_rejects_duplicates_and_unknown_accounts(self, db_session, accounts):
        from app.api.admin_tribes import TribeCreate, create_shared_tribe

        with pytest.raises(HTTPException) as exc:
            _call(create_shared_tribe, TribeCreate(name="customer", admin_user_id="kunde"), ADMIN, db_session)
        assert exc.value.status_code == 409
        with pytest.raises(HTTPException) as exc:
            _call(create_shared_tribe, TribeCreate(name="Neu", admin_user_id="nobody"), ADMIN, db_session)
        assert exc.value.status_code == 400

    def test_personal_and_quarantine_cannot_be_changed(self, db_session, accounts):
        from app.api.admin_tribes import TribeMemberAdd, add_tribe_member

        for tribe_id in (personal_tribe_id("julia", "default"), "default-quarantine", "missing"):
            with pytest.raises(HTTPException) as exc:
                _call(add_tribe_member, tribe_id, TribeMemberAdd(user_id="christian"), ADMIN, db_session)
            assert exc.value.status_code == 404

    def test_changes_are_audited(self, db_session, accounts):
        from app.api.admin_tribes import TribeMemberAdd, add_tribe_member
        from app.models import AuditLog

        _call(add_tribe_member, "cust", TribeMemberAdd(user_id="julia"), ADMIN, db_session)
        entry = db_session.query(AuditLog).filter(AuditLog.action == "tribe.member_add").one()
        assert entry.resource_id == "cust"
        assert entry.user == "operator"

    def test_http_requires_instance_admin(self, client, accounts):
        with patch("app.auth.require_admin", side_effect=HTTPException(status_code=403)):
            assert client.get("/api/admin/tribes").status_code == 403
        with patch("app.auth.require_admin", return_value=ADMIN):
            response = client.get("/api/admin/tribes")
        assert response.status_code == 200
        assert [t["id"] for t in response.json()["tribes"]] == ["cust"]


@pytest.mark.unit
class TestPages:
    def test_admin_page_only_for_admins(self, client):
        with patch("app.views.admin_tribes.get_admin_user", return_value=None):
            assert client.get("/admin/tribes", follow_redirects=False).status_code == 302
        with patch("app.views.admin_tribes.get_admin_user", return_value=ADMIN):
            response = client.get("/admin/tribes")
        assert response.status_code == 200
        assert "adminTribes()" in response.text

    def test_manage_home_opens_the_only_managed_tribe(self, client, accounts):
        with patch("app.views.tribe_manage.get_current_owner_id", return_value="kunde"):
            response = client.get("/tribe", follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/tribe/cust"

    def test_manage_home_without_tribe_explains(self, client, accounts):
        with patch("app.views.tribe_manage.get_current_owner_id", return_value="julia"):
            response = client.get("/tribe")
        assert response.status_code == 200
        assert "/account/tribes" in response.text

    def test_manage_page_only_for_that_tribes_admins(self, client, accounts, db_session):
        db_session.add(TribeMembership(tenant_id="default", tribe_id="cust", user_id="julia", role="member"))
        db_session.commit()
        for user in ("julia", "christian"):
            with patch("app.views.tribe_manage.get_current_owner_id", return_value=user):
                response = client.get("/tribe/cust", follow_redirects=False)
            assert response.status_code == 302
            assert response.headers["location"] == "/tribe"
        with patch("app.views.tribe_manage.get_current_owner_id", return_value="kunde"):
            response = client.get("/tribe/cust")
        assert response.status_code == 200
        assert "tribeManage()" in response.text
        assert "Customer" in response.text

    def test_personal_tribe_is_not_managed_here(self, db_session, accounts):
        from app.views.tribe_manage import managed_tribes

        assert managed_tribes(db_session, "christian") == []
        assert managed_tribes(db_session, "kunde") == [{"id": "cust", "name": "Customer"}]


@pytest.mark.unit
class TestInvitationMail:
    def _invite(self, db_session, invitee: str, email_host: str | None = "smtp.example.com"):
        from app.api.tribes import InvitationCreate, create_invitation

        request = MagicMock()
        request.session = {"user": {"sub": "kunde", "name": "Kunde K"}}
        request.base_url = "https://docs.example.com/"
        request.headers = {}
        request.cookies = {}
        with (
            patch("app.api.tribes.get_current_owner_id", return_value="kunde"),
            patch("app.config.settings.email_host", email_host),
            patch("app.config.settings.public_base_url", None),
            patch("app.utils.local_auth._smtp_send") as smtp,
        ):
            result = create_invitation(request, "cust", InvitationCreate(invitee_id=invitee), db_session)
        return result, smtp

    def test_email_invitee_gets_mail_with_link(self, db_session, accounts):
        result, smtp = self._invite(db_session, "julia@example.com")
        assert result["email_sent"] is True
        subject, html_body, plain_body, recipient = smtp.call_args.args
        assert recipient == "julia@example.com"
        assert "Customer" in subject and "Kunde K" in subject
        link = f"https://docs.example.com/invite/{result['token']}"
        assert f"{link}?m=" in plain_body
        assert link in html_body

    def test_names_are_escaped_in_html(self, db_session, accounts):
        tribe = db_session.get(Tribe, "cust")
        tribe.name = "<b>Evil</b>"
        db_session.commit()
        _result, smtp = self._invite(db_session, "julia@example.com")
        html_body = smtp.call_args.args[1]
        assert "<b>Evil</b>" not in html_body
        assert "&lt;b&gt;Evil&lt;/b&gt;" in html_body

    def test_no_mail_for_usernames_or_without_smtp(self, db_session, accounts):
        result, smtp = self._invite(db_session, "julia")
        assert result["email_sent"] is False
        smtp.assert_not_called()
        result, smtp = self._invite(db_session, "emma@example.com", email_host=None)
        assert result["email_sent"] is False
        smtp.assert_not_called()

    def test_mail_failure_keeps_the_invitation(self, db_session, accounts):
        from app.api.tribes import InvitationCreate, create_invitation

        request = MagicMock()
        request.session = {"user": {"sub": "kunde"}}
        request.base_url = "https://docs.example.com/"
        with (
            patch("app.api.tribes.get_current_owner_id", return_value="kunde"),
            patch("app.config.settings.email_host", "smtp.example.com"),
            patch("app.utils.local_auth._smtp_send", side_effect=RuntimeError("down")),
        ):
            result = create_invitation(request, "cust", InvitationCreate(invitee_id="julia@example.com"), db_session)
        assert result["email_sent"] is False
        assert result["token"]
