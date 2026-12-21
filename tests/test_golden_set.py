"""Real golden set export (#880): only the owner's marked documents, gold values from checked metadata."""

from __future__ import annotations

import json

from click.testing import CliRunner
from sqlalchemy.orm import Session

from app.models import FileRecord
from app.utils.golden_set import export_cases


def _doc(db: Session, n: int, owner: str, tags, text: str = "Rechnung Stadtwerke") -> FileRecord:
    metadata = {"filename": "2026-11-03_Stromrechnung", "title": "Stromrechnung November", "tags": tags,
                "correspondent": "Stadtwerke Musterstadt", "language": "de", "reference_number": "Unknown"}  # fmt: skip
    record = FileRecord(filehash=f"g{n}", original_filename=f"{n}.pdf", local_filename=f"{n}.pdf", owner_id=owner,
                        file_size=1, ocr_text=text, ai_metadata=json.dumps(metadata))  # fmt: skip
    db.add(record)
    db.commit()
    return record


def test_only_marked_documents_of_the_owner(db_session: Session) -> None:
    mine = _doc(db_session, 1, "alice", ["Goldset", "Strom"])
    _doc(db_session, 2, "alice", ["Strom"])
    _doc(db_session, 3, "bob", ["goldset"])
    empty = _doc(db_session, 4, "alice", "goldset, x", text="  ")
    cases, skipped = export_cases(db_session, "alice")
    assert [c["id"] for c in cases] == [f"real-{mine.id}"] and skipped == [empty.id]
    expected = cases[0]["expected"]
    assert expected["date"] == "2026-11-03" and expected["correspondent"] == "Stadtwerke Musterstadt"
    assert "reference_number" not in expected and expected["title_keywords"] == ["Stromrechnung", "November"]


def test_cli_writes_jsonl(db_session: Session, tmp_path, monkeypatch) -> None:
    from contextlib import nullcontext

    from app.cli import cli

    _doc(db_session, 1, "alice", ["goldset"])
    monkeypatch.setattr("app.database.SessionLocal", lambda: nullcontext(db_session))
    out = tmp_path / "cases.jsonl"
    result = CliRunner().invoke(cli, ["goldset-export", "--owner", "alice", "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["cases"] == 1 and len(out.read_text().splitlines()) == 1
