"""The picture of the own signature (#2061): cleaned, encrypted, private, and printed only when chosen."""

import datetime as dt
import importlib.util
import io
import math
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from PIL import Image, ImageDraw, ImageFilter

from app.config import settings
from app.models import LetterSignature
from app.services import letter_layout, reply_drafts, signature
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

pytestmark = pytest.mark.integration

URL = "/api/letters/signature"


def _photo(height: float = 130, ink: tuple[int, int, int] = (30, 45, 130)) -> bytes:
    """Draw a blue line on paper with a shadow, as a phone would see it."""
    shadow = Image.linear_gradient("L").resize((1800, 1000)).point(lambda value: 150 + value * 90 // 255)
    paper = Image.merge("RGB", (shadow, shadow, shadow.point(lambda value: max(0, value - 14))))
    line = [(400 + i * 2.2, 500 + height * math.sin(i / 22)) for i in range(420)]
    ImageDraw.Draw(paper).line(line, fill=ink, width=9, joint="curve")
    out = io.BytesIO()
    paper.filter(ImageFilter.GaussianBlur(1)).save(out, "JPEG", quality=85)
    return out.getvalue()


def _picture(kind: str = "PNG", size: tuple[int, int] = (400, 200), color: str = "white") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, kind)
    return out.getvalue()


@pytest.fixture(autouse=True)
def people(client, db_session, monkeypatch, tmp_path):
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "auth_enabled": True,
        "workdir": str(tmp_path),
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr("app.tasks.embed_metadata_into_pdf.embed_metadata_into_pdf.delay", lambda *_, **__: None)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="ben")


def _upload(client, data: bytes | None = None):
    return client.put(URL, files={"file": ("ich.jpg", data or _photo(), "image/jpeg")})


def test_the_paper_goes_and_the_ink_stays() -> None:
    png, width = signature.clean(_photo())
    picture = Image.open(io.BytesIO(png))
    assert picture.mode == "RGBA" and width == signature.WIDTH_MM
    clear = picture.getchannel("A").histogram()[0] / (picture.width * picture.height)
    assert clear > 0.8  # no grey veil of the shadow
    red, _green, blue, alpha = max(picture.getdata(), key=lambda pixel: pixel[3])
    assert alpha == 255 and blue > red + 50
    # Cut to the writing: 924 of 1800 points wide and 260 high in the photo.
    assert 3 < picture.width / picture.height < 4


def test_a_high_signature_gets_narrower() -> None:
    _png, width = signature.clean(_photo(height=420))
    assert 20 < width < 30


@pytest.mark.parametrize(
    ("data", "key"),
    [
        (_picture(), "empty"),
        (_picture(color="black"), "empty"),
        (b"<svg/>", "image"),
        (_picture("GIF"), "image"),
        (_picture(size=(9000, 6000)), "size"),
    ],
)
def test_what_is_no_signature(data: bytes, key: str) -> None:
    with pytest.raises(signature.SignatureError) as caught:
        signature.clean(data)
    assert caught.value.key == key


def test_it_is_encrypted_and_only_for_its_owner(client, db_session) -> None:
    with signed_in(client, "anna"):
        assert client.get(URL).json() == {"stored": False, "picture": None, "width_mm": None}
        assert client.patch(URL, json={"width_mm": 40}).status_code == 404
        stored = _upload(client)
        assert stored.status_code == 200 and stored.json()["picture"].startswith("data:image/png;base64,iVBOR")
        assert stored.headers["Cache-Control"] == "no-store"
        assert client.patch(URL, json={"width_mm": 40}).json()["width_mm"] == 40
        assert client.patch(URL, json={"width_mm": 200}).status_code == 422
        assert _upload(client, _picture()).status_code == 422 and client.get(URL).json()["width_mm"] == 40
    row = db_session.query(LetterSignature).one()
    assert row.picture_encrypted.startswith("enc:") and "iVBOR" not in row.picture_encrypted
    with signed_in(client, "ben"):  # the admin of the same Tribe
        assert client.get(URL).json()["stored"] is False
        client.delete(URL)
    with signed_in(client, "anna"):
        assert client.get(URL).json()["stored"] is True
        assert client.delete(URL).json()["stored"] is False


def test_without_encryption_nothing_is_stored(client, db_session, monkeypatch) -> None:
    monkeypatch.setattr(signature, "is_encryption_available", lambda: False)
    with signed_in(client, "anna"):
        assert _upload(client).status_code == 422
    assert db_session.query(LetterSignature).count() == 0


def _pictures(pdf: bytes) -> int:
    from pypdf import PdfReader

    return sum(len(page.images) for page in PdfReader(io.BytesIO(pdf)).pages)


def test_it_is_printed_only_when_chosen(client, db_session) -> None:
    with signed_in(client, "anna"):
        draft = client.post("/api/reply-drafts", json={"kind": "letter"}).json()["id"]
        path = f"/api/reply-drafts/{draft}"
        assert client.patch(path, json={"signature": "picture"}).status_code == 409  # there is none yet
        _upload(client)
        without = client.get(f"{path}/pdf").content
        assert _pictures(without) == 0
        assert client.patch(path, json={"signature": "picture"}).json()["signature"] == "picture"
        assert _pictures(client.get(f"{path}/pdf").content) == 1
        client.patch(path, json={"signature": "space"})
        assert client.get(f"{path}/pdf").content != without and _pictures(client.get(f"{path}/pdf").content) == 0
        # The next letter starts without it.
        changes = {
            "signature": "picture",
            "subject": "Hallo",
            "body": "Alles Gute.",
            "recipient": {"name": "Karla", "street": "Weg 2", "zip": "50667", "city": "Köln"},
            "sender": {"name": "Anna", "street": "Weg 1", "zip": "50667", "city": "Köln"},
        }
        client.patch(path, json=changes)
        filed = client.post(f"{path}/file").json()["file_id"]
        assert _pictures(client.get(f"/api/files/{filed}/download?version=original").content) == 1
        other = client.post("/api/reply-drafts", json={"kind": "letter"}).json()["id"]
        assert _pictures(client.get(f"/api/reply-drafts/{other}/pdf").content) == 0


def test_the_picture_stands_above_the_name() -> None:
    from app.services.letter_pdf import Address

    png, _width = signature.clean(_photo())
    letter = {
        "sender": Address("Anna Beispiel", "Weg 1", "50667", "Köln"),
        "recipient": Address("Karla", "Weg 2", "50667", "Köln"),
        "day": dt.date(2026, 12, 29),
        "subject": [("Hallo", False)],
        "blocks": [{"kind": "text", "lines": [[("Alles Gute.", False, "")]]}],
        "closing": "Mit freundlichen Grüßen",
        "facts": [],
    }
    for design in letter_layout.LOOKS["templates"]:
        pdf = letter_layout.typeset(**letter, look={"template": design}, signature=signature.Signature(png, 50))
        assert letter_layout.page_count(pdf) == 1 and _pictures(pdf) == 1


def test_a_cancellation_that_needs_ink_says_so(client, db_session, monkeypatch) -> None:
    monkeypatch.setattr(reply_drafts, "way_of", lambda *_: "signature")
    letter = make_letter(db_session, "anna", "Mietvertrag", "sonntag")
    with signed_in(client, "anna"):
        _upload(client)
        draft = client.post("/api/reply-drafts", json={"kind": "reply", "file_id": letter}).json()["id"]
        assert "A picture is probably not enough" not in client.get(f"/reply-drafts/{draft}").text
        client.patch(f"/api/reply-drafts/{draft}", json={"signature": "picture"})
        assert "A picture is probably not enough" in client.get(f"/reply-drafts/{draft}").text


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def test_upload_and_choose_in_the_browser(client, db_session, browser) -> None:
    letter = make_letter(db_session, "anna", "Rechnung", "sonntag")
    with signed_in(client, "anna"), live_app(client) as address:

        def quiet(page) -> None:
            """Leave the page once it asks for nothing more."""
            page.wait_for_timeout(300)
            page.goto("about:blank")

        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(f"{address}/account/letters")
        box = page.locator("#signature")
        box.locator('input[type="file"]').set_input_files(
            {"name": "leer.png", "mimeType": "image/png", "buffer": _picture()}
        )
        box.get_by_text("No signature was found").wait_for()
        box.locator('input[type="file"]').set_input_files(
            {"name": "ich.jpg", "mimeType": "image/jpeg", "buffer": _photo()}
        )
        box.locator("img").wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        quiet(page)
        # Through the same server as the page: it takes one request at a time. A direct call to the client can meet a
        # request of the page on the one database connection of the test, whose rollback then takes the draft away.
        api = f"{address}/api/reply-drafts"
        draft = page.request.post(api, data={"kind": "letter"}).json()["id"]
        page.goto(f"{address}/reply-drafts/{draft}")
        with page.expect_response(lambda one: one.request.method == "PATCH"):
            page.get_by_label("Signature").select_option("picture")
        quiet(page)
        reply = page.request.post(api, data={"kind": "reply", "file_id": letter}).json()["id"]
        page.goto(f"{address}/reply-drafts/{reply}")
        page.locator('[data-open="signature"]').click()
        page.get_by_role("button", name="Leave room to sign by hand").click()
        page.locator('[data-open="signature"]').get_by_text("Leave room").wait_for()
        quiet(page)
        assert page.request.get(f"{api}/{draft}").json()["signature"] == "picture"
        assert page.request.get(f"{api}/{reply}").json()["signature"] == "space" and problems == []


def test_migration_up_and_down() -> None:
    path = Path(__file__).parents[1] / "migrations" / "versions" / "186_letter_signatures.py"
    spec = importlib.util.spec_from_file_location("migration_186", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        module.upgrade()
        module.upgrade()
        columns = {column["name"] for column in sa.inspect(connection).get_columns("letter_signatures")}
        assert columns == {column.name for column in LetterSignature.__table__.columns}
        module.downgrade()
        module.downgrade()
        assert sa.inspect(connection).get_table_names() == []
    engine.dispose()
