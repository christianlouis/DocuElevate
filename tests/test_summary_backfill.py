"""Backfill of the short document description."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.models import FileRecord
from app.tasks import summary_backfill
from app.utils import summary_ai
from app.utils.metadata_prompt import build_metadata_prompt


def test_prompt_asks_for_summary() -> None:
    assert "**summary**" in build_metadata_prompt("text")


def test_clean_summary_and_store_keeps_other_fields() -> None:
    assert summary_ai.clean_summary('  "Ein Brief.\n  Von X." ') == "Ein Brief. Von X."
    record = SimpleNamespace(ai_metadata=json.dumps({"title": "T", "tags": ["a"]}))
    summary_ai.store_summary(record, "Kurz.", "m1")
    stored = json.loads(record.ai_metadata)
    assert stored == {"title": "T", "tags": ["a"], "summary": "Kurz.", "summary_model": "m1"}
    assert summary_ai.has_summary(record)
    assert not summary_ai.has_summary(SimpleNamespace(ai_metadata="kaputt"))


def test_unknown_level_is_rejected() -> None:
    with pytest.raises(ValueError):
        summary_ai.generate_summary(SimpleNamespace(id=1, ocr_text="x"), "nope")


def test_generate_summary_skipped_when_ai_off() -> None:
    record = SimpleNamespace(id=1, ocr_text="x", owner_id="u", tribe_id=None)
    with patch.object(summary_ai, "ai_enabled_for_file", return_value=False):
        assert summary_ai.generate_summary(record, "standard") is None


def test_generate_summary_uses_level_model() -> None:
    record = SimpleNamespace(id=1, ocr_text="Rechnung Hotel", owner_id="u", tribe_id=None, ai_metadata="{}")
    provider = MagicMock()
    provider.chat_completion.return_value = '"Eine Hotelrechnung."'
    with (
        patch.object(summary_ai, "ai_enabled_for_file", return_value=True),
        patch.object(summary_ai, "effective_ai_config", return_value=None),
        patch("app.utils.ai_provider.instance_provider", return_value=provider),
        patch.object(summary_ai, "model_for", return_value="cheap-model"),
    ):
        assert summary_ai.generate_summary(record, "standard") == ("Eine Hotelrechnung.", "cheap-model")
    assert provider.chat_completion.call_args.kwargs["model"] == "cheap-model"


def test_summarize_document_stores_and_is_idempotent(db_session) -> None:
    record = FileRecord(
        filehash="h-sum-1",
        original_filename="a.pdf",
        local_filename="/tmp/a.pdf",
        file_size=1,
        mime_type="application/pdf",
        ocr_text="Text",
        ai_metadata=json.dumps({"title": "T"}),
    )
    db_session.add(record)
    db_session.commit()
    file_id = record.id
    with (
        patch.object(summary_backfill, "SessionLocal", return_value=db_session),
        patch.object(summary_backfill, "generate_summary", return_value=("Kurz.", "m1")) as gen,
        patch.object(db_session, "close", lambda: None),
    ):
        first = summary_backfill.summarize_document.run(file_id, "standard")
        second = summary_backfill.summarize_document.run(file_id, "standard")
    assert first == {"stored": True, "model": "m1"}
    assert second == {"skipped": True}
    assert gen.call_count == 1
    db_session.refresh(record)
    assert json.loads(record.ai_metadata)["summary"] == "Kurz."


def test_start_rejects_unknown_level_and_queues_known(client, admin_via_auth_helper) -> None:
    bad = client.post("/api/admin/summary-backfill", json={"level": "nope"})
    assert bad.status_code == 422
    with patch("app.api.summary_backfill.start_summary_backfill.delay", return_value=SimpleNamespace(id="t1")) as delay:
        ok = client.post("/api/admin/summary-backfill", json={"days": 90, "limit": 10, "level": "standard"})
    assert ok.status_code == 200 and ok.json()["task_id"] == "t1"
    delay.assert_called_once_with(days=90, limit=10, level="standard", fix_language=False)


def test_compare_returns_pairs(client, db_session, admin_via_auth_helper) -> None:
    record = FileRecord(
        filehash="h-sum-2",
        original_filename="b.pdf",
        local_filename="/tmp/b.pdf",
        file_size=1,
        mime_type="application/pdf",
        ocr_text="Text",
        ai_metadata=json.dumps({"title": "T", "summary": "Alt.", "summary_model": "m1"}),
    )
    db_session.add(record)
    db_session.commit()
    with patch("app.api.summary_backfill.generate_summary", return_value=("Neu.", "m2")):
        response = client.post(
            "/api/admin/summary-backfill/compare", json={"file_ids": [record.id], "level": "standard"}
        )
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert (item["stored"], item["compare"], item["compare_model"]) == ("Alt.", "Neu.", "m2")


def test_compare_passes_model_override(client, db_session, admin_via_auth_helper) -> None:
    record = FileRecord(
        filehash="h-sum-3",
        original_filename="c.pdf",
        local_filename="/tmp/c.pdf",
        file_size=1,
        mime_type="application/pdf",
        ocr_text="Text",
        ai_metadata=json.dumps({"summary": "Alt."}),
    )
    db_session.add(record)
    db_session.commit()
    with patch("app.api.summary_backfill.generate_summary", return_value=("Neu.", "big")) as gen:
        response = client.post(
            "/api/admin/summary-backfill/compare",
            json={"file_ids": [record.id], "model": "docuelevate-level-gruendlich"},
        )
    assert response.status_code == 200
    gen.assert_called_once()
    assert gen.call_args.args[2] == "docuelevate-level-gruendlich"


def test_language_guess_and_mismatch() -> None:
    assert summary_ai.guess_language("This is a receipt for a purchase of food and drinks.") == "en"
    assert summary_ai.guess_language("Dies ist eine Quittung für den Kauf von Speisen und Getränken.") == "de"
    assert summary_ai.guess_language("Visa 14,77") is None
    wrong = SimpleNamespace(ai_metadata=json.dumps({"language": "de", "summary": "This is a receipt for the food."}))
    right = SimpleNamespace(
        ai_metadata=json.dumps({"language": "de", "summary": "Dies ist eine Quittung für das Essen."})
    )
    assert summary_ai.summary_language_mismatch(wrong)
    assert not summary_ai.summary_language_mismatch(right)


def test_prompt_names_language() -> None:
    assert "in German" in summary_ai.build_summary_messages("x", "de")[1]["content"]
    assert "document's own language" in summary_ai.build_summary_messages("x", None)[1]["content"]


def test_german_text_with_an_and_in_is_not_english() -> None:
    assert summary_ai.guess_language("Rechnung der Stadtwerke an einen Kunden. Zahlbar in zwei Raten.") != "en"


def test_refusal_is_not_a_summary() -> None:
    assert summary_ai.clean_summary("I'm sorry, I can't help with that.") == ""
    assert summary_ai.clean_summary("Ich kann das nicht beschreiben.") == ""
    assert summary_ai.clean_summary("Eine Rechnung.") == "Eine Rechnung."


def test_blank_ocr_text_is_skipped() -> None:
    record = SimpleNamespace(id=1, ocr_text="  \n ", owner_id="u", tribe_id=None, ai_metadata="{}")
    assert summary_ai.generate_summary(record, "standard") is None


def test_failed_language_fix_is_stored_once_and_not_retried(db_session) -> None:
    record = FileRecord(
        filehash="h-sum-4",
        original_filename="d.pdf",
        local_filename="/tmp/d.pdf",
        file_size=1,
        mime_type="application/pdf",
        ocr_text="Text",
        ai_metadata=json.dumps({"language": "de", "summary": "This is a receipt for the food and the drinks."}),
    )
    db_session.add(record)
    db_session.commit()
    file_id = record.id
    english_again = ("This is a receipt for the food and the drinks again.", "m1")
    with (
        patch.object(summary_backfill, "SessionLocal", return_value=db_session),
        patch.object(summary_backfill, "generate_summary", return_value=english_again) as gen,
        patch.object(db_session, "close", lambda: None),
    ):
        first = summary_backfill.summarize_document.run(file_id, "standard", True)
        second = summary_backfill.summarize_document.run(file_id, "standard", True)
    assert first == {"skipped": True, "reason": "language_not_fixed"}
    assert second == {"skipped": True}
    assert gen.call_count == 1
    assert json.loads(record.ai_metadata)["summary"].startswith("This is a receipt for the food and the drinks.")
