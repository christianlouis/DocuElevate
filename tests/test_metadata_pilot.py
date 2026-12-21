"""Paid pilot for documents without metadata (#1604): budget, isolation, comparison. Invented data only."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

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
    assert found[0] == pilot.PilotCandidate(docs[-1].id, "alice", docs[-1].ocr_text, None, "10.pdf")
    assert not hasattr(found[0], "ai_metadata")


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


@pytest.fixture
def pilot_cli_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the CLI on fixed test models without loading operator settings."""
    monkeypatch.setattr("app.utils.ai_quality.levels", lambda: {"standard": "cheap", "maximal": "strong"})
    monkeypatch.setattr("app.utils.ai_quality.default_level", lambda: "standard")
    monkeypatch.setattr("app.utils.config_loader.reload_settings_from_db", lambda s: True)


@pytest.mark.usefixtures("pilot_cli_settings")
def test_cli_needs_check_prices(tmp_path: Path) -> None:
    from app.cli import cli

    result = CliRunner().invoke(cli, ["metadata-pilot", "--max-usd", "5", "--price-in", "1", "--price-out", "1",
                                      "--out", str(tmp_path / "p.jsonl")])  # fmt: skip
    assert result.exit_code != 0 and "--check-price-in" in result.output


def _pdf_doc(db: Session, n: int, tmp_path, *, metadata: str | None = None, text: str = "") -> FileRecord:
    path = tmp_path / f"scan{n}.pdf"
    path.write_bytes(b"%PDF-1.4 fake")
    record = FileRecord(filehash=f"p{n}", original_filename=f"scan{n}.pdf", local_filename=str(path), owner_id="alice",
                        file_size=1, mime_type="application/pdf", ocr_text=text, ai_metadata=metadata)  # fmt: skip
    db.add(record)
    db.commit()
    return record


@pytest.mark.usefixtures("pilot_cli_settings")
@pytest.mark.parametrize("ocr_first", [False, True])
def test_cli_closes_sessions_before_calls_and_flushes_results(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ocr_first: bool
) -> None:
    """Observe session lifetimes inside the calls, including the sample check."""
    from app import database
    from app.cli import cli

    for n in (1, 2):
        if ocr_first:
            _pdf_doc(db_session, n, tmp_path)
        else:
            _doc(db_session, n)

    out = tmp_path / "pilot.jsonl"
    factory = database.SessionLocal
    open_sessions = 0
    calls: list[tuple[str, int]] = []
    visible_lines: list[int] = []

    @contextmanager
    def tracked_session() -> Iterator[Session]:
        nonlocal open_sessions
        open_sessions += 1
        try:
            with factory() as db:
                yield db
        finally:
            open_sessions -= 1

    def fake_ocr(record: pilot.PilotCandidate, budget: pilot.Budget, price: float, cap: int) -> tuple[str, int]:
        calls.append(("ocr", open_sessions))
        return "Rechnung Stadtwerke 2026", 1

    class Provider:
        def chat_completion(self, *, model: str, **kwargs: object) -> str:
            calls.append((model, open_sessions))
            visible_lines.append(len(out.read_text(encoding="utf-8").splitlines()))
            return json.dumps(ANSWER)

    monkeypatch.setattr(database, "SessionLocal", tracked_session)
    monkeypatch.setattr(pilot, "azure_ocr", fake_ocr)
    monkeypatch.setattr("app.utils.ai_provider.get_ai_provider", Provider)
    args = [
        "metadata-pilot", "--max-usd", "5", "--price-in", "1", "--price-out", "1",
        "--samples", "1", "--check-price-in", "1", "--check-price-out", "1", "--out", str(out),
    ]  # fmt: skip
    if ocr_first:
        args.extend(["--ocr-first", "--ocr-price-per-1k-pages", "1"])
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    # run() catches provider exceptions, so assert the observations outside the callbacks.
    ocr_calls = [("ocr", 0)] if ocr_first else []
    assert calls == [*ocr_calls, ("cheap", 0), ("strong", 0), *ocr_calls, ("cheap", 0)]
    assert visible_lines == [0, 0, 1]
    assert json.loads(result.output)["documents"] == 2
    assert len(out.read_text(encoding="utf-8").splitlines()) == 2


def test_ocr_candidates_only_pdfs_without_text_and_metadata(db_session: Session, tmp_path) -> None:
    wanted = [_pdf_doc(db_session, n, tmp_path) for n in range(1, 4)]
    _pdf_doc(db_session, 10, tmp_path, text="Text vorhanden")
    _pdf_doc(db_session, 11, tmp_path, metadata=json.dumps(ANSWER))
    missing = FileRecord(filehash="m", original_filename="gone.pdf", local_filename=str(tmp_path / "gone.pdf"),
                         owner_id="alice", file_size=1, mime_type="application/pdf")  # fmt: skip
    db_session.add(missing)
    db_session.commit()
    found = pilot.ocr_candidates(db_session, 10, exclude_ids={wanted[0].id})
    assert [r.id for r in found] == [wanted[2].id, wanted[1].id]
    assert all(r.ocr_text is None for r in found)


def test_ocr_skips_mislabelled_files_before_applying_limit(db_session: Session, tmp_path: Path) -> None:
    wanted = _pdf_doc(db_session, 1, tmp_path)
    invalid = (b"JVBERi0xLjQ=", b"<?xml version='1.0'?><doc>%PDF-</doc>", b"x" * 1024 + b"%PDF-", b"")
    for n, data in enumerate(invalid, 2):
        record = _pdf_doc(db_session, n, tmp_path)
        Path(record.local_filename).write_bytes(data)
    archive = _pdf_doc(db_session, 10, tmp_path)
    with ZipFile(archive.local_filename, "w", compression=ZIP_STORED) as zipped:
        zipped.writestr("inside.pdf", b"%PDF-1.4")
    assert [r.id for r in pilot.ocr_candidates(db_session, 1)] == [wanted.id]


@pytest.mark.parametrize(
    "prefix", [b"Content-Type: application/pdf\r\n\r\n", b"<junk>\n", b"x" * 1019], ids=["mime", "tag", "boundary"]
)
def test_ocr_accepts_prefixed_original_and_falls_back_to_local_pdf(tmp_path: Path, prefix: bytes) -> None:
    original = tmp_path / "original.pdf"
    local = tmp_path / "local.pdf"
    record = pilot.PilotCandidate(1, "alice", None, str(original), str(local))
    original.write_bytes(prefix + b"%PDF-1.4")
    local.write_bytes(b"%PDF-1.7")
    assert pilot._pdf_path(record) == str(original)
    original.write_bytes(b"JVBERi0xLjQ=")
    assert pilot._pdf_path(record) == str(local)


def test_azure_ocr_works_on_a_copy_and_reserves_pages(db_session: Session, tmp_path, monkeypatch) -> None:
    _pdf_doc(db_session, 1, tmp_path)
    (record,) = pilot.ocr_candidates(db_session, 1)
    seen: list[str] = []

    class FakeAzure:
        def process(self, path: str):
            seen.append(path)
            with open(path, "wb") as handle:  # the real provider overwrites its input
                handle.write(b"searchable")
            return type("R", (), {"text": "Rechnung Stadtwerke"})()

    monkeypatch.setattr("app.utils.ocr_provider.AzureOCRProvider", FakeAzure)
    monkeypatch.setattr(pilot, "pdf_pages", lambda path: 3)
    budget = pilot.Budget(max_usd=1.0, usd_per_mtok_in=0, usd_per_mtok_out=0)
    text, pages = pilot.azure_ocr(record, budget, usd_per_1k_pages=10.0, max_pages=20)
    assert (text, pages) == ("Rechnung Stadtwerke", 3)
    assert round(budget.reserved_usd, 6) == 0.03
    assert seen and seen[0] != record.local_filename
    with open(record.local_filename, "rb") as handle:
        assert handle.read() == b"%PDF-1.4 fake"  # the stored file is untouched
    with pytest.raises(ValueError, match="too_many_pages"):
        pilot.azure_ocr(record, budget, usd_per_1k_pages=10.0, max_pages=2)
    with pytest.raises(pilot.BudgetExceeded):
        pilot.azure_ocr(record, pilot.Budget(0.01, 0, 0), usd_per_1k_pages=10.0, max_pages=20)


def test_run_with_ocr_uses_fresh_text_and_skips_empty(db_session: Session, tmp_path) -> None:
    _pdf_doc(db_session, 1, tmp_path)
    newest = _pdf_doc(db_session, 2, tmp_path)
    records = pilot.ocr_candidates(db_session, 2)
    texts = {records[0].id: ("Rechnung Stadtwerke 2026", 1), records[1].id: ("   ", 2)}
    provider = FakeProvider({"cheap": ANSWER})
    lines: list = []
    summary = pilot.run(records, provider, "cheap", pilot.Budget(1.0, 0.1, 0.5), check_model=None, check_budget=None,
                        samples=0, max_input_tokens=4000, write=lines.append,
                        ocr=lambda record: texts[record.id])  # fmt: skip
    assert summary["documents"] == 1 and summary["failed"] == 1
    assert lines[0].ocr_chars == len("Rechnung Stadtwerke 2026") and lines[0].metadata["title"] == "Stromrechnung"
    assert lines[1].error == "no_text" and provider.calls == ["cheap"]
    db_session.refresh(newest)
    assert not newest.ocr_text and not newest.ai_metadata  # nothing stored


def test_ids_in_file_collects_every_integer_list(tmp_path) -> None:
    from app.cli import _ids_in_file

    path = tmp_path / "ids.json"
    path.write_text(json.dumps({"ids_seed42_order": [5, 6], "queued_index_end": 248, "photo_ids": [7], "x": [[8]]}))
    assert _ids_in_file(str(path)) == {5, 6, 7, 8}
