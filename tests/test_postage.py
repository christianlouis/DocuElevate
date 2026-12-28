"""Date, price and sender of a postage label come from its stamp. All names and numbers are invented."""

import json
from datetime import date

import pytest

from app.models import FileRecord
from app.utils.metadata_prompt import date_supported_by_text, normalize_metadata
from app.utils.postage import find_postage, is_postage_label, return_address_name
from app.utils.postage_backfill import BACKUP_KEY, run

pytestmark = pytest.mark.unit

LABEL = (
    "A0 0128 0000 00 0000 1234\nIM 15.11.25 3,45\nGOGREEN PLUS\nR\nEINSCHREIBEN  EINWURF \n"
    "Erika Muster, Lindenweg 3, 12345 Musterstadt\n \nStadt Beispielhausen\nPostfach 1000\n54321 Beispielhausen"
)


def _metadata(**changes):
    return {
        "filename": "Einschreiben_Postlabel",
        "absender": "Erika Muster",
        "correspondent": "Deutsche Post",
        "monetary_amounts": [],
        **changes,
    }


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (LABEL, (date(2025, 11, 15), 345)),
        ("Deutsche Post IM 02.01.2026 0,95 EUR", (date(2026, 1, 2), 95)),
        ("FRANKIT 0,95 EUR 15.12.25 3D0A000000", (date(2025, 12, 15), 95)),
        ("FRANKIT 15.12.2025 1,45", (date(2025, 12, 15), 145)),
        ("LEISTUNG IM 15.12.25 3,45", None),  # nothing else of a stamp
        ("Deutsche Post IM 45.12.25 3,45", None),
        ("Deutsche Post IM 15.12.25 3,45\nIM 16.12.25 3,45", None),  # two stamps
        ("Deutsche Post, Rechnung vom 15.12.25", None),
        (None, None),
    ],
)
def test_find_postage(text, expected):
    found = find_postage(text)
    assert (found and (found.day, found.cents)) == expected


def test_a_label_gets_date_postage_and_the_real_sender():
    metadata = normalize_metadata(_metadata(), LABEL)
    assert metadata["filename"] == "2025-11-15_Einschreiben_Postlabel"
    assert metadata["monetary_amounts"] == ["3,45 EUR"]
    assert metadata["correspondent"] == "Erika Muster"


def test_a_misread_year_is_corrected():
    assert not date_supported_by_text("2015-11-15", LABEL)
    metadata = normalize_metadata(_metadata(filename="2015-11-15_Einschreiben"), LABEL)
    assert metadata["filename"] == "2025-11-15_Einschreiben"


@pytest.mark.parametrize("read", ["Unknown", "Stadt Beispielhausen", None])
def test_the_sender_is_the_printed_return_address_not_what_the_ai_took(read):
    metadata = normalize_metadata(_metadata(absender=read), LABEL)
    assert (metadata["correspondent"], metadata["absender"]) == ("Erika Muster", "Erika Muster")


def test_without_a_return_address_the_sender_stays():
    text = LABEL.replace("Erika Muster, Lindenweg 3, 12345 Musterstadt\n", "")
    metadata = normalize_metadata(_metadata(absender="Stadt Beispielhausen"), text)
    assert (metadata["correspondent"], metadata["absender"]) == ("Deutsche Post", "Stadt Beispielhausen")


@pytest.mark.parametrize(
    ("read", "expected"),
    [
        ("Muster", "Muster"),
        ("Stadt Beispielhausen", "Erika Muster"),
        ("Unknown", "Erika Muster"),
        (None, "Erika Muster"),
    ],
)
def test_only_another_form_of_the_printed_name_stays(read, expected):
    assert normalize_metadata(_metadata(correspondent=read), LABEL)["correspondent"] == expected


def test_two_return_addresses_are_no_answer():
    assert return_address_name(f"{LABEL}\nMax Beispiel, Ahornweg 1, 54321 Beispielhausen") is None
    assert return_address_name(None) is None


def test_a_letter_that_shows_its_stamp_keeps_its_own_details():
    text = f"{LABEL}\nMusterstadt, 12.11.2025\n" + "vielen Dank für Ihre Nachricht " * 20
    assert not is_postage_label(text)
    metadata = _metadata(filename="2025-11-12_Brief", monetary_amounts=["94,21 EUR"])
    assert normalize_metadata(dict(metadata), text) == metadata


def _record(db, **metadata):
    count = db.query(FileRecord).count()
    record = FileRecord(
        filehash=f"hash-{count}",
        original_filename="label.pdf",
        local_filename=f"/tmp/{count}.pdf",
        file_size=1,
        mime_type="application/pdf",
        ocr_text=LABEL,
        ai_metadata=json.dumps(_metadata(**metadata)),
    )
    db.add(record)
    db.commit()
    return record


def test_backfill_previews_applies_and_reverts(db_session):
    label = _record(db_session)
    edited = _record(db_session, edited_fields=["date"], date="2025-11-20")
    before = label.ai_metadata, edited.ai_metadata

    assert run(db_session)["file_ids"] == [label.id]
    assert label.ai_metadata == before[0]

    assert run(db_session, apply=True)["count"] == 1
    stored = json.loads(label.ai_metadata)
    assert stored["filename"].startswith("2025-11-15_") and BACKUP_KEY in stored
    assert run(db_session, apply=True)["count"] == 0

    assert run(db_session, revert=True)["count"] == 1
    assert json.loads(label.ai_metadata) == json.loads(before[0])
    assert edited.ai_metadata == before[1]


def test_backfill_can_be_limited_to_a_sample(db_session):
    first, second = _record(db_session), _record(db_session, absender="Stadt Beispielhausen")
    before = second.ai_metadata

    assert run(db_session, apply=True, only=[second.id])["file_ids"] == [second.id]
    assert json.loads(second.ai_metadata)["absender"] == "Erika Muster"
    assert BACKUP_KEY not in json.loads(first.ai_metadata)

    run(db_session, revert=True)
    assert json.loads(second.ai_metadata) == json.loads(before)
