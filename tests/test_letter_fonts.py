"""Own fonts for letters (#2060): checked before use, private, embedded in the letter. The font here is a free one."""

import importlib.util
import io
import json
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fontTools.ttLib import TTFont
from pypdf import PdfReader

from app.config import settings
from app.models import LetterFont
from app.services import letter_fonts
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_tribe, signed_in

pytestmark = pytest.mark.integration

URL = "/api/letters/fonts"
_FOLDER = Path(__file__).parents[1] / "app" / "data" / "letter" / "fonts"


def _font(style: str = "Regular", family: str = "Musterschrift", rights: int = 0, drop: str = "") -> bytes:
    """Return a font under an invented name, so that it is no other one the server has."""
    font = TTFont(_FOLDER / f"Lora-{style}.ttf")
    for record in font["name"].names:
        if record.nameID in (1, 4, 16):
            record.string = family
        elif record.nameID == 6:
            record.string = f"{family}-{style}"
    font["OS/2"].fsType = rights
    for table in font["cmap"].tables:
        for letter in drop:
            table.cmap.pop(ord(letter), None)
    out = io.BytesIO()
    font.save(out)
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
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="ben")


def _upload(client, regular: bytes, bold: bytes | None = None, licensed: str = "true"):
    files = {"regular": ("a.ttf", regular)} | ({"bold": ("b.ttf", bold)} if bold else {})
    return client.post(URL, data={"name": "Meine Schrift", "licensed": licensed}, files=files)


def _letter(client, font: str) -> tuple[str, int]:
    path = f"/api/reply-drafts/{client.post('/api/reply-drafts', json={'kind': 'letter'}).json()['id']}"
    return path, client.patch(path, json={"look": {"font": font}, "subject": "Hallo Ω"}).status_code


def _embedded(pdf: bytes) -> set[str]:
    page = PdfReader(io.BytesIO(pdf)).pages[0]
    return {str(font.get_object()["/BaseFont"]) for font in page["/Resources"]["/Font"].values()}


def test_a_letter_is_set_in_the_own_font_and_nobody_else_can_use_it(client, db_session) -> None:
    with signed_in(client, "anna"):
        kept = _upload(client, _font(), _font("Semibold", "Musterschrift Fett"))
        assert kept.status_code == 201 and set(kept.json()[0]) == {"id", "name", "font"}
        font = kept.json()[0]["font"]
        path, status = _letter(client, font)
        names = _embedded(client.get(f"{path}/pdf").content)
        assert status == 200
        assert any(name.endswith("Musterschrift-Regular") for name in names)
        assert any(name.endswith("Musterschrift Fett-Semibold") for name in names)
        own = client.get(f"/api/letters/looks/picture?font={font}").content
        assert ">Meine Schrift</option>" in client.get(path.removeprefix("/api")).text
    with signed_in(client, "ben"):  # the admin of the same Tribe
        assert client.get(URL).json() == []
        assert _letter(client, font)[1] == 409
        assert client.get(f"/api/letters/looks/picture?font={font}").content != own
        assert client.delete(f"{URL}/{kept.json()[0]['id']}").status_code == 404
        assert client.get(f"{URL}/{kept.json()[0]['id']}").status_code == 405
    with signed_in(client, "anna"):
        assert client.delete(f"{URL}/{kept.json()[0]['id']}").json() == []
        # An open letter goes on with the font of its template.
        assert any("Source" in name for name in _embedded(client.get(f"{path}/pdf").content))
        assert client.get(path.removeprefix("/api")).status_code == 200
    assert db_session.query(LetterFont).count() == 0


def test_only_a_licensed_font_is_taken(client, db_session) -> None:
    with signed_in(client, "anna"):
        refused = _upload(client, _font(), licensed="false")
        assert refused.status_code == 422 and "licence" in refused.json()["detail"]
    assert db_session.query(LetterFont).count() == 0


@pytest.mark.parametrize(
    ("make", "key"),
    [
        (lambda: b"wOF2" + b"x" * 200, "kind"),
        (lambda: b"ttcf" + b"x" * 200, "kind"),
        (lambda: b"\x00\x01\x00\x00" + b"\xff" * 400, "broken"),
        (lambda: _font()[:20_000], "broken"),
        (lambda: b"\x00\x01\x00\x00" + b"x" * letter_fonts.MAX_BYTES, "size"),
        (lambda: _font(rights=0x0002), "rights"),
        (lambda: _font(rights=0x0200), "rights"),
        (lambda: _font(drop="b"), "letters"),
    ],
)
def test_a_font_that_cannot_be_used_never_reaches_the_layout_engine(client, db_session, monkeypatch, make, key) -> None:
    monkeypatch.setattr(letter_fonts, "_families", lambda *_: pytest.fail("reached"))
    data = make()
    with pytest.raises(letter_fonts.FontError) as caught:
        letter_fonts.store(db_session, "anna", "x", data, None)
    assert caught.value.key == key
    with signed_in(client, "anna"):
        assert _upload(client, _font(rights=0x0002)).status_code == 422
    assert db_session.query(LetterFont).count() == 0


def test_printing_and_editing_rights_are_enough() -> None:
    for rights in (0x0000, 0x0004, 0x0008, 0x0100):
        letter_fonts.check(_font(rights=rights))


def test_there_is_a_limit(client, monkeypatch) -> None:
    monkeypatch.setattr(letter_fonts, "MAX_OWN", 1)
    with signed_in(client, "anna"):
        assert _upload(client, _font()).status_code == 201
        assert _upload(client, _font()).status_code == 422


def test_upload_and_choose_in_the_browser(client, db_session) -> None:
    file = {"name": "a.ttf", "mimeType": "font/ttf", "buffer": _font()}
    with signed_in(client, "anna"), live_app(client) as address, launch_browser() as browser:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(f"{address}/account/letters")
        box = page.locator("#fonts")
        box.get_by_label("Name of the font").fill("Meine Schrift")
        picker = box.locator("[data-file-picker]").first
        picker.get_by_text("No file chosen yet").wait_for()
        with page.expect_file_chooser() as chooser:
            picker.get_by_text("Choose a file").click()
        chooser.value.set_files({**file, "buffer": b"nichts"})
        picker.get_by_text("a.ttf").wait_for()
        box.get_by_label("My licence").check()
        box.get_by_role("button", name="Upload an own font").click()
        box.get_by_text("Only TTF and OTF").wait_for()
        box.locator('[name="regular"]').set_input_files(file)
        box.get_by_role("button", name="Upload an own font").click()
        box.locator("li").get_by_text("Meine Schrift").wait_for()
        picker.get_by_text("No file chosen yet").wait_for()  # the form is empty again
        picker.evaluate(
            """(picker) => {
              const data = new DataTransfer();
              data.items.add(new File(['x'], 'dropped.otf'));
              picker.dispatchEvent(new DragEvent('drop', { dataTransfer: data, bubbles: true, cancelable: true }));
            }"""
        )
        picker.get_by_text("dropped.otf").wait_for()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.wait_for_load_state("networkidle")  # page and test share one database connection
        draft = client.post("/api/reply-drafts", json={"kind": "letter"}).json()["id"]
        page.goto(f"{address}/reply-drafts/{draft}")
        page.locator('[data-open="look"]').click()
        page.locator('#look [name="font"]').select_option(label="Meine Schrift")
        page.wait_for_function("document.getElementById('look-preview').src.includes('own%3A')")
        page.get_by_role("button", name="Use this look").click()
        page.locator('[data-open="look"]').get_by_text("Modern, adjusted").wait_for()
        page.wait_for_load_state("networkidle")  # page and test share one database connection
        look = json.dumps(client.get(f"/api/reply-drafts/{draft}").json()["look"])
        assert '"own:' in look and problems == []


def test_migration_up_and_down() -> None:
    path = Path(__file__).parents[1] / "migrations" / "versions" / "188_letter_fonts.py"
    spec = importlib.util.spec_from_file_location("migration_188", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        module.upgrade()
        module.upgrade()
        columns = {column["name"] for column in sa.inspect(connection).get_columns("letter_fonts")}
        assert columns == {column.name for column in LetterFont.__table__.columns}
        module.downgrade()
        module.downgrade()
        assert "letter_fonts" not in sa.inspect(connection).get_table_names()
    engine.dispose()
