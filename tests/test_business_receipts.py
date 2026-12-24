"""Receipts of a self-employed person: the extra rule in the metadata prompt."""

import json

import pytest
from sqlalchemy.orm import Session

from app.models import FileRecord, UserProfile
from app.services.setup_interview import STATE_KEY
from app.utils import business_receipts as br
from app.utils.metadata_prompt import build_metadata_prompt, hyphenate_date, normalize_metadata


def _person(db: Session, self_employed: bool, name: str | None = "Tine Beispiel") -> int:
    answers = {"places": ["paper"], "intake": "scanner_folder", "self_employed": self_employed, "filing": "recommended"}
    db.add(UserProfile(user_id="tine", display_name=name, onboarding_journey_state=json.dumps({STATE_KEY: answers})))
    record = FileRecord(filehash="h", original_filename="a.pdf", local_filename="a", file_size=1, owner_id="tine")
    db.add(record)
    db.commit()
    return int(record.id)


@pytest.fixture(autouse=True)
def _same_db(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.database.SessionLocal", lambda: db_session)


@pytest.mark.unit
def test_only_self_employed_people_get_the_rule(db_session: Session) -> None:
    file_id = _person(db_session, self_employed=True)
    section = br.prompt_section_for_file_id(file_id)
    assert "Their name: Tine Beispiel." in section and "{" not in section
    assert section in build_metadata_prompt("Text", business_section=section)
    assert "self-employed" not in build_metadata_prompt("Text")


@pytest.mark.unit
def test_nothing_for_everybody_else(db_session: Session) -> None:
    assert br.prompt_section_for_file_id(_person(db_session, self_employed=False)) == ""
    assert br.prompt_section_for_file_id(None) == "" and br.prompt_section_for_file_id(999) == ""


@pytest.mark.unit
@pytest.mark.parametrize("name", [None, "tine@example.com"])
def test_no_name_and_no_mail_address(db_session: Session, name) -> None:
    section = br.prompt_section_for_file_id(_person(db_session, self_employed=True, name=name))
    assert section and "Their name" not in section and "@" not in section


@pytest.mark.unit
@pytest.mark.parametrize(
    "written,expected",
    [
        ("2026_10_20_Rechnung", "2026-10-20_Rechnung"),
        ("2026.10.20 Rechnung", "2026-10-20_Rechnung"),
        ("2026-10-20_Rechnung", "2026-10-20_Rechnung"),
        ("2026_13_20_Rechnung", "2026_13_20_Rechnung"),
        ("2026_10_Rechnung", "2026_10_Rechnung"),
    ],
)
def test_dates_get_hyphens(written: str, expected: str) -> None:
    assert hyphenate_date(written) == expected


@pytest.mark.unit
def test_normalize_keeps_a_date_with_underscores() -> None:
    metadata = {"filename": "2026_10_20_Rechnung"}
    normalize_metadata(metadata, "Rechnung vom 20.10.2026")
    assert metadata["filename"] == "2026-10-20_Rechnung"
