"""One colour per person in a Tribe: assignment, changes, separator sheets and contrast."""

import importlib.util
import io
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pypdfium2
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from PIL import Image
from pypdf import PdfReader
from sqlalchemy.orm import Session

from app.api.separator_sheets import recipient_choices
from app.api.tribes import MemberColorUpdate, list_members, update_member_color
from app.models import Tenant, Tribe, TribeMembership
from app.utils.separator_codes import decode_separator_code, separator_sheets_pdf
from app.utils.tribe_colors import TRIBE_COLORS, pick_color

ROOT = Path(__file__).resolve().parents[1]


def _render(pdf: bytes, dpi: int) -> list[Image.Image]:
    """Render every page; pdfium comes with ocrmypdf, so CI needs no poppler."""
    document = pypdfium2.PdfDocument(pdf)
    try:
        return [page.render(scale=dpi / 72).to_pil().convert("RGB") for page in document]
    finally:
        document.close()


def _member(tribe: str, user: str, role: str = "member") -> TribeMembership:
    return TribeMembership(tenant_id="default", tribe_id=tribe, user_id=user, role=role)


@pytest.fixture
def tribe(db_session: Session) -> Session:
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add_all(
        [Tribe(id="t1", tenant_id="default", name="Eins"), Tribe(id="t2", tenant_id="default", name="Zwei")]
    )
    db_session.flush()
    db_session.add_all([_member("t1", "anna", "admin"), _member("t1", "ben"), _member("t2", "carl", "admin")])
    db_session.commit()
    return db_session


def _row(db: Session, user: str) -> TribeMembership:
    return db.query(TribeMembership).filter_by(user_id=user).one()


def _put(db: Session, actor: str, user: str, color: str, tribe_id: str = "t1") -> dict:
    with patch("app.api.tribes.get_current_owner_id", return_value=actor):
        return update_member_color(SimpleNamespace(), tribe_id, _row(db, user).id, MemberColorUpdate(color=color), db)


@pytest.mark.unit
class TestAssignment:
    def test_members_added_together_and_later_get_different_colours(self, tribe):
        assert _row(tribe, "anna").color != _row(tribe, "ben").color
        tribe.add(_member("t1", "dora"))
        tribe.commit()
        assert len({_row(tribe, name).color for name in ("anna", "ben", "dora")}) == 3

    def test_each_tribe_starts_from_the_first_colour(self, tribe):
        assert _row(tribe, "carl").color == "peach"

    def test_a_free_colour_is_reused_and_nobody_else_changes(self, tribe):
        ben = _row(tribe, "ben").color
        tribe.delete(_row(tribe, "anna"))
        tribe.commit()
        tribe.add(_member("t1", "dora"))
        tribe.commit()
        assert _row(tribe, "ben").color == ben
        assert _row(tribe, "dora").color == "peach"

    def test_colours_repeat_evenly_when_they_run_out(self):
        used: list[str] = []
        for _ in range(len(TRIBE_COLORS) + 2):
            used.append(pick_color(used))
        assert set(used[: len(TRIBE_COLORS)]) == set(TRIBE_COLORS)
        assert used[-2:] == list(TRIBE_COLORS)[:2]


@pytest.mark.unit
class TestChange:
    def test_member_list_names_the_colour(self, tribe):
        with patch("app.api.tribes.get_current_owner_id", return_value="ben"):
            assert [m["color"] for m in list_members(SimpleNamespace(), "t1", tribe)] == ["peach", "sky"]

    def test_admin_changes_others_and_members_themselves(self, tribe):
        assert _put(tribe, "anna", "ben", "mint")["color"] == "mint"
        assert _put(tribe, "ben", "ben", "rose")["color"] == "rose"

    @pytest.mark.parametrize(
        ("actor", "user", "color", "status"),
        [
            ("ben", "anna", "mint", 403),  # a member may not change somebody else
            ("carl", "ben", "mint", 404),  # another Tribe's admin does not see this Tribe
            ("anna", "carl", "mint", 404),  # nor can an admin reach into another Tribe
            ("anna", "ben", "peach", 409),  # taken
            ("anna", "ben", "red;}", 422),
        ],
    )
    def test_refusals(self, tribe, actor, user, color, status):
        before = _row(tribe, user).color
        with pytest.raises(HTTPException) as error:
            _put(tribe, actor, user, color)
        assert error.value.status_code == status
        assert _row(tribe, user).color == before


@pytest.mark.unit
class TestSheets:
    def test_choices_carry_the_colours(self, tribe):
        colors = {c["user_id"]: c["colors"] for c in recipient_choices(tribe, "anna")}
        assert colors == {"*": ["peach", "sky"], "anna": ["peach"], "ben": ["sky"]}

    def test_every_sheet_has_the_bands_and_a_readable_code(self):
        ids = ["abcdefghijkl", "mnopqrstuvwx"]
        pdf = separator_sheets_pdf(2, footer="x", sheet_ids=ids, colors=["sky", "mint"])
        assert len(PdfReader(io.BytesIO(pdf)).pages) == 2
        for page, sheet_id in zip(_render(pdf, 100), ids, strict=True):
            width, height = page.size
            for y in (0.055, 0.945):
                for x, name in ((0.25, "sky"), (0.75, "mint")):
                    wanted = tuple(int(TRIBE_COLORS[name][0][i : i + 2], 16) for i in (1, 3, 5))
                    got = page.getpixel((int(width * x), int(height * y)))
                    assert all(abs(a - b) <= 3 for a, b in zip(got, wanted, strict=True))
            assert decode_separator_code(page.convert("L")) == sheet_id
            assert decode_separator_code(page.convert("L").resize((413, 585))) == sheet_id

    def test_sheets_for_nobody_stay_plain(self):
        page = _render(separator_sheets_pdf(1, footer="x"), 50)[0]
        assert min(page.getpixel((page.width // 2, int(page.height * 0.055)))) >= 250


def _luminance(color: str) -> float:
    parts = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    red, green, blue = (p / 12.92 if p <= 0.03928 else ((p + 0.055) / 1.055) ** 2.4 for p in parts)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


@pytest.mark.unit
@pytest.mark.parametrize("name", TRIBE_COLORS)
def test_colour_is_readable_and_matches_the_stylesheet(name):
    paper, ink = TRIBE_COLORS[name]
    assert (_luminance(paper) + 0.05) / (_luminance(ink) + 0.05) >= 4.5
    css = (ROOT / "frontend/input.css").read_text(encoding="utf-8")
    assert re.search(rf'data-person-color="{name}"\] {{ --person-paper: {paper}; --person-ink: {ink}; }}', css)
    assert f'"tribe_colors.{name}"' in (ROOT / "frontend/translations/en.json").read_text(encoding="utf-8")


@pytest.mark.unit
def test_migration_hands_out_colours_in_joining_order():
    path = ROOT / "migrations/versions/137_tribe_member_color.py"
    spec = importlib.util.spec_from_file_location("migration_137", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            sa.text("CREATE TABLE tribe_memberships (id INTEGER PRIMARY KEY, tribe_id TEXT, created_at DATETIME)")
        )
        connection.execute(
            sa.text(
                "INSERT INTO tribe_memberships VALUES (1, 'a', '2026-01-02'), (2, 'a', '2026-01-01'), (3, 'b', '2026-01-03')"
            )
        )
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()  # a second run changes nothing
            rows = connection.execute(sa.text("SELECT id, color FROM tribe_memberships ORDER BY id")).all()
            assert [tuple(row) for row in rows] == [(1, "sky"), (2, "peach"), (3, "peach")]
            migration.downgrade()
        assert "color" not in {c["name"] for c in sa.inspect(connection).get_columns("tribe_memberships")}
