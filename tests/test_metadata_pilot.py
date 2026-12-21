"""Paid pilot for documents without metadata (#1604): budget, isolation, comparison. Invented data only."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner
from sqlalchemy.orm import Session

from app.models import FileRecord
from app.utils import metadata_pilot as pilot

ANSWER = {"title": "Stromrechnung", "document_type": "Invoice", "correspondent": "Stadtwerke", "language": "de",
          "filename": "2026-11-02_Stromrechnung", "tags": []}  # fmt: skip


class FakeProvider:
    def __init__(self, answers: dict[str, dict]) -> None:
        self.answers = answers
        self.calls: list[str] = []

    def chat_completion(self, messages, model, temperature=0, **kwargs) -> str:
        self.calls.append(model)
        return json.dumps(self.answers[model])


def _doc(db: Session, n: int, metadata: str | None = None, text: str = "Rechnung Stadtwerke 2026") -> FileRecord:
    record = FileRecord(filehash=f"h{n}", original_filename=f"{n}.pdf", local_filename=f"{n}.pdf", owner_id="alice",
                        file_size=1, ocr_text=text, ai_metadata=metadata)  # fmt: skip
    db.add(record)
    db.commit()
    return record


@pytest.fixture
def docs(db_session: Session) -> list[FileRecord]:
    records = [_doc(db_session, n) for n in range(1, 11)]
    _doc(db_session, 99, metadata=json.dumps(ANSWER))  # already has metadata
    _doc(db_session, 98, text="")  # no text
    return records


def test_budget_reserves_and_refuses_before_passing_the_ceiling() -> None:
    budget = pilot.Budget(max_usd=0.01, usd_per_mtok_in=1.0, usd_per_mtok_out=2.0)
    budget.reserve(1000)  # 1150 * 1 + 2000 * 2 = 5150 µUSD
    with pytest.raises(pilot.BudgetExceeded):
        budget.reserve(1000)
    assert budget.calls == 1 and round(budget.reserved_usd, 6) == 0.00515


def test_candidates_only_without_metadata_newest_first(db_session: Session, docs: list[FileRecord]) -> None:
    found = pilot.candidates(db_session, 5)
    assert [r.id for r in found] == [r.id for r in reversed(docs)][:5]


def test_run_writes_file_only_and_checks_samples(db_session: Session, docs: list[FileRecord], monkeypatch) -> None:
    queued: list = []
    monkeypatch.setattr("app.tasks.embed_metadata_into_pdf.embed_metadata_into_pdf.delay", queued.append)
    strong = {**ANSWER, "title": "Stromrechnung November"}
    provider = FakeProvider({"cheap": ANSWER, "strong": strong})
    lines: list[str] = []
    summary = pilot.run(
        pilot.candidates(db_session, 10), provider, "cheap", pilot.Budget(5, 1, 1),
        check_model="strong", check_budget=pilot.Budget(5, 1, 1), samples=5, max_input_tokens=4000,
        write=lambda r: lines.append(pilot.to_json(r)),
    )  # fmt: skip
    assert summary["documents"] == 10 and summary["failed"] == 0 and summary["stopped"] is None
    assert summary["checked"] == 5 and summary["agreement"]["title"] == 0.0 and summary["agreement"]["date"] == 1.0
    assert provider.calls.count("cheap") == 10 and provider.calls.count("strong") == 5
    assert len(lines) == 10 and "Rechnung Stadtwerke" not in "".join(lines)  # no document text in the file
    db_session.expire_all()
    assert all(
        r.ai_metadata is None for r in db_session.query(FileRecord).filter(FileRecord.id.in_([d.id for d in docs]))
    )
    assert queued == []


def test_run_stops_at_the_ceiling(db_session: Session, docs: list[FileRecord]) -> None:
    provider = FakeProvider({"cheap": ANSWER})
    budget = pilot.Budget(max_usd=0.0005 * 3, usd_per_mtok_in=0, usd_per_mtok_out=0.25)  # 0.0005 per call
    summary = pilot.run(pilot.candidates(db_session, 10), provider, "cheap", budget, check_model=None,
                        check_budget=None, samples=0, max_input_tokens=4000, write=lambda r: None)  # fmt: skip
    assert summary["documents"] == 3 and summary["stopped"] and len(provider.calls) == 3
    assert summary["reserved_usd"] <= 0.0015


def test_json_retries_count_against_the_budget(db_session: Session, docs: list[FileRecord]) -> None:
    class Broken(FakeProvider):
        def chat_completion(self, messages, model, temperature=0, **kwargs) -> str:
            self.calls.append(model)
            return "no json here"

    provider = Broken({})
    budget = pilot.Budget(5, 1, 1)
    summary = pilot.run(pilot.candidates(db_session, 1), provider, "cheap", budget, check_model=None,
                        check_budget=None, samples=0, max_input_tokens=4000, write=lambda r: None)  # fmt: skip
    assert summary["failed"] == 1 and budget.calls == len(provider.calls) >= 2


def test_cli_needs_check_prices(monkeypatch, tmp_path) -> None:
    from app.cli import cli

    monkeypatch.setattr("app.utils.ai_quality.levels", lambda: {"standard": "cheap", "maximal": "strong"})
    monkeypatch.setattr("app.utils.ai_quality.default_level", lambda: "standard")
    monkeypatch.setattr("app.utils.config_loader.reload_settings_from_db", lambda s: True)
    result = CliRunner().invoke(cli, ["metadata-pilot", "--max-usd", "5", "--price-in", "1", "--price-out", "1",
                                      "--out", str(tmp_path / "p.jsonl")])  # fmt: skip
    assert result.exit_code != 0 and "--check-price-in" in result.output
