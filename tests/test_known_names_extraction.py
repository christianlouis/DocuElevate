"""Check the real extraction task at the AI, facts, contracts and PDF hand-offs (#1735)."""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from app import database
from app.config import settings
from app.models import FileRecord, TribeMembership
from app.tasks import extract_metadata_with_gpt as task
from app.utils.ai_consent import ai_owner_scope


@pytest.mark.integration
@pytest.mark.parametrize("enabled", [False, True])
def test_known_names_in_extraction(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    """Map the e-invoice seller before preserving edits and passing metadata downstream."""
    monkeypatch.setattr(settings, "metadata_prefer_existing_names", enabled)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "paperless_host", None)
    text = "Stadtwerke München"
    pdf = tmp_path / "bill.pdf"
    pdf.touch()
    scope = {"owner_id": "alice", "tenant_id": "t", "tribe_id": "north"}
    db_session.add(TribeMembership(tenant_id="t", tribe_id="north", user_id="alice"))
    previous = {"correspondent": text, "document_type": "INVOICE", "tags": ["Strom"]}
    db_session.add(
        FileRecord(filehash="old", file_size=1, local_filename="old.pdf", ai_metadata=json.dumps(previous), **scope)
    )
    document = FileRecord(filehash="new", file_size=1, local_filename=str(pdf), **scope)
    db_session.add(document)
    db_session.commit()

    def answer(**kwargs: object) -> str:
        # An edit made while the AI is working must survive even if it matches an existing name.
        document.ai_metadata = json.dumps({"absender": "STADTWERKE MÜNCHEN", "edited_fields": ["absender"]})
        db_session.commit()
        return '{"correspondent":"Wrong seller","document_type":"Letter","tags":["strom","STROM"]}'

    with (
        ai_owner_scope("alice"),
        patch.object(task, "SessionLocal", database.SessionLocal),
        patch.object(task, "is_ai_provider_configured", return_value=True),
        patch.object(task, "get_ai_provider") as provider,
        patch.object(task, "_sample_text_for_metadata", return_value=(text, 3, 3)),
        patch.object(task, "log_task_progress"),
        patch.object(task, "extract_embedded_xml", return_value=b"<Invoice/>"),
        patch.object(task, "parse_invoice", return_value={"seller": "stadtwerke münchen"}),
        patch.object(task, "_metadata_for_embedding", wraps=task._metadata_for_embedding) as prepare,
        patch.object(task, "facts_allowed", return_value=True) as facts,
        patch.object(task, "replace_ai_facts"),
        patch.object(task, "attach_document", return_value=None) as contract,
        patch.object(task, "_store_tax"),
        patch.object(task.embed_metadata_into_pdf, "delay") as embed,
    ):
        completion = provider.return_value.chat_completion
        completion.side_effect = answer
        task.extract_metadata_with_gpt.__wrapped__(str(pdf), text, document.id, allow_text_repair=False)

    messages = completion.call_args.kwargs["messages"]
    prompt = messages[1]["content"]
    if enabled:
        assert '"Strom"' in prompt[: prompt.index("Extracted text:")]
    else:
        # UTF-8 bytes of the pre-#1735 prompt for this input, including whitespace.
        assert messages[0] == {"role": "system", "content": "You are an intelligent document classifier."}
        assert (
            hashlib.sha256(prompt.encode()).hexdigest()
            == "56c7d089f3d6296390282f81f87c83809ee3ffc9a9af152eafb9b05e1324419d"
        )

    seller = text if enabled else "stadtwerke münchen"
    assert prepare.call_args.args[1]["absender"] == seller
    for metadata in (facts.call_args.args[0], contract.call_args.args[2], embed.call_args.args[2]):
        assert metadata["correspondent"] == seller
        assert metadata["absender"] == "STADTWERKE MÜNCHEN"
        assert metadata["document_type"] == ("INVOICE" if enabled else "Invoice")
        assert metadata["tags"] == (["Strom"] if enabled else ["strom", "STROM"])
