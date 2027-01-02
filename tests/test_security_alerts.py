"""Warnings about unusual sign-ins and changed security settings."""

import datetime as dt
import gzip
import json
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from app.config import settings
from app.middleware.request_origin import DEVICE_COOKIE, NEW_DEVICE_KEY, current_request
from app.models import InAppNotification, LocalUser, LoginDevice, MobileDevice, SecurityEvent, UserSession
from app.services import security_alerts, security_events
from app.tasks.security_alerts import send_security_alerts, tend_security_events
from app.utils import ip_origin
from app.utils.local_auth import hash_password
from app.utils.notification import notify_over
from app.utils.session_manager import revoke_all_sessions
from app.utils.settings_service import delete_setting_from_db, save_setting_to_db

pytestmark = pytest.mark.unit

UA = "Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/140.0 Safari/537.36"
ANNA = {"sub": "anna@example.org", "preferred_username": "anna"}
BOSS = {"sub": "boss", "preferred_username": "boss", "is_admin": True}
BUILTIN = {"id": "admin", "preferred_username": "admin", "is_admin": True}


@pytest.fixture(autouse=True)
def outside(monkeypatch, tmp_path, db_session):
    """Switch the warnings on and catch everything that would leave the instance."""
    monkeypatch.setattr(settings, "security_alerts_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "email_host", None)
    monkeypatch.setattr(settings, "notification_urls", ["json://old.example.org"])
    factory = sessionmaker(bind=db_session.get_bind())
    monkeypatch.setattr("app.utils.user_notification.SessionLocal", factory)
    monkeypatch.setattr("app.utils.push_notification.SessionLocal", factory)
    sent = MagicMock()
    with (
        patch("app.utils.notification.send_notification", sent.operator),
        patch("app.utils.push_notification.send_expo_push_notification", sent.push),
        patch("app.utils.local_auth._smtp_send", sent.mail),
    ):
        yield sent


def _request(ip="203.0.113.5", cookie=None, user=None):
    headers = [(b"user-agent", UA.encode()), (b"x-forwarded-for", ip.encode())]
    if cookie:
        headers.append((b"cookie", f"{DEVICE_COOKIE}={cookie}".encode()))
    session = {"user": user} if user else {}
    return Request({"type": "http", "headers": headers, "session": session, NEW_DEVICE_KEY: {}})


def _login(db, user=ANNA, method="local", **where):
    request = _request(**where)
    db.add(
        UserSession(
            session_token=f"t{db.query(UserSession).count()}",
            user_id=user.get("sub") or user["preferred_username"],
            expires_at=dt.datetime(2099, 1, 1),
        )
    )
    db.commit()
    security_events.note_login(db, request, user, method)
    return request.scope[NEW_DEVICE_KEY].get("value")


def _reasons(db):
    return security_alerts.reasons_of(db.query(SecurityEvent).order_by(SecurityEvent.id.desc()).first())


def _texts(db, owner="anna@example.org"):
    return [row.message for row in db.query(InAppNotification).filter_by(owner_id=owner).order_by(InAppNotification.id)]


class TestSignIns:
    def test_known_device_is_quiet_and_a_new_one_is_reported(self, db_session, outside):
        cookie = _login(db_session)
        assert security_alerts.run(db_session)["messages"] == 0  # the first sign-in of an account
        assert _login(db_session, cookie=cookie) is None
        assert security_alerts.run(db_session)["messages"] == 0

        _login(db_session)
        assert security_alerts.run(db_session)["messages"] == 1
        (text,) = _texts(db_session)
        assert "anna" in text and "Chrome on Windows" in text and "203.0.113.5" in text and "not seen before" in text
        outside.operator.assert_not_called()
        assert security_alerts.run(db_session) == {"events": 0, "messages": 0}

    def test_an_account_that_existed_before_is_warned_at_its_first_recorded_sign_in(self, db_session):
        db_session.add(UserSession(session_token="old", user_id=ANNA["sub"], expires_at=dt.datetime(2099, 1, 1)))
        _login(db_session)
        security_alerts.run(db_session)
        assert _reasons(db_session) == ["new_device"]

    def test_the_cookie_of_another_account_does_not_help(self, db_session):
        cookie = _login(db_session)
        _login(db_session, user=BOSS)
        _login(db_session, user=BOSS, cookie=cookie)
        security_alerts.run(db_session)
        assert _reasons(db_session) == ["new_device"]

    def test_builtin_administrator_is_always_reported(self, db_session, outside):
        cookie = _login(db_session, user=BUILTIN)
        security_alerts.run(db_session)
        _login(db_session, user=BUILTIN, cookie=cookie)
        security_alerts.run(db_session)
        assert outside.operator.call_count == 2

    def test_new_country_is_reported_on_a_known_device(self, db_session):
        places = {"198.51.100.1": ("Home Net", "DE"), "198.51.100.2": ("Phone Net", "DE"), "198.51.100.3": ("X", "US")}
        with patch.object(security_alerts, "look_up", lambda ip: ip_origin.Origin(*places.get(ip, (None, None)))):
            cookie = _login(db_session, ip="198.51.100.1")
            _login(db_session, ip="198.51.100.2", cookie=cookie)
            assert security_alerts.run(db_session)["messages"] == 0
            _login(db_session, ip="198.51.100.3", cookie=cookie)
            security_alerts.run(db_session)
        assert _reasons(db_session) == ["new_country", "new_network"]
        assert "X, US (198.51.100.3)" in _texts(db_session)[0]

    def test_many_sign_ins_are_one_message_an_hour(self, db_session):
        cookie = _login(db_session)
        for _ in range(4):
            _login(db_session, cookie=cookie)
        assert security_alerts.run(db_session)["messages"] == 1
        assert _reasons(db_session) == ["many_logins"]
        _login(db_session, cookie=cookie)
        assert security_alerts.run(db_session)["messages"] == 0

    def test_at_most_four_messages_an_hour(self, db_session):
        _login(db_session)
        for _ in range(6):
            _login(db_session)
            security_alerts.run(db_session)
        texts = _texts(db_session)
        assert len(texts) == security_alerts.MAX_PER_HOUR
        assert "next hour" in texts[-1] and "next hour" not in texts[-2]

    def test_signing_out_everywhere_forgets_the_devices(self, db_session):
        mine, other = _login(db_session), _login(db_session)
        keep = security_events.known_device_hash(_request(cookie=mine))
        revoke_all_sessions(db_session, ANNA["sub"], keep_device=keep)
        security_alerts.run(db_session)
        _login(db_session, cookie=mine)
        security_alerts.run(db_session)
        assert _reasons(db_session) == []
        _login(db_session, cookie=other)
        security_alerts.run(db_session)
        assert _reasons(db_session) == ["new_device"]

    def test_push_ignores_quiet_hours(self, db_session, outside):
        db_session.add(MobileDevice(owner_id=ANNA["sub"], push_token="ExponentPushToken[x]"))
        _login(db_session)
        _login(db_session)
        with patch("app.utils.notification_plan.may_push", return_value=False):
            security_alerts.run(db_session)
        assert outside.push.call_args.kwargs["tokens"] == ["ExponentPushToken[x]"]
        outside.mail.assert_not_called()

    def test_mail_without_the_app_is_escaped(self, db_session, outside, monkeypatch):
        monkeypatch.setattr(settings, "email_host", "mail.example.org")
        security_events.note_app_login(db_session, _request(), ANNA["sub"], "<b>phone</b>")
        security_alerts.run(db_session)
        _title, page, _plain, address = outside.mail.call_args.args
        assert address == ANNA["sub"]
        assert "&lt;b&gt;phone" in page and "<b>phone" not in page

    def test_nothing_is_sent_while_switched_off(self, db_session, outside, monkeypatch):
        monkeypatch.setattr(settings, "security_alerts_enabled", False)
        _login(db_session, user=BUILTIN)
        assert security_alerts.run(db_session) == {"events": 1, "messages": 0}
        assert db_session.query(LoginDevice).count() == 1

    def test_one_failing_channel_does_not_stop_the_others(self, db_session, outside):
        outside.operator.side_effect = RuntimeError("down")
        _login(db_session, user=BOSS, method="oauth")
        security_alerts.run(db_session)
        assert len(_texts(db_session, "boss")) == 1


class TestFailedSignIns:
    def _account(self, db):
        user = LocalUser(email=ANNA["sub"], username="anna", hashed_password=hash_password("x"), is_active=True)
        db.add(user)
        db.commit()

    def test_reported_once_from_the_limit_on(self, db_session, outside):
        self._account(db_session)
        for number in range(4):
            security_events.note_failed_login(db_session, _request(ip=f"203.0.113.{number}"), "Anna", "local")
        assert security_alerts.run(db_session)["messages"] == 0
        security_events.note_failed_login(db_session, _request(), "anna", "local")
        assert security_alerts.run(db_session)["messages"] == 1
        assert "5 failed sign-ins to the account anna" in _texts(db_session)[0]
        security_events.note_failed_login(db_session, _request(), "anna", "local")
        assert security_alerts.run(db_session)["messages"] == 0

    def test_unknown_names_are_not_kept_and_count_for_the_instance(self, db_session, outside):
        for _ in range(security_alerts.FAILED_ANYWHERE):
            security_events.note_failed_login(db_session, _request(), "my-secret-password", "local")
        assert security_alerts.run(db_session)["messages"] == 1
        assert all(row.actor is None for row in db_session.query(SecurityEvent))
        assert "20 failed sign-ins" in outside.operator.call_args.args[1]


class TestAccounts:
    def _add(self, db, user=None, **values):
        token = current_request.set(_request(user=user))
        try:
            account = LocalUser(email="n@example.org", username="new", hashed_password="x", **values)
            db.add(account)
            db.commit()
        finally:
            current_request.reset(token)
        return account

    def test_new_administrator(self, db_session, outside):
        self._add(db_session, is_admin=True)
        security_alerts.run(db_session)
        assert "Somebody without signing in made new an administrator" in outside.operator.call_args.args[1]

    def test_account_that_becomes_administrator(self, db_session):
        account = self._add(db_session)
        assert security_alerts.run(db_session)["messages"] == 0  # signed up on their own
        account.is_admin = True
        db_session.commit()
        assert security_alerts.run(db_session)["messages"] == 1
        account.display_name = "New"
        db_session.commit()
        assert security_alerts.run(db_session)["events"] == 0

    def test_account_created_by_somebody(self, db_session):
        self._add(db_session, user=BOSS)
        security_alerts.run(db_session)
        assert _reasons(db_session) == ["new_account"]


class TestSettings:
    def test_changed_address_names_the_host_only(self, db_session, outside):
        assert save_setting_to_db(db_session, "gotenberg_url", "http://user:secret@other.example.net/x?token=1")
        assert save_setting_to_db(db_session, "admin_password", "very-secret-value")
        security_alerts.run(db_session)
        text = outside.operator.call_args.args[1]
        assert "GOTENBERG_URL, it now points to other.example.net" in text and "ADMIN_PASSWORD" in text
        stored = "".join(str(row.details) for row in db_session.query(SecurityEvent))
        assert "secret" not in text and "secret" not in stored and "token" not in stored

    def test_same_value_and_harmless_settings_stay_quiet(self, db_session):
        save_setting_to_db(db_session, "admin_password", "one")
        security_alerts.run(db_session)
        save_setting_to_db(db_session, "admin_password", "one")
        save_setting_to_db(db_session, "duplicate_check_percent", "85")
        save_setting_to_db(db_session, "dropbox_refresh_token", "renewed")
        assert security_alerts.run(db_session)["events"] == 0
        delete_setting_from_db(db_session, "admin_password")
        assert security_alerts.run(db_session)["messages"] == 1

    def test_over_the_website_without_sign_in(self, db_session, outside):
        token = current_request.set(_request())
        try:
            save_setting_to_db(db_session, "openai_base_url", "https://ai.example.net")
        finally:
            current_request.reset(token)
        security_alerts.run(db_session)
        assert "Somebody without signing in changed OPENAI_BASE_URL" in outside.operator.call_args.args[1]

    @pytest.mark.parametrize(
        ("key", "value"), [("security_alerts_enabled", "false"), ("notification_urls", "json://evil.example.net")]
    )
    def test_silencing_is_reported_over_the_old_address(self, db_session, key, value):
        with patch.object(security_events.threading, "Thread") as thread:
            save_setting_to_db(db_session, key, value)
        urls, _title, body = thread.call_args.kwargs["args"]
        assert urls == ["json://old.example.org"] and key.upper() in body

    def test_letting_admins_in_without_the_provider_is_reported(self, monkeypatch, db_session, outside):
        monkeypatch.setattr(settings, "admin_requires_sso", True)
        save_setting_to_db(db_session, "admin_requires_sso", "false")
        security_alerts.run(db_session)
        assert "ADMIN_REQUIRES_SSO" in outside.operator.call_args.args[1]

    def test_the_last_warning_goes_only_to_the_given_addresses(self):
        with patch("app.utils.notification.apprise.Apprise") as apprise:
            apprise.return_value.notify.return_value = True
            assert notify_over(["json://old.example.org"], "Title", "Text") is True
            apprise.return_value.add.assert_called_once_with(["json://old.example.org"])
            apprise.return_value.notify.side_effect = RuntimeError("down")
            assert notify_over(["json://old.example.org"], "Title", "Text") is False


class TestTasks:
    @pytest.fixture(autouse=True)
    def _database(self, monkeypatch, db_session):
        monkeypatch.setattr("app.tasks.security_alerts.SessionLocal", sessionmaker(bind=db_session.get_bind()))

    def test_new_events_are_sent_once(self, db_session):
        _login(db_session, user=BUILTIN)
        assert send_security_alerts()["messages"] == 1
        assert send_security_alerts()["messages"] == 0

    @pytest.mark.parametrize(("enabled", "renewed"), [(True, True), (False, False)])
    def test_the_list_of_networks_is_only_loaded_when_switched_on(self, monkeypatch, enabled, renewed):
        monkeypatch.setattr(settings, "security_alerts_enabled", enabled)
        with patch.object(ip_origin, "refresh", return_value=True) as refresh:
            assert tend_security_events() == {"deleted": 0, "renewed": renewed}
        assert refresh.called is enabled

    def test_a_failed_download_does_not_stop_the_cleaning(self):
        with patch.object(ip_origin, "refresh", side_effect=OSError("offline")):
            assert tend_security_events() == {"deleted": 0, "renewed": False}


class TestBackups:
    def test_list_is_quiet_on_a_device_known_for_a_week(self, db_session):
        cookie = _login(db_session, user=BOSS, method="oauth")
        security_alerts.run(db_session)
        security_events.note_admin_action(db_session, _request(cookie=cookie, user=BOSS), security_events.BACKUP_LIST)
        assert security_alerts.run(db_session)["messages"] == 1
        db_session.query(LoginDevice).update({"first_seen_at": dt.datetime(2020, 1, 1)})
        db_session.query(SecurityEvent).filter_by(kind=security_events.BACKUP_LIST).delete()
        security_events.note_admin_action(db_session, _request(cookie=cookie, user=BOSS), security_events.BACKUP_LIST)
        assert security_alerts.run(db_session)["messages"] == 0
        security_events.note_admin_action(
            db_session, _request(cookie=cookie, user=BOSS), security_events.BACKUP_DOWNLOAD, name="a.gz"
        )
        assert security_alerts.run(db_session)["messages"] == 1


class TestNetworks:
    def _list(self, path, rows):
        with gzip.open(path, "wt") as file:
            file.writelines("\t".join(row) + "\n" for row in rows)

    def test_look_up(self, tmp_path):
        assert ip_origin.look_up("8.8.8.8") == ip_origin.Origin()
        packed, target = tmp_path / "l.gz", ip_origin._path()
        target.parent.mkdir()
        rows = [
            ("8.8.8.0", "8.8.8.255", "15169", "US", "GOOGLE - Google LLC"),
            ("8.8.9.0", "8.8.9.255", "0", "None", "Not routed"),
            ("2003::", "2003:ff:ffff:ffff:ffff:ffff:ffff:ffff", "3320", "DE", "DTAG"),
        ]
        self._list(packed, rows)
        assert ip_origin._build(packed, target) == 2
        assert ip_origin.look_up("8.8.8.8") == ip_origin.Origin("Google LLC", "US")
        assert ip_origin.look_up("::ffff:8.8.8.8").country == "US"
        assert ip_origin.look_up("2003::1").country == "DE"
        assert ip_origin.look_up("8.8.9.1") == ip_origin.look_up("nonsense") == ip_origin.Origin()
        assert ip_origin.look_up("192.168.1.4").private

    def test_a_broken_download_keeps_the_old_list(self, tmp_path):
        target = ip_origin._path()
        target.parent.mkdir()
        target.write_bytes(b"old")
        import os

        os.utime(target, (0, 0))
        self._list(tmp_path / "l.gz", [("8.8.8.0", "8.8.8.255", "1", "US", "G")])
        answer = MagicMock()
        answer.__enter__.return_value.iter_bytes.return_value = [(tmp_path / "l.gz").read_bytes()]
        with patch.object(ip_origin.httpx, "stream", return_value=answer):
            with pytest.raises(ValueError):
                ip_origin.refresh()
            assert target.read_bytes() == b"old"
            assert ip_origin.refresh(min_rows=1) is True
        assert ip_origin.refresh() is False


def test_old_entries_are_deleted(db_session):
    _login(db_session)
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=security_alerts.KEEP_DAYS + 1)
    assert security_alerts.clean_up(db_session, later) == 1
    assert db_session.query(LoginDevice).count() == 1


class TestOverHttp:
    """The cookie and the pages in the real application."""

    def test_sign_in_sets_the_cookie_once(self, client, db_session, monkeypatch):
        from app.auth import auth

        if not any(getattr(route, "path", "") == "/auth" for route in client.app.routes):
            client.app.add_api_route("/auth", auth, methods=["POST"])
        monkeypatch.setattr(settings, "admin_username", "admin")
        monkeypatch.setattr(settings, "admin_password", "right-password")
        form = {"username": "admin", "password": "right-password"}
        first = client.post("/auth", data=form, follow_redirects=False)
        cookie = first.headers.get("set-cookie", "")
        assert f"{DEVICE_COOKIE}=" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie
        second = client.post("/auth", data=form, follow_redirects=False)
        assert f"{DEVICE_COOKIE}=" not in second.headers.get("set-cookie", "")
        rows = db_session.query(SecurityEvent).filter_by(kind="login").order_by(SecurityEvent.id).all()
        assert [row.known_device for row in rows] == [False, True]

    @pytest.mark.parametrize("is_admin", [True, False])
    def test_page_shows_only_what_the_person_may_see(self, client, db_session, is_admin):
        for owner in ("anna@example.org", "ben"):
            row = SecurityEvent(kind="login", owner_id=owner, actor=f"name-{owner}", method="local")
            row.created_at = row.handled_at = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
            row.reasons = json.dumps(["new_device"])
            db_session.add(row)
        db_session.commit()
        user = ANNA | {"is_admin": is_admin}
        with patch("app.auth.get_current_user", return_value=user):
            page = client.get("/account/activity")
        assert page.status_code == 200
        assert "name-anna@example.org" in page.text
        assert ("name-ben" in page.text) is is_admin
