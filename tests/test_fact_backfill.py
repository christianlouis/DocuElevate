"""Facts backfill for older documents (#1528): estimate, idempotence, stop and resume, priority and scoping."""

import datetime as dt
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentFact, FactBackfillJob, FileRecord
from app.utils import fact_backfill
from app.utils.document_facts import parse_facts
from app.utils.fact_backfill import estimate, parse_answer, run_batch, start_job

SINCE = dt.date(2026, 1, 1)
FACT = {
    "kind": "deadline",
    "due_date": "2030-05-01",
    "label": "Widerspruch einlegen",
    "evidence": "Widerspruch bis 1. Mai 2030",
    "confidence": 80,
}


def _doc(
    db: Session,
    name: str,
    *,
    owner: str = "alice",
    text: str | None = "Brief",
    kind: str = "Brief",
    created: dt.datetime | None = None,
) -> FileRecord:
    record = FileRecord(
        filehash=f"h-{name}",
        original_filename=f"{name}.pdf",
        local_filename=f"{name}.pdf",
        owner_id=owner,
        file_size=1,
        ocr_text=text,
        ai_metadata=json.dumps({"kommunikationsart": kind, "title": name}),
        created_at=created or dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc),
    )
    db.add(record)
    db.commit()
    return record


@pytest.fixture
def corpus(db_session: Session) -> dict[str, FileRecord]:
    docs = {name: _doc(db_session, name) for name in ("a", "b", "c")}
    docs["ad"] = _doc(db_session, "ad", kind="Werbung")
    docs["old"] = _doc(db_session, "old", created=dt.datetime(2025, 6, 1, tzinfo=dt.timezone.utc))
    docs["no_text"] = _doc(db_session, "no_text", text=None)
    docs["bob"] = _doc(db_session, "bob", owner="bob")
    with_fact = _doc(db_session, "with_fact")
    db_session.add(DocumentFact(file_id=with_fact.id, owner_id="alice", kind="deadline", label="x", source="ai"))
    db_session.commit()
    return docs


def _run_all(db: Session, job_id: int, batch_size: int = 10) -> None:
    while run_batch(db, job_id, batch_size=batch_size):
        pass


@pytest.mark.integration
def test_estimate_equals_documents_processed(db_session: Session, corpus) -> None:
    numbers = estimate(db_session, "alice", SINCE)
    with patch.object(fact_backfill, "facts_for", return_value=[]) as ai:
        job = start_job(db_session, "alice", SINCE)
        _run_all(db_session, job.id)

    db_session.refresh(job)
    assert numbers["documents"] == 3
    assert job.status == "done" and job.processed == numbers["documents"] == job.total == ai.call_count
    assert {call.args[0].id for call in ai.call_args_list} == {corpus[n].id for n in ("a", "b", "c")}


@pytest.mark.integration
def test_running_twice_creates_nothing_twice_and_keeps_metadata(db_session: Session, corpus) -> None:
    before = {r.id: r.ai_metadata for r in db_session.query(FileRecord)}
    with patch.object(fact_backfill, "facts_for", return_value=parse_facts([FACT])) as ai:
        first = start_job(db_session, "alice", SINCE)
        _run_all(db_session, first.id)
        second = start_job(db_session, "alice", SINCE)
        _run_all(db_session, second.id)

    facts = db_session.query(DocumentFact).filter(DocumentFact.label == FACT["label"]).count()
    assert facts == 3 and ai.call_count == 3
    assert second.total == 0 and second.status == "done"
    assert {r.id: r.ai_metadata for r in db_session.query(FileRecord)} == before


@pytest.mark.integration
def test_stop_and_resume(db_session: Session, corpus) -> None:
    with patch.object(fact_backfill, "facts_for", return_value=[]) as ai:
        job = start_job(db_session, "alice", SINCE)
        assert run_batch(db_session, job.id, batch_size=1) is True
        job.status = "stopped"
        db_session.commit()
        assert run_batch(db_session, job.id, batch_size=1) is False
        assert job.processed == 1

        resumed = start_job(db_session, "alice", SINCE)
        assert resumed.id == job.id and resumed.status == "running"
        _run_all(db_session, job.id, batch_size=1)

    assert job.processed == 3 and job.status == "done" and ai.call_count == 3


@pytest.mark.unit
def test_batches_go_behind_new_intake() -> None:
    from app.celery_app import celery
    from app.tasks.fact_backfill import queue_fact_backfill, run_fact_backfill

    with patch.object(run_fact_backfill, "apply_async") as queued:
        queue_fact_backfill(7)
    assert queued.call_args.kwargs["priority"] == settings.corpus_backfill_task_priority > 0
    assert celery.conf.task_routes["run_fact_backfill"] == {"queue": "document_processor"}


@pytest.mark.unit
def test_parse_answer_keeps_only_valid_facts() -> None:
    answer = 'Sure: {"facts": [' + json.dumps(FACT) + ', {"kind": "bogus", "label": "x"}]}'
    assert [f["label"] for f in parse_answer(answer)] == [FACT["label"]]
    assert parse_answer("no json") == [] and parse_answer('{"facts": "x"}') == []


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)

    def login(user: str) -> None:
        monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})

    return login


@pytest.mark.integration
def test_api_is_scoped_to_the_caller(client: TestClient, db_session: Session, corpus, signed_in) -> None:
    signed_in("bob")
    with patch("app.api.facts.queue_fact_backfill") as queued:
        bob = client.get("/api/facts/backfill?since=2026-01-01").json()
        started = client.post("/api/facts/backfill", json={"since": "2026-01-01"}).json()
    assert bob["estimate"]["documents"] == 1 and started["job"]["total"] == 1
    queued.assert_called_once()

    signed_in("alice")
    alice = client.get("/api/facts/backfill?since=2026-01-01").json()
    assert alice["estimate"]["documents"] == 3 and alice["job"] is None
    assert client.post("/api/facts/backfill/stop").status_code == 404
    assert db_session.query(FactBackfillJob).filter(FactBackfillJob.owner_id == "bob").one().status == "running"


@pytest.mark.integration
def test_facts_for_asks_only_for_facts_at_the_lowest_level(db_session: Session, corpus) -> None:
    record = corpus["a"]

    class Provider:
        def chat_completion(self, messages, model, temperature):
            self.messages, self.model = messages, model
            return json.dumps({"facts": [FACT]})

    provider = Provider()
    with (
        patch("app.utils.ai_provider.instance_provider", return_value=provider),
        patch.object(fact_backfill, "levels", return_value={"standard": "small-model", "maximal": "big-model"}),
        patch("app.utils.ai_quality.levels", return_value={"standard": "small-model", "maximal": "big-model"}),
        patch.object(fact_backfill, "ai_enabled_for_file", return_value=True),
        patch.object(fact_backfill, "effective_ai_config", return_value=None),
    ):
        facts = fact_backfill.facts_for(record)

    assert provider.model == "small-model"
    assert '{"facts": [...]}' in provider.messages[1]["content"] and "title" not in provider.messages[1]["content"]
    assert [f["label"] for f in facts] == [FACT["label"]]
