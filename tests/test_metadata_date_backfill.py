"""Tests for removing invented dates from stored AI metadata."""

import json

import pytest

from app.models import FileRecord
from app.utils.metadata_date_backfill import BACKUP_KEY, corrected_filename, main, run

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("filename", "text", "expected"),
    [
        ("0000-00-00_Notiz", None, ("Notiz", "placeholder")),
        ("2023-10-01_AGB", "Allgemeine Geschäftsbedingungen", ("AGB", "not_in_text")),
        ("2023-10-01_AGB", None, ("AGB", "default_date")),
        ("2023-10-01_AGB", "Copyright 2023", ("AGB", "default_date")),
        ("2023-10-01_AGB", "Stand: 1. Oktober 2023", None),
        ("2023-10-01_AGB", "October 1, 2023", None),
        ("2023-10-01_AGB", "11.10.2023", ("AGB", "default_date")),
        ("2023-10-02_AGB", None, None),
        ("2688-11-14_Lieferschein", "Datum 14.11.2688", ("Lieferschein", "future")),
        ("2023-10-01_AGB", "Stand: 01.10.2023", None),
        ("AGB", "Allgemeine Geschäftsbedingungen", None),
    ],
)
def test_corrected_filename(filename, text, expected):
    assert corrected_filename(filename, text) == expected


def test_the_uploaded_name_can_confirm_the_default_date():
    assert corrected_filename("2023-10-01_Foto", None, "IMG_20231001_101500.jpg") is None
    assert corrected_filename("2023-10-01_Foto", None, "IMG_0042.jpg") == ("Foto", "default_date")


@pytest.mark.parametrize(
    ("filename", "arrived_as"),
    [
        ("2004-05-27_Rheumakuren", "FAX from +49 30 1234 at 2004:05:27 10:59:53.pdf"),
        ("2024-11-10_Foto", "2024-11-10 14.41.58.jpg"),
        ("2017-09-20_Angebot", "Angebot_20.09.2017.pdf"),
        ("2015-02-23_Bordkarte", "SN_2624_20150223.pdf"),
    ],
)
def test_the_uploaded_name_can_confirm_a_date_the_text_lacks(filename, arrived_as):
    assert corrected_filename(filename, "Text ohne Datum", arrived_as) is None
    assert corrected_filename(filename, "Text ohne Datum", "scan.pdf") == (filename[11:], "not_in_text")


def _add(db, idx, metadata, text):
    record = FileRecord(
        filehash=f"h{idx}",
        local_filename=f"/tmp/f{idx}.pdf",
        file_size=1,
        ai_metadata=metadata if isinstance(metadata, str) or metadata is None else json.dumps(metadata),
        ocr_text=text,
    )
    db.add(record)
    db.commit()
    return record.id


def test_dry_run_apply_and_revert(db_session):
    invented = _add(db_session, 1, {"filename": "2023-10-01_AGB", "title": "AGB"}, "AGB ohne Datum")
    real = _add(db_session, 2, {"filename": "2026-11-03_Rechnung"}, "Rechnungsdatum 03.11.2026")
    placeholder = _add(db_session, 3, {"filename": "0000-00-00_Notiz"}, None)
    _add(db_session, 4, "not json", "x")
    _add(db_session, 5, None, "x")

    dry = run(db_session, batch_size=2)
    assert dry["mode"] == "dry-run"
    assert dry["counts"] == {"scanned": 3, "not_in_text": 1, "placeholder": 1}
    assert dry["examples"] == {"not_in_text": [invented], "placeholder": [placeholder]}
    assert json.loads(db_session.get(FileRecord, invented).ai_metadata)["filename"] == "2023-10-01_AGB"

    applied = run(db_session, apply=True, batch_size=2)
    assert applied["counts"]["not_in_text"] == 1
    fixed = json.loads(db_session.get(FileRecord, invented).ai_metadata)
    assert fixed == {"filename": "AGB", "title": "AGB", BACKUP_KEY: "2023-10-01_AGB"}
    assert json.loads(db_session.get(FileRecord, placeholder).ai_metadata)["filename"] == "Notiz"
    assert json.loads(db_session.get(FileRecord, real).ai_metadata)["filename"] == "2026-11-03_Rechnung"

    # A second apply finds nothing new: corrected records carry the backup key.
    assert "not_in_text" not in run(db_session, apply=True)["counts"]

    reverted = run(db_session, revert=True)
    assert reverted["counts"]["reverted"] == 2
    assert json.loads(db_session.get(FileRecord, invented).ai_metadata) == {
        "filename": "2023-10-01_AGB",
        "title": "AGB",
    }


def test_main_prints_report(db_session, monkeypatch, capsys):
    _add(db_session, 6, {"filename": "2023-10-01_AGB"}, "AGB")

    class _Ctx:
        def __enter__(self):
            return db_session

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr("app.database.SessionLocal", _Ctx)
    assert main([]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["not_in_text"] == 1
