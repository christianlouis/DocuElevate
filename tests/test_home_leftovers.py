"""Plain wording and privacy of an installation at home (#1777)."""

import os

import pytest

from app.auth import get_gravatar_url
from app.config import settings
from app.models import FileProcessingStep, FileRecord, Tribe
from app.services.watch_folder_connection import check_watch_folder
from app.utils.tribe_scope import ensure_personal_scope, tribe_display_name
from app.views.files import _compute_processing_flow


@pytest.fixture
def one_container(monkeypatch):
    monkeypatch.setenv("DOCUELEVATE_EDITION", "lite")


def _local(path: str, **kwargs) -> dict:
    return check_watch_folder({"source_type": "local", "folder_path": path}, None, "en", **kwargs)


def test_folder_check_looks_at_the_real_folder(one_container, tmp_path, monkeypatch):
    assert _local(str(tmp_path), is_admin=True) == {
        "success": True,
        "code": "local_ok",
        "message": "The folder exists and can be read.",
    }
    missing = _local(f"{tmp_path}/missing", is_admin=True)
    assert (missing["success"], missing["code"]) == (False, "local_not_found")
    monkeypatch.setattr(os, "access", lambda *_args: False)
    assert _local(str(tmp_path), is_admin=True)["code"] == "local_unreadable"


def test_folder_check_tells_other_users_nothing_about_the_host(one_container, tmp_path):
    there, missing = _local(str(tmp_path)), _local(f"{tmp_path}/missing")
    assert there == missing
    assert there["code"] == "local_valid"
    # The switch comes from the server, never from the submitted settings.
    forged = check_watch_folder(
        {"source_type": "local", "folder_path": f"{tmp_path}/missing", "_check_local": True}, None, "en"
    )
    assert forged["code"] == "local_valid"


def test_folder_check_with_a_separate_worker_only_checks_the_format(monkeypatch, tmp_path):
    monkeypatch.delenv("DOCUELEVATE_EDITION", raising=False)
    assert _local(f"{tmp_path}/missing", is_admin=True)["code"] == "local_valid"


def test_test_endpoint_only_passes_on_the_real_admin_flag(client, one_container, tmp_path, monkeypatch):
    body = {
        "integration_type": "WATCH_FOLDER",
        "config": {"source_type": "local", "folder_path": f"{tmp_path}/missing"},
    }
    for user, code in (({"id": "a", "is_admin": True}, "local_not_found"), ({"id": "b"}, "local_valid")):
        monkeypatch.setattr("app.auth.get_current_user", lambda _request, user=user: user)
        response = client.post("/api/integrations/test", json=body)
        assert response.status_code == 200
        assert response.json()["code"] == code


def test_no_gravatar_at_home(monkeypatch):
    monkeypatch.setattr(settings, "home_mode", True)
    assert get_gravatar_url("someone@example.com") == "/static/images/default-avatar.svg"
    monkeypatch.setattr(settings, "home_mode", False)
    assert get_gravatar_url("someone@example.com").startswith("https://www.gravatar.com/")


def test_personal_tribe_name_is_translated_and_hides_the_address(db_session):
    _tenant, tribe_id = ensure_personal_scope(db_session, "someone@example.com")
    tribe = db_session.get(Tribe, tribe_id)
    assert tribe_display_name(tribe, "someone@example.com", "de") == "Mein persönlicher Bereich"
    shared = Tribe(id="shared", tenant_id="default", name="Familie Beispiel")
    assert tribe_display_name(shared, "someone@example.com", "de") == "Familie Beispiel"


def test_processing_steps_have_everyday_names():
    labels = {stage["key"]: stage["label"] for stage in _compute_processing_flow([], locale="de")}
    assert labels["extract_metadata_with_gpt"] == "Absender, Datum und Art erkennen"
    assert labels["finalize_document_storage"] == "Dokument benennen und ablegen"
    assert not [label for label in labels.values() if "file_processing." in label or "GPT" in label]


@pytest.mark.parametrize(
    ("skipped", "configured", "complete"),
    [
        ("extract_metadata_with_gpt", False, True),
        ("extract_metadata_with_gpt", True, False),
        ("embed_metadata_into_pdf", False, False),
    ],
)
def test_document_without_ai_counts_as_completed(
    client, db_session, tmp_path, monkeypatch, skipped, configured, complete
):
    monkeypatch.setattr("app.utils.ai_provider.is_ai_provider_configured", lambda: configured)
    done = tmp_path / "done.pdf"
    done.write_bytes(b"%PDF-1.4")
    record = FileRecord(
        filehash="h",
        original_filename="a.pdf",
        local_filename="a.pdf",
        original_file_path=str(done),
        processed_file_path=str(done),
        file_size=1,
        mime_type="application/pdf",
        ocr_text="Stadtwerke <b>Musterstadt</b>",
    )
    db_session.add(record)
    db_session.flush()
    for step in ("create_file_record", "check_text", "extract_text", "send_to_all_destinations"):
        db_session.add(FileProcessingStep(file_id=record.id, step_name=step, status="success"))
    db_session.add(FileProcessingStep(file_id=record.id, step_name=skipped, status="skipped"))
    db_session.commit()

    page = client.get(f"/files/{record.id}/process").text

    assert ("Completed with limitations" in page) is not complete
    # The recognised text and the way to the document are on the page, and the text is escaped.
    assert "Stadtwerke &lt;b&gt;Musterstadt&lt;/b&gt;" in page
    assert f'href="/files/{record.id}"' in page
