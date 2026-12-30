"""A signed PDF stays byte for byte the same on every way through DocuElevate, and older broken copies are repaired."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pypdf
import pytest
from click.testing import CliRunner
from sqlalchemy.orm import Session, sessionmaker

from app import database
from app.cli import cli
from app.config import settings
from app.models import FileProcessingStep, FileRecord, IntegrationDirection, IntegrationType, UserIntegration
from app.services import document_merge, signed_letter
from app.tasks import convert_to_pdfa, embed_metadata_into_pdf, repair_text
from app.tasks.document_split import analyse_file
from app.tasks.upload_to_notion import upload_to_notion
from app.tasks.upload_to_user_integration import DestinationSizeLimitError, _upload_email
from app.utils import pdf_delivery, signed_restore
from app.utils import text_layer_backfill as copies
from app.utils.einvoice_pdf import embed_invoice_xml
from app.utils.file_splitting import should_split_file
from app.utils.signed_pdf import deliver_whole, is_signed, signed_file
from tests.next_pages import make_letter, make_tribe, signed_in
from tests.test_destination_size_policies import _cfg, _smtp
from tests.test_signed_letters import _certificate, _sign
from tests.test_split_by_hand import propose, start
from tests.test_split_on_ingest import _run_process_document
from tests.test_upload_to_notion import DS, PAGE, _response, _workspace

pytestmark = pytest.mark.integration


def _pdf(pages: int = 2) -> bytes:
    import io

    writer = pypdf.PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(200, 200)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.fixture(scope="module")
def signed() -> bytes:
    authority = _certificate("Muster Trust CA")
    return _sign(_pdf(), _certificate("Karla Beispiel", authority[:2], qualified=1), authority)


@pytest.fixture
def people(db_session: Session, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    for name, value in {"multi_user_enabled": True, "auth_enabled": True, "workdir": str(tmp_path)}.items():
        monkeypatch.setattr(settings, name, value)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


def _old_copy(source: Path, target: Path) -> None:
    """Write the processed copy the way it was done before signed files were left alone."""
    writer = pypdf.PdfWriter()
    for page in pypdf.PdfReader(source).pages:
        writer.add_page(page)
    writer.add_metadata({"/Title": "Vertrag"})
    target.parent.mkdir(exist_ok=True)
    writer.write(target)


@pytest.fixture
def old(db_session: Session, people, tmp_path, signed) -> FileRecord:
    """A document from before: the original is fine, the processed copy has lost its valid signature."""
    original = tmp_path / "original" / "vertrag.pdf"
    original.parent.mkdir()
    original.write_bytes(signed)
    place = tmp_path / "processed" / "vertrag.pdf"
    _old_copy(original, place)
    fields = {"original_file_path": str(original), "processed_file_path": str(place), "mime_type": "application/pdf"}
    file_id = make_letter(db_session, "anna", "vertrag", "sonntag", **fields)
    return db_session.get(FileRecord, file_id)


def test_reprocessing_an_old_document_takes_the_original(db_session, old, signed) -> None:
    assert is_signed(old.processed_file_path)  # the entries are still there, although the signature is broken
    with pytest.raises(signed_letter.SignedLetterError):
        signed_letter.read(Path(old.processed_file_path).read_bytes())
    assert signed_file(old) == old.original_file_path
    with patch.object(embed_metadata_into_pdf, "SessionLocal") as session:
        session.return_value.__enter__.return_value = db_session
        assert embed_metadata_into_pdf._signed_source(old.id) == old.original_file_path


def test_an_incoming_signed_file_is_not_checked_for_several_letters(db_session, tmp_path, signed) -> None:
    pdf = tmp_path / "vertrag.pdf"
    pdf.write_bytes(signed)
    result, split_delay, _, _ = _run_process_document(db_session, tmp_path, pdf)
    assert result.get("status") != "Queued for split check"
    split_delay.assert_not_called()


def test_it_is_never_proposed_or_cut(client, db_session, old) -> None:
    assert analyse_file(old) == {"status": "skipped", "detail": "signed"}
    file_id = old.id
    with signed_in(client, "anna"):
        answer = start(client, file_id)
        assert answer.status_code == 409 and "signed electronically" in answer.json()["detail"]
        propose(db_session, file_id, [(0, 0), (1, 1)], "proposed", pages=2)
        cut = {"parts": [{"start": 1, "end": 1}, {"start": 2, "end": 2}]}
        with patch("app.api.document_splits.queue_split") as queue:
            assert client.post(f"/api/document-splits/{file_id}/apply", json=cut).status_code == 409
        queue.assert_not_called()
    with signed_in(client, "zoe"):  # and a stranger learns nothing about it
        assert start(client, file_id).status_code == 404


def test_single_pages_are_not_merged(db_session, old, tmp_path) -> None:
    with pytest.raises(ValueError, match="signed"):
        document_merge.write_merged_pdf(db_session, [old], str(tmp_path / "merged" / "x.pdf"))


def test_no_archive_copy_no_repair_no_shrinking(db_session, old, tmp_path, signed) -> None:
    with (
        patch.object(convert_to_pdfa, "SessionLocal") as session,
        patch.object(convert_to_pdfa, "log_task_progress") as log,
        patch.object(convert_to_pdfa, "_convert_pdf_to_pdfa") as convert,
    ):
        session.return_value.__enter__.return_value = db_session
        assert convert_to_pdfa.convert_to_pdfa.run(old.id)["status"] == "skipped"
    convert.assert_not_called()
    assert log.call_args.args[2] == "skipped"

    old.ocr_text = "x"
    db_session.commit()
    with (
        patch.object(repair_text, "SessionLocal", database.SessionLocal),
        patch.object(repair_text, "repair_text") as repair,
    ):
        assert repair_text.repair_backlog_document.run(old.id, "anna") == "skipped"
    repair.assert_not_called()

    with patch.object(pdf_delivery, "_run") as ghostscript:
        assert pdf_delivery.shrink_pdf(old.original_file_path, 10) is None
    ghostscript.assert_not_called()
    assert should_split_file(old.original_file_path, 10) is False
    assert embed_invoice_xml(signed, b"<x/>") is None and embed_invoice_xml(_pdf(), b"<x/>") is not None


@pytest.mark.parametrize("address", ["https://docs.example", ""])
def test_notion_gets_a_link_instead_of_parts(old, address, monkeypatch) -> None:
    from app.tasks.upload_to_notion import _WORKSPACE_LIMIT_CACHE

    _WORKSPACE_LIMIT_CACHE.clear()
    monkeypatch.setattr(settings, "public_base_url", "")
    cfg = {
        "data_source_id": DS,
        "attach_pdf": True,
        "shrink_pdf": True,
        "size_policy": "split",
        "document_url_base": address,
    }
    answers = [
        _workspace(100),
        _response(200, {"properties": {"Name": {"type": "title"}}}),
        _response(200, {"id": PAGE}),
    ]
    with patch("app.tasks.upload_to_notion.requests.request", side_effect=answers) as request:
        if address:
            result = upload_to_notion(old.original_file_path, cfg, {"api_token": "secret"}, "task", file_id=9)
            assert result["delivery_mode"] == "link"
        else:
            with pytest.raises(ValueError, match="workspace upload limit"):
                upload_to_notion(old.original_file_path, cfg, {"api_token": "secret"}, "task", file_id=9)
    assert not any("file_uploads" in call.args[1] for call in request.call_args_list)
    _WORKSPACE_LIMIT_CACHE.clear()


def test_a_mail_takes_it_whole_or_not_at_all(old, signed) -> None:
    from email import message_from_string

    for limit, extra in ((50, {"size_policy": "split", "shrink_pdf": True}), (None, {"_delivery_override": "split"})):
        server = _smtp()
        cfg = _cfg(**extra, **({"max_message_size_bytes": limit} if limit else {}))
        with patch("smtplib.SMTP", return_value=server):
            if limit:
                with pytest.raises(DestinationSizeLimitError):
                    _upload_email(old.original_file_path, cfg, {}, "task")
                server.sendmail.assert_not_called()
            else:
                _upload_email(old.original_file_path, cfg, {}, "task")
                [call] = server.sendmail.call_args_list
                assert message_from_string(call.args[2]).get_payload()[1].get_payload(decode=True) == signed


def test_other_files_keep_the_settings_of_the_destination(tmp_path) -> None:
    plain = tmp_path / "plain.pdf"
    plain.write_bytes(_pdf())
    cfg = {"size_policy": "split", "shrink_pdf": True}
    assert deliver_whole(str(plain), cfg, link=True) is cfg


def _run(*args: str) -> dict:
    result = CliRunner().invoke(cli, ["signed-pdfs", "--owner", *args])
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_old_copies_are_repaired_in_place(db_session, old, signed, tmp_path) -> None:
    file_id, place = old.id, Path(old.processed_file_path)
    broken = place.read_bytes()
    db_session.add(
        UserIntegration(
            id=1,
            owner_id="anna",
            name="d",
            integration_type=IntegrationType.DROPBOX,
            direction=IntegrationDirection.DESTINATION,
            config="{}",
            is_active=True,
        )
    )
    db_session.add(FileProcessingStep(file_id=file_id, step_name="upload_to_user_integration_1", status="success"))
    db_session.commit()
    queue = MagicMock()
    with patch("app.tasks.signed_letters.replace_signed_copy.delay", queue):
        # The trial run only lists, and nobody else's documents are touched.
        assert _run("anna")["file_ids"] == [file_id] and place.read_bytes() == broken
        assert _run("zoe")["file_ids"] == []
        assert _run("zoe", "--file-id", str(file_id), "--apply")["documents"] == {str(file_id): "skipped"}
        assert place.read_bytes() == broken and not queue.called
        assert _run("anna", "--apply")["documents"] == {str(file_id): "restored"}
        queue.assert_called_once_with(file_id, 1)
        assert place.read_bytes() == signed == Path(old.original_file_path).read_bytes()
        assert copies.kept_pdf(file_id).read_bytes() == broken
        with patch.object(copies, "replace_copy", return_value="replaced") as replace:
            assert copies.replace_at_destination(file_id, 1) == "replaced"
        assert replace.call_args.kwargs["old"] == copies.kept_pdf(file_id)
        assert _run("anna", "--results", "--file-id", str(file_id)) == {str(file_id): {"1": "replaced"}}
        # Nothing is left to do, and there is a way back.
        assert _run("anna")["file_ids"] == [] and signed_restore.restore(file_id, "anna") == "skipped"
        assert _run("anna", "--file-id", str(file_id), "--apply", "--take-back")["queued"] == 1
        assert place.read_bytes() == broken


@pytest.mark.parametrize("field", ["legal_hold", "deleted_at"])
def test_held_and_deleted_documents_stay_as_they_are(db_session, old, field) -> None:
    from datetime import datetime, timezone

    setattr(old, field, True if field == "legal_hold" else datetime.now(timezone.utc))
    db_session.commit()
    assert list(signed_restore.candidates("anna")) == [] and signed_restore.restore(old.id, "anna") == "skipped"
