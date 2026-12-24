"""Tests for the own look of the instance and of each Tribe (#1442)."""

from __future__ import annotations

import base64
import io
import json
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from itsdangerous import TimestampSigner
from PIL import Image

from app.api.api_tokens import hash_token
from app.config import settings
from app.models import (
    ApiToken,
    Branding,
    BrandingFile,
    MobileDevice,
    Tenant,
    Tribe,
    TribeInvitation,
    TribeMembership,
    UserProfile,
)
from app.utils import branding, push_notification
from app.utils.brand_colors import color_variables, contrast, is_readable, readable
from app.utils.branding import Look, load_brand, make_brand
from app.utils.product_name import current_name, rename, rename_title
from app.utils.tribe_scope import personal_tribe_id

_SESSION_SECRET = "test_secret_key_for_testing_must_be_at_least_32_characters_long"

ACME = {"product_name": "Acme Archive", "accent": "#7c2d12"}


def _cookie(**session) -> str:
    data = base64.b64encode(json.dumps(session).encode()).decode("utf-8")
    return TimestampSigner(_SESSION_SECRET).sign(data).decode("utf-8")


def _sign_in(client, name: str, *, admin: bool = False, **session) -> None:
    from app import database
    from app.utils.session_manager import create_session

    client.cookies.clear()
    with database.SessionLocal() as db:
        token = create_session(db, name).session_token
    user = {"id": name, "sub": name, "email": f"{name}@example.com", "is_admin": admin}
    client.cookies.set("session", _cookie(user=user, _session_token=token, **session))


def _png(size=(400, 100), color=(200, 30, 30, 255), fmt="PNG") -> bytes:
    out = io.BytesIO()
    image = Image.new("RGBA", size, color)
    (image if fmt != "JPEG" else image.convert("RGB")).save(out, fmt)
    return out.getvalue()


def _woff2() -> bytes:
    body = b"wOF2" + b"\x00\x01\x00\x00" + (64).to_bytes(4, "big")
    return body + b"\x00" * (64 - len(body))


@pytest.fixture(autouse=True)
def _fresh_look(monkeypatch):
    """Forget the look that an error page of an earlier test would use."""
    monkeypatch.setattr(branding, "_last_instance", branding.BUILT_IN)
    token = current_name.set(None)
    yield
    current_name.reset(token)


@pytest.fixture
def tribes(db_session):
    """Two customers: anna runs Acme with bert as a member, carla runs Bolt; dora is in both."""
    db_session.add(Tenant(id="default", name="Default"))
    own = personal_tribe_id("anna", "default")
    names = {"acme": "Acme", "bolt": "Bolt", own: "Personal"}
    db_session.add_all([Tribe(id=key, tenant_id="default", name=name) for key, name in names.items()])
    members = [
        ("acme", "anna", "admin"),
        (own, "anna", "admin"),
        ("acme", "bert", "member"),
        ("bolt", "carla", "admin"),
        ("acme", "dora", "member"),
        ("bolt", "dora", "member"),
    ]
    db_session.add_all(
        [TribeMembership(tenant_id="default", tribe_id=t, user_id=u, role=role) for t, u, role in members]
    )
    db_session.commit()
    return own


def _store(db, scope="instance", **values) -> Branding:
    row = Branding(scope=scope, tribe_id=None if scope == "instance" else scope, **values)
    db.add(row)
    db.commit()
    return row


@pytest.mark.unit
class TestColors:
    @pytest.mark.parametrize("accent", ["#1e40af", "#7c2d12", "#000000", "#9f1239", "#166534", "#6d28d9"])
    def test_every_text_stays_readable(self, accent):
        light, dark = color_variables(accent, None)
        assert contrast("#ffffff", light["--color-blue-600"]) >= 4.5
        assert contrast(light["--color-blue-700"], light["--color-blue-50"]) >= 4.5
        assert contrast(light["--color-gray-500"], light["--color-gray-50"]) >= 4.5
        assert contrast("#ffffff", dark.get("--color-blue-600", light["--color-blue-600"])) >= 4.5

    def test_too_light_colour_gets_a_readable_suggestion(self):
        assert not is_readable("#ffcc00", None)
        suggestion = readable("#ffcc00", None)
        assert is_readable(suggestion, None)
        assert contrast("#ffffff", suggestion) >= 4.5

    def test_status_colours_are_not_touched(self):
        light, dark = color_variables("#7c2d12", None)
        assert not [name for name in light | dark if re.search(r"red|green|yellow|amber", name)]


@pytest.mark.unit
class TestInheritance:
    base = Look(
        product_name="Vault",
        accent="#166534",
        neutral="#445566",
        font="inter",
        footer_text="Vault Ltd",
        logo_id="a" * 32,
    )

    def test_empty_look_takes_everything_over(self):
        assert Look().over(self.base) == self.base

    def test_own_fields_win_one_by_one(self):
        look = Look(accent="#7c2d12").over(self.base)
        assert (look.accent, look.font, look.product_name) == ("#7c2d12", "inter", "Vault")
        assert look.neutral is None, "the tint of the instance belongs to the colour of the instance"

    def test_own_name_drops_the_logo_of_the_instance(self):
        assert Look(product_name="Acme").over(self.base).logo_id is None

    def test_nothing_set_is_the_built_in_look(self):
        brand = make_brand(Look())
        assert brand is branding.BUILT_IN
        assert (brand.name, brand.css, brand.attribute) == ("DocuElevate", "", "")


@pytest.mark.unit
class TestWhoSeesWhat:
    def test_members_see_their_tribe_and_others_do_not_notice(self, db_session, tribes):
        _store(db_session, product_name="Vault")
        _store(db_session, "acme", **ACME)
        assert load_brand(db_session, owner_id="anna").name == "Acme Archive"
        assert load_brand(db_session, owner_id="bert").accent == "#7c2d12"
        assert load_brand(db_session, owner_id="carla").name == "Vault"
        assert load_brand(db_session).name == "Vault"

    def test_member_of_two_tribes_sees_the_chosen_one(self, db_session, tribes):
        _store(db_session, "acme", **ACME)
        assert load_brand(db_session, owner_id="dora").name == "DocuElevate"
        with patch("app.utils.active_tribe.chosen_tribe_id", return_value="acme"):
            assert load_brand(db_session, owner_id="dora").name == "Acme Archive"
        with patch("app.utils.active_tribe.chosen_tribe_id", return_value="bolt"):
            assert load_brand(db_session, owner_id="dora").name == "DocuElevate"

    def test_operator_can_switch_tribe_looks_off(self, db_session, tribes):
        _store(db_session, tribes_allowed=False)
        _store(db_session, "acme", **ACME)
        assert load_brand(db_session, owner_id="anna").name == "DocuElevate"

    @pytest.mark.parametrize("public", [False, True])
    def test_outsiders_only_with_permission(self, db_session, tribes, public):
        _store(db_session, tribes_public=public)
        _store(db_session, "acme", login_slug="acme", **ACME)
        expected = "Acme Archive" if public else "DocuElevate"
        assert load_brand(db_session, address="acme").name == expected
        assert load_brand(db_session, owner_id="anna", outsider=True).name == expected


@pytest.mark.unit
class TestName:
    def test_only_the_name_in_texts_changes(self):
        text = "DocuElevate saves to /DocuElevate and sends X-DocuElevate-Secret. Open DocuElevate."
        assert rename(text, "Acme") == "Acme saves to /DocuElevate and sends X-DocuElevate-Secret. Open Acme."

    def test_title_keeps_the_name_of_a_document(self):
        current_name.set("Acme")
        assert rename_title("Invoice DocuElevate GmbH - DocuElevate") == "Invoice DocuElevate GmbH - Acme"


@pytest.mark.integration
class TestInstanceApi:
    def test_only_the_operator(self, client, tribes):
        with patch.object(settings, "auth_enabled", True):
            _sign_in(client, "anna")
            assert client.get("/api/admin/branding").status_code == 403
            assert client.put("/api/admin/branding", json=ACME).status_code == 403
            assert client.post("/api/admin/branding/files/logo", files={"file": _png()}).status_code == 403
            client.cookies.clear()
            assert client.get("/api/admin/branding").status_code in (401, 403)

    def test_save_shows_on_every_page_without_a_code_change(self, client, db_session):
        saved = client.put(
            "/api/admin/branding",
            json=ACME
            | {"font": "inter", "corners": "round", "footer_text": "Acme Ltd", "support_url": "help@acme.test"},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["own"]["support_url"] == "mailto:help@acme.test"
        page = client.get("/upload").text
        assert "data-brand" in page and "Acme Archive" in page and "Acme Ltd" in page
        assert "mailto:help@acme.test" in page
        assert re.search(r"<title>[^<]*Acme Archive", client.get("/projects").text)

    def test_empty_values_bring_the_built_in_look_back(self, client):
        client.put("/api/admin/branding", json=ACME)
        client.put("/api/admin/branding", json={})
        page = client.get("/upload").text
        assert "Acme Archive" not in page and "<style data-brand" not in page

    def test_light_colour_is_refused_with_a_suggestion(self, client, db_session):
        response = client.put("/api/admin/branding", json={"accent": "#ffcc00"})
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert detail["field"] == "accent"
        assert is_readable(detail["suggestion"], None)
        assert db_session.query(Branding).filter(Branding.accent.isnot(None)).count() == 0

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("product_name", "</title><script>"),
            ("product_name", "x" * 41),
            ("product_name", 'A" onload="x'),
            ("accent", "red;}*{x:y"),
            ("neutral", "url(//evil.test)"),
            ("font", "Comic Sans"),
            ("font", "own"),
            ("corners", "9rem"),
            ("support_url", "javascript:alert(1)"),
            ("support_url", "help@"),
            ("support_url", "@acme.test"),
            ("support_url", "a@b@acme.test"),
            ("support_url", 'https://a.test/"><script>'),
        ],
    )
    def test_nothing_but_checked_values(self, client, field, value):
        response = client.put("/api/admin/branding", json={field: value})
        assert response.status_code == 422
        assert response.json()["detail"]["field"] == field

    def test_preview_saves_nothing(self, client, db_session):
        response = client.post("/api/admin/branding/preview", json=ACME)
        assert response.status_code == 200
        assert response.json()["light"]["--color-blue-600"]
        assert db_session.query(Branding).count() == 0


@pytest.mark.integration
class TestUploads:
    @pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
    def test_picture_is_drawn_anew_and_served(self, client, db_session, fmt):
        response = client.post("/api/admin/branding/files/logo", files={"file": ("x.bin", _png((2000, 500), fmt=fmt))})
        assert response.status_code == 200, response.text
        served = client.get(response.json()["own"]["files"]["logo"])
        assert served.headers["content-type"] == "image/png"
        assert served.headers["x-content-type-options"] == "nosniff"
        assert "immutable" in served.headers["cache-control"]
        assert Image.open(io.BytesIO(served.content)).size == (640, 160)

    def test_icon_becomes_square(self, client):
        response = client.post("/api/admin/branding/files/icon", files={"file": ("i.png", _png((300, 100)))})
        icon = Image.open(io.BytesIO(client.get(response.json()["own"]["files"]["icon"]).content))
        assert icon.width == icon.height

    @pytest.mark.parametrize(
        ("kind", "data"),
        [
            ("logo", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'),
            ("logo", b"GIF89a" + b"\x00" * 40),
            ("logo", _png()[:60]),
            ("logo", b"\x00" * (2 * 1024 * 1024 + 1)),
            ("font", _png()),
            ("font", _woff2() + b"more"),
            ("font", b"wOF2" + b"\x00" * (1024 * 1024)),
        ],
        ids=["svg", "gif", "cut-off", "large", "not-a-font", "wrong-length", "large-font"],
    )
    def test_everything_else_is_refused(self, client, db_session, kind, data):
        response = client.post(f"/api/admin/branding/files/{kind}", files={"file": ("a", data)})
        assert response.status_code == 422
        assert response.json()["detail"]["field"] == kind
        assert db_session.query(BrandingFile).count() == 0

    def test_too_many_pixels(self, client):
        with patch("app.api.branding.MAX_PIXELS", 100):
            assert client.post("/api/admin/branding/files/logo", files={"file": ("a", _png())}).status_code == 422

    def test_unknown_kind(self, client):
        assert client.post("/api/admin/branding/files/css", files={"file": ("a", b"x")}).status_code == 422

    def test_font_is_used_and_leaves_with_its_file(self, client, db_session):
        response = client.post("/api/admin/branding/files/font", files={"file": ("a.woff2", _woff2())})
        assert response.json()["own"]["font"] == "own"
        address = response.json()["own"]["files"]["font"]
        assert address in client.get("/upload").text
        assert client.get(address).headers["content-type"] == "font/woff2"
        assert client.delete("/api/admin/branding/files/font").json()["own"]["font"] is None
        assert client.get(address).status_code == 404

    def test_new_logo_replaces_the_old_file(self, client, db_session):
        for _ in range(2):
            client.post("/api/admin/branding/files/logo", files={"file": ("a", _png())})
        assert db_session.query(BrandingFile).count() == 1


@pytest.mark.integration
class TestTribeApi:
    @pytest.fixture(autouse=True)
    def _with_sign_in(self, client, tribes):
        """Switch sign-in on; its page has no route while the tests start without sign-in."""
        from app.auth import login

        routes = list(client.app.router.routes)
        client.app.add_api_route("/login", login, methods=["GET"])
        with patch.object(settings, "auth_enabled", True), patch.object(settings, "multi_user_enabled", True):
            yield
        client.app.router.routes[:] = routes

    def test_admin_brands_the_own_tribe_and_nobody_else_notices(self, client):
        _sign_in(client, "anna")
        assert client.put("/api/tribes/acme/branding", json=ACME).status_code == 200
        assert "Acme Archive" in client.get("/upload").text
        _sign_in(client, "bert")
        assert "Acme Archive" in client.get("/upload").text
        _sign_in(client, "carla")
        page = client.get("/upload").text
        assert "Acme Archive" not in page and "DocuElevate" in page
        client.cookies.clear()
        page = client.get("/login")
        assert page.status_code == 200 and "Acme Archive" not in page.text and "DocuElevate" in page.text

    @pytest.mark.parametrize(("name", "status"), [("bert", 403), ("carla", 404)])
    def test_members_and_other_tribes_may_not(self, client, db_session, name, status):
        _sign_in(client, name)
        assert client.get("/api/tribes/acme/branding").status_code == status
        assert client.put("/api/tribes/acme/branding", json=ACME).status_code == status
        assert client.post("/api/tribes/acme/branding/preview", json=ACME).status_code == status
        assert client.post("/api/tribes/acme/branding/files/logo", files={"file": _png()}).status_code == status
        assert client.delete("/api/tribes/acme/branding/files/logo").status_code == status
        assert db_session.query(Branding).count() == 0

    def test_without_sign_in(self, client):
        assert client.get("/api/tribes/acme/branding").status_code == 401

    def test_personal_space_has_no_look(self, client, tribes):
        _sign_in(client, "anna")
        assert client.get(f"/api/tribes/{tribes}/branding").status_code == 404

    def test_operator_may_help_out(self, client):
        _sign_in(client, "root", admin=True)
        assert client.put("/api/tribes/acme/branding", json=ACME).status_code == 200

    def test_switched_off_by_the_operator(self, client, db_session):
        _store(db_session, tribes_allowed=False)
        _sign_in(client, "anna")
        assert client.get("/api/tribes/acme/branding").json()["allowed"] is False
        assert client.put("/api/tribes/acme/branding", json=ACME).status_code == 403

    def test_tribe_cannot_change_the_switches(self, client, db_session):
        _sign_in(client, "anna")
        client.put("/api/tribes/acme/branding", json=ACME | {"tribes_public": True})
        assert db_session.query(Branding).filter(Branding.tribes_public.is_(True)).count() == 0

    def test_sign_in_address(self, client, db_session):
        _sign_in(client, "anna")
        assert client.put("/api/tribes/acme/branding", json=ACME | {"login_slug": "a b"}).status_code == 422
        assert client.put("/api/tribes/acme/branding", json=ACME | {"login_slug": "Acme"}).status_code == 200
        _sign_in(client, "carla")
        taken = client.put("/api/tribes/bolt/branding", json={"login_slug": "acme"})
        assert taken.status_code == 422 and taken.json()["detail"]["field"] == "login_slug"

        client.cookies.clear()
        assert client.get("/t/acme", follow_redirects=False).headers["location"] == "/login"
        assert "Acme Archive" not in client.get("/login").text
        _store(db_session, tribes_public=True)
        client.get("/t/acme")
        assert "Acme Archive" in client.get("/login").text
        client.get("/t/unknown")
        assert "Acme Archive" not in client.get("/login").text

    def test_pages(self, client):
        _sign_in(client, "anna")
        page = client.get("/tribe/acme/branding")
        assert page.status_code == 200 and "/api/tribes/acme/branding" in page.text.replace("\\/", "/")
        assert client.get("/tribe/bolt/branding", follow_redirects=False).status_code == 302
        assert client.get("/admin/branding", follow_redirects=False).status_code == 302
        assert client.get("/admin/tribes/bolt/branding", follow_redirects=False).status_code == 302
        _sign_in(client, "root", admin=True)
        assert client.get("/admin/branding").status_code == 200
        assert "Bolt" in client.get("/admin/tribes/bolt/branding").text


@pytest.mark.integration
class TestBothInterfaces:
    @pytest.mark.parametrize("interface", ["classic", "next"])
    def test_start_page(self, client, db_session, tribes, interface):
        _store(db_session, "acme", **ACME)
        db_session.add(UserProfile(user_id="anna", preferred_interface=interface, onboarding_completed=True))
        db_session.commit()
        with (
            patch.object(settings, "auth_enabled", True),
            patch.object(settings, "multi_user_enabled", True),
            patch.object(settings, "ui_interface_mode", "optional"),
        ):
            _sign_in(client, "anna", ui_interface=interface)
            page = client.get("/").text
        assert ("/static/next/" in page) is (interface == "next")
        assert "data-brand" in page and "Acme Archive" in page
        assert "--color-blue-600" in page

    def test_database_trouble_does_not_break_a_page(self, client):
        with patch("app.utils.branding.load_brand", side_effect=RuntimeError("gone")):
            assert client.get("/upload").status_code == 200


@pytest.mark.unit
class TestMails:
    def _send(self, address="anna@example.com", art="arrive"):
        from app.utils.local_auth import _mail_button, _mail_html, _smtp_send

        body = _mail_html(heading="Welcome to DocuElevate", content=_mail_button("https://x.test", "Go"), art=art)
        with (
            patch("app.utils.local_auth.smtplib.SMTP") as smtp,
            patch("app.utils.local_auth.socket.gethostbyname"),
            patch.object(settings, "email_host", "mail.test"),
        ):
            server = MagicMock()
            smtp.return_value.__enter__.return_value = server
            _smtp_send("Your DocuElevate account", body, "Hello from DocuElevate", address, art=art)
        message = server.send_message.call_args.args[0]
        parts = {part.get("Content-ID") or part.get_content_type(): part for part in message.walk()}
        return message, parts, parts["text/html"].get_payload(decode=True).decode()

    @pytest.fixture
    def acme(self, client, db_session, tribes):
        logo = "b" * 32
        db_session.add(BrandingFile(id=logo, scope="acme", kind="logo", content_type="image/png", data=_png()))
        db_session.add(UserProfile(user_id="anna", contact_email="anna@example.com"))
        _store(db_session, "acme", logo_id=logo, **ACME)

    def test_built_in_look(self, client):
        message, parts, body = self._send()
        assert message["Subject"] == "Your DocuElevate account"
        assert "<art>" in parts and "<brand>" not in parts
        assert "#1e40af" in body

    def test_member_gets_name_logo_and_colour(self, acme):
        message, parts, body = self._send()
        assert message["Subject"] == "Your Acme Archive account"
        assert "Hello from Acme Archive" in parts["text/plain"].get_payload(decode=True).decode()
        assert "<brand>" in parts and "<art>" not in parts
        assert "cid:brand" in body and "cid:art" not in body
        assert "#7c2d12" in body and "#1e40af" not in body and "DocuElevate" not in body

    def test_stranger_gets_the_look_of_the_instance(self, acme):
        assert self._send("stranger@example.com")[0]["Subject"] == "Your DocuElevate account"

    @pytest.mark.parametrize("public", [False, True])
    def test_invited_person_only_with_permission(self, acme, db_session, public):
        _store(db_session, tribes_public=public)
        db_session.add(
            TribeInvitation(
                tenant_id="default",
                tribe_id="acme",
                invited_by="anna",
                invitee_id="new@example.com",
                role="member",
                token_hash="c" * 64,
                expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            )
        )
        db_session.commit()
        name = "Acme Archive" if public else "DocuElevate"
        assert self._send("New@example.com")[0]["Subject"] == f"Your {name} account"


@pytest.mark.integration
class TestApp:
    """The look in the iPhone app and in its notifications (#1928)."""

    NOTHING = {"name": None, "logo_url": None, "colors": None}

    @pytest.fixture(autouse=True)
    def _own_look(self, client, db_session, tribes, monkeypatch):
        monkeypatch.setattr(settings, "multi_user_enabled", True)
        _store(db_session, "acme", **ACME, logo_id="a" * 32)
        client.cookies.clear()
        self.client, self.db = client, db_session

    def _look(self, name: str, tribe: str | None = None, scopes: str = '["*"]') -> dict:
        plain = f"de_{name}-{tribe}-{scopes}"
        self.db.add(
            ApiToken(owner_id=name, name="app", token_hash=hash_token(plain), token_prefix=plain[:12], scopes=scopes)
        )
        self.db.commit()
        headers = {"Authorization": f"Bearer {plain}"} | ({"X-DocuElevate-Tribe": tribe} if tribe else {})
        answer = self.client.get("/api/branding", headers=headers)
        assert answer.status_code == 200, answer.text
        return answer.json()

    def test_only_members_of_the_tribe_get_its_look(self):
        look = self._look("bert")
        assert look["name"] == "Acme Archive"
        assert look["logo_url"] == "/branding/" + "a" * 32
        assert look["colors"]["accent"] == "#7c2d12"
        assert all(re.fullmatch("#[0-9a-f]{6}", color) for color in look["colors"].values())
        assert self._look("carla") == self.NOTHING
        assert self._look("carla", "acme") == self.NOTHING  # naming a Tribe of others does not open it

    def test_follows_the_tribe_on_the_screens(self):
        assert self._look("dora") == self.NOTHING
        assert self._look("dora", "acme")["name"] == "Acme Archive"
        assert self._look("dora", "bolt") == self.NOTHING

    def test_the_screens_count_and_not_the_choice_on_the_web(self):
        self.db.add(UserProfile(user_id="dora", active_tribe_id="acme"))
        self.db.commit()
        assert self._look("dora", "bolt") == self.NOTHING

    def test_app_of_a_member_without_a_login(self):
        assert self._look("bert", scopes='["app"]')["name"] == "Acme Archive"

    def test_font_alone_leaves_the_colours_of_the_app(self):
        _store(self.db, "bolt", font="inter")
        assert self._look("carla") == self.NOTHING

    def test_without_sign_in(self):
        assert self.client.get("/api/branding").status_code == 401

    def _push(self, owner: str, title: str = "Documents need you") -> str:
        self.db.add(MobileDevice(owner_id=owner, platform="ios", push_token="ExponentPushToken[x]", is_active=True))
        self.db.commit()
        session = MagicMock(wraps=self.db, close=MagicMock())
        with (
            patch.object(push_notification, "SessionLocal", return_value=session),
            patch.object(push_notification, "send_expo_push_notification") as send,
        ):
            push_notification.send_push_to_owner(owner, title, "text")
        return send.call_args.kwargs["title"]

    def test_notification_carries_the_name_of_the_receiver(self):
        assert self._push("bert") == "Acme Archive: Documents need you"
        assert self._push("carla") == "Documents need you"

    def test_notification_goes_out_without_a_look(self):
        with patch.object(branding, "load_brand", side_effect=RuntimeError):
            assert self._push("bert") == "Documents need you"
