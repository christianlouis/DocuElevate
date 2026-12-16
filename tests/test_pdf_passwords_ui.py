"""Account and document controls for a caller's saved PDF passwords."""

import importlib
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord, FileShare, ProcessingLog, TribeMembership
from app.utils.pdf_security import ENCRYPTED_PDF_MESSAGE
from app.views import account

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "language,title,fields",
    [
        ("en", "PDF passwords", ["What is it for?", "Added on", "Last used", "Times used", "Rename", "Yes, delete"]),
        (
            "de",
            "PDF-Passwörter",
            ["Wofür ist es?", "Hinzugefügt am", "Zuletzt verwendet", "Verwendungen", "Umbenennen"],
        ),
    ],
)
def test_account_page(client: TestClient, language: str, title: str, fields: list[str]) -> None:
    response = client.get("/account/pdf-passwords", headers={"Accept-Language": language})
    assert response.status_code == 200
    html = response.text
    assert 'id="accountSidebarNav"' in html and title in html
    sidebar = html.split('id="accountSidebarNav"', 1)[1].split("</nav>", 1)[0]
    link = sidebar.split('href="/account/pdf-passwords"', 1)[1].split("</a>", 1)[0]
    assert 'aria-current="page"' in link and title in link
    assert all(field in html for field in fields)
    assert 'x-data="pdfPasswords()"' in html and 'x-text="entry.label"' in html
    assert 'aria-describedby="pdf-auto-save-hint"' in html
    assert ':checked="autoSave"' in html and '@change="setAutoSave($el)"' in html
    assert ("Automatic saving" if language == "en" else "Automatisches Speichern") in html
    assert "entries.length >=" not in html and "25 passwords" not in html and "25 Passwörter" not in html
    assert html.count('type="password"') == 1
    assert 'autocomplete="new-password"' in html and 'x-model="password"' not in html
    assert 'name="password"' not in html


@pytest.mark.asyncio
async def test_account_page_requires_login() -> None:
    request = MagicMock(session={}, url="http://localhost/account/pdf-passwords")
    try:
        with patch("app.auth.AUTH_ENABLED", True):
            guarded = importlib.reload(account)
        response = await guarded.pdf_passwords_page(request=request)
        assert response.status_code == 302 and response.headers["location"] == "/login"
    finally:
        importlib.reload(account)


@pytest.fixture
def locked_id(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "owner"})
    doc = FileRecord(
        filehash="locked",
        original_filename="letter.pdf",
        original_file_path="letter.pdf",
        local_filename="letter.pdf",
        file_size=20,
        owner_id="owner",
        tenant_id="test",
        tribe_id="documents",
    )
    db_session.add(doc)
    db_session.add(TribeMembership(user_id="owner", tenant_id="test", tribe_id="documents"))
    db_session.flush()
    db_session.add(
        FileProcessingStep(
            file_id=doc.id, step_name="check_text", status="failure", error_message=ENCRYPTED_PDF_MESSAGE
        )
    )
    db_session.commit()
    return doc.id


@pytest.mark.parametrize(
    "language,try_saved,save,label",
    [
        ("en", "Try my saved passwords", "Save this password for new documents", "What is it for?"),
        (
            "de",
            "Meine gespeicherten Passwörter ausprobieren",
            "Dieses Passwort für neue Dokumente speichern",
            "Wofür ist es?",
        ),
    ],
)
def test_unlock_controls(
    client: TestClient, locked_id: int, language: str, try_saved: str, save: str, label: str
) -> None:
    for path in (f"/files/{locked_id}", "/attention/failed"):
        html = client.get(path, headers={"Accept-Language": language}).text
        assert html.index(try_saved) < html.index('x-ref="unlockPassword"') < html.index(save) < html.index(label)
        assert 'href="/account/pdf-passwords"' in html
        assert 'x-model="save"' in html and 'x-show="autoSave === false && !selected"' in html
        assert 'x-if="(save || autoSave) && !selected"' in html
        assert 'data-save-as :required="!autoSave" maxlength="120"' in html
        assert f"{label} (optional)" in html
        assert ("Automatic saving is on." if language == "en" else "Automatisches Speichern ist aktiv.") in html
        assert 'x-show="preferenceFailed && !selected"' in html
        assert 'x-text="entry.label"' in html and "new-password" in html
        assert 'name="password"' not in html


def test_single_user_can_reach_saved_passwords_from_the_document(
    client: TestClient, locked_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: None)
    html = client.get(f"/files/{locked_id}").text
    assert 'href="/account/pdf-passwords"' in html and "Try my saved passwords" in html
    assert 'href="/account/pdf-passwords"' in client.get("/account/profile").text
    assert 'x-data="pdfPasswords()"' in client.get("/account/pdf-passwords").text


@pytest.mark.parametrize(
    ("code", "language", "labels"),
    [
        ("AES-256-no", "en", ["AES", "256 bits", "Unencrypted", "The password strength is unknown."]),
        ("AES-128-yes", "de", ["PDF-Schutz", "128 Bit", "Verschlüsselt", "XMP-Metadaten"]),
        ("RC4-128-yes", "en", ["RC4 is obsolete", "128 bits", "Encrypted"]),
        ("RC4-40-unknown", "de", ["RC4 ist veraltet", "40 Bit"]),
    ],
)
def test_owner_protection_summary(
    client: TestClient, db_session: Session, locked_id: int, code: str, language: str, labels: list[str]
):
    url = f"/files/{locked_id}"
    assert "Protection details are unavailable" in client.get(url).text
    db_session.add(ProcessingLog(file_id=locked_id, step_name="pdf_protection", status="skipped", detail=code))
    db_session.commit()
    html = client.get(url, headers={"Accept-Language": language}).text
    assert all(label in html for label in labels)
    assert 'id="pdf-protection"' in html
    if code.endswith("unknown"):
        assert "XMP-Metadaten" not in html
    for target in ["/api/logs", f"/api/logs/file/{locked_id}", f"/api/files/{locked_id}", "/attention/failed"]:
        assert code not in client.get(target).text
    db_session.add(
        ProcessingLog(file_id=locked_id, step_name="pdf_protection", status="skipped", detail="malformed-test")
    )
    db_session.commit()
    response = client.get(url)
    assert "Protection details are unavailable" in response.text and "malformed-test" not in response.text
    db_session.get(FileRecord, locked_id).original_file_path = "letter.unlocked.pdf"
    db_session.commit()
    assert 'id="pdf-protection"' not in client.get(url).text


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_shares_do_not_load_saved_password_choices(
    client: TestClient, db_session: Session, locked_id: int, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": role})
    db_session.add(TribeMembership(user_id=role, tenant_id="test", tribe_id="another"))
    db_session.add(FileShare(file_id=locked_id, owner_id="owner", shared_with_user_id=role, role=role))
    db_session.commit()
    html = client.get(f"/files/{locked_id}").text
    assert "Password-protected PDFs" in html
    assert 'id="pdf-protection"' not in html
    assert "pdf-passwords.js" not in html and "Try my saved passwords" not in html
    assert "Save this password for new documents" not in html
    assert "Automatic saving" not in html and "data-save-as" not in html
    assert ('x-ref="unlockPassword"' in html) == (role == "editor")
