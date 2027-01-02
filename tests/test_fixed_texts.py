"""Guard: pages whose texts were moved into the translations stay free of fixed English text (#2010).

The check reads the template itself, without the parts Jinja fills in, and looks at everything a
person can read: text between tags, labels in attributes, and sentences inside scripts. Product
names, addresses and file patterns are the same in every language and are listed in ``SAME_EVERYWHERE``.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import FileRecord, ImapIngestionProfile, Pipeline, ProcessingLog, SettingsAuditLog, UserIntegration

TEMPLATES = Path(__file__).resolve().parent.parent / "frontend" / "templates"

# Add a page here once its texts are translated.
TRANSLATED_PAGES = [
    "admin_scheduled_jobs.html",
    "admin_stripe_wizard.html",
    "audit_log.html",
    "db_wizard.html",
    "dropbox.html",
    "file_annotations.html",
    "file_detail.html",
    "file_view.html",
    "google_drive.html",
    "imap_accounts.html",
    "integrations_dashboard.html",
    "notifications_dashboard.html",
    "onedrive.html",
    "support.html",
]

# Names, addresses and example values that are not translated.
SAME_EVERYWHERE = {
    ":// /google-drive-callback",
    "Accept",
    "Amazon S3",
    "Azure Portal",
    "Azure Storage",
    "Box",
    "Dropbox Developer Apps Console",
    "Dropbox",
    "Google Cloud Console",
    "Google Drive",
    "Nextcloud",
    "Notion",
    "OneDrive",
    "Rclone",
    "SSL",
    "Sonstiges",  # the folder name the server itself uses
    "URL",
    "WebDAV",
    "Webhook",
    "common",
    "documents",
    # Each language is named in its own words.
    *("English", "Deutsch", "Français", "Español", "Italiano", "Português", "Nederlands", "Polski", "Türkçe"),
    *("Svenska", "Dansk", "Norsk", "Suomi", "Čeština", "Română"),
    # Databases and their settings, and the variables for Stripe.
    *("SQLite", "PostgreSQL", "MySQL / MariaDB", "localhost", "docuelevate", "require"),
    *("STRIPE_SECRET_KEY=", "STRIPE_PUBLISHABLE_KEY=", "STRIPE_WEBHOOK_SECRET="),
    "KB",
    "ID",
    "mystorageaccount",
    "– DocuElevate",
    '"Accounts in any organizational directory and personal Microsoft accounts"',  # label in the Azure Portal
}

READ_ATTRIBUTES = {"alt", "aria-label", "placeholder", "title"}
NOT_READ = {"code", "pre", "script", "style"}
JINJA = re.compile(r"\{#.*?#\}|\{%.*?%\}|\{\{.*?\}\}", re.DOTALL)
WORD = re.compile(r"[A-Za-z]{2}")
SCRIPT = re.compile(r"<script\b[^>]*>(.*?)</script\b[^>]*>", re.DOTALL | re.IGNORECASE)
COMMENT = re.compile(r"^[ \t]*//[^\n]*|(?<=[;{},)])[ \t]*//[^\n]*|/\*.*?\*/", re.DOTALL | re.MULTILINE)
LITERAL = re.compile(r"'((?:[^'\\\n]|\\.)*)'|\"((?:[^\"\\\n]|\\.)*)\"|`((?:[^`\\]|\\.)*)`")
# An address, path, key or host given as an example: one word with a dot, slash, digit or the like in it.
EXAMPLE = re.compile(r"^(?=\S*[./:@\d_-])[\w./:@{}$…-]+$")
CONSOLE = re.compile(r"console\.\w+\([^\n]*")
# A capital letter at the start or several plain words: a label or a sentence, not an identifier.
SENTENCE = re.compile(r"^[^A-Za-z]*(?:[A-Z][a-z]+(?:[ .!?:…]|$)|[a-z]+(?: [a-z]+){2,}[.!?…])")


def _blank(match: re.Match[str]) -> str:
    """Keep the line breaks of what is removed, so that line numbers stay right."""
    return re.sub(r"[^\n]", " ", match.group())


def _same_everywhere(text: str) -> bool:
    return text in SAME_EVERYWHERE or EXAMPLE.match(text) is not None


class _PageTexts(HTMLParser):
    """Collects what a person can read on a page."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[int, str]] = []
        self._hidden = 0

    def _note(self, text: str | None) -> None:
        text = " ".join((text or "").split())
        if WORD.search(text) and not _same_everywhere(text):
            self.found.append((self.getpos()[0], text))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._hidden += tag in NOT_READ
        for name, value in attrs:
            if name in READ_ATTRIBUTES:
                self._note(value)
            elif name.startswith((":", "@", "x-")) and value:
                for literal in LITERAL.finditer(value):
                    self._note_literal(literal)

    def handle_endtag(self, tag: str) -> None:
        self._hidden -= tag in NOT_READ and self._hidden > 0

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self._note(data)

    def _note_literal(self, literal: re.Match[str]) -> None:
        text = next(group for group in literal.groups() if group is not None)
        if SENTENCE.match(text):
            self._note(text)


def fixed_texts(source: str) -> list[tuple[int, str]]:
    """Return (line, text) for every text of a template that does not come from the translations."""
    page = JINJA.sub(_blank, source)
    parser = _PageTexts()
    parser.feed(page)
    found = parser.found
    for expression in JINJA.finditer(source):
        if expression.group().startswith("{#"):
            continue
        for literal in LITERAL.finditer(expression.group()):
            text = next(group for group in literal.groups() if group is not None)
            if SENTENCE.match(text) and not _same_everywhere(text):
                found.append((source.count("\n", 0, expression.start()) + 1, text))
    for script in SCRIPT.finditer(page):
        code = CONSOLE.sub(_blank, COMMENT.sub(_blank, script.group(1)))
        for literal in LITERAL.finditer(code):
            text = next(group for group in literal.groups() if group is not None)
            line = page.count("\n", 0, script.start(1) + literal.start()) + 1
            if "<" in text:
                inner = _PageTexts()
                inner.feed(re.sub(r"\$\{[^}]*\}", " ", text))
                found += [(line, part) for _, part in inner.found]
            elif SENTENCE.match(text) and not _same_everywhere(" ".join(text.split())):
                found.append((line, " ".join(text.split())))
    return sorted(found)


@pytest.mark.unit
@pytest.mark.parametrize("page", TRANSLATED_PAGES)
def test_page_has_no_fixed_english_text(page: str) -> None:
    """Every text of a translated page comes from the translations."""
    found = fixed_texts((TEMPLATES / page).read_text(encoding="utf-8"))
    assert not found, "Move these texts into en.json and de.json:\n" + "\n".join(
        f"{page}:{line}: {text}" for line, text in found
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "source",
    [
        "<p>Save changes</p>",
        '<input placeholder="Enter a name">',
        "<p>{{ 'Ready' if ready else 'Not ready' }}</p>",
        "<button x-text=\"busy ? 'Saving' : ''\"></button>",
        "<script>showError('Could not save.');</script>",
        "<script>// A note\nshowError('Could not save.');</script>",
        "<script>box.innerHTML = `<b>${count}</b> <span>letters found</span>`;</script>",
    ],
)
def test_fixed_text_is_found(source: str) -> None:
    """The check sees texts in the page, in attributes and in scripts."""
    assert fixed_texts(source)


@pytest.mark.unit
@pytest.mark.parametrize(
    "source",
    [
        '<p>{{ _("common.save") }}</p>',
        "<script>// Save the form first\nform.method = 'POST'; console.log('Saved it');</script>",
        "<script>row.className = 'flex items-center px-4';</script>",
        "<pre>APP_KEY=value</pre>",
    ],
)
def test_translated_text_and_code_are_not_reported(source: str) -> None:
    """Translated texts, class names, comments and log lines are fine."""
    assert not fixed_texts(source)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("address", "german", "english"),
    [
        ("/google-drive-setup", "Integration für Google Drive einrichten", "Current Status"),
        ("/onedrive-setup", "Integration für OneDrive einrichten", "Register an Azure"),
        ("/dropbox-setup", "Integration für Dropbox einrichten", "Create a Dropbox"),
        ("/imap-accounts", "Webseiten", "Web & Markup"),
        ("/imap-accounts", "Noch keine Postfächer", "No IMAP accounts yet"),
        ("/notifications", "Benachrichtigungsziele", "Add Target"),
        ("/integrations", "ID der Datenquelle", "Data source ID"),
        ("/support", "Schreib uns bei Fragen", "We help with"),
    ],
)
def test_page_in_german(client: TestClient, address: str, german: str, english: str) -> None:
    """The page speaks German, and links inside a sentence stay links."""
    with patch("app.views.onedrive.get_current_user", return_value={"is_admin": True}):
        page = client.get(address, headers={"Accept-Language": "de"}).text
    assert german in page
    assert english not in page
    assert "{link}" not in page
    assert "&lt;a " not in page


@pytest.mark.integration
@pytest.mark.parametrize(
    ("credentials", "label"),
    [(None, "ID des Zielordners:"), ("stored", "Ordner-ID:")],
)
def test_google_drive_names_the_folder_in_german(
    client: TestClient, db_session: Session, credentials: str | None, label: str
) -> None:
    """Both notes about the sign-in are translated and name the chosen folder."""
    with patch("app.views.google_drive.get_current_owner_id", return_value="anna"):
        row = UserIntegration(
            owner_id="anna",
            name="Ablage",
            direction="DESTINATION",
            integration_type="GOOGLE_DRIVE",
            config='{"folder_id": "folder-42"}',
            credentials=credentials,
        )
        db_session.add(row)
        db_session.commit()
        page = client.get(f"/google-drive-setup?integration_id={row.id}", headers={"Accept-Language": "de"}).text
    assert f"<strong>{label}</strong> folder-42" in page
    assert "Already authorized" not in page
    assert "Authorization required" not in page


@pytest.mark.integration
def test_given_attachment_profiles_in_german(client: TestClient, db_session: Session) -> None:
    """The profiles that come with the app are stored in English and shown in the language of the person."""
    for name, builtin in (("Documents Only", True), ("All Files", False)):
        db_session.add(ImapIngestionProfile(name=name, allowed_categories='["pdf"]', is_builtin=builtin))
    db_session.commit()
    page = client.get("/imap-accounts", headers={"Accept-Language": "de"}).text
    assert "Nur Dokumente" in page
    assert "Documents Only" not in page
    assert "All Files" in page, "a profile somebody named keeps its name"


@pytest.mark.integration
def test_document_pages_in_german(client: TestClient, db_session: Session, tmp_path: Path) -> None:
    """The pages of one document speak German, with the reason for the processing profile and the log states."""
    pdf = tmp_path / "rechnung.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    pipeline = Pipeline(name="Rechnungen", is_default=False, is_active=True)
    db_session.add(pipeline)
    db_session.flush()
    document = FileRecord(
        filehash="ab" * 32,
        original_filename="rechnung.pdf",
        local_filename=str(pdf),
        processed_file_path=str(pdf),
        file_size=2048,
        mime_type="application/pdf",
        ocr_text="Rechnung",
        detected_language="fr",
        pipeline_id=pipeline.id,
        pipeline_assignment_source="routing_rule",
        pipeline_assignment_reason="Matched pre-processing routing rule 'Post vom Amt' on sender",
    )
    db_session.add(document)
    db_session.flush()
    db_session.add(ProcessingLog(file_id=document.id, step_name="check_text", status="failure", task_id="1"))
    db_session.commit()
    expected = {
        "detail": ("Zurück zur Übersicht", "Text anzeigen", "In eine andere Sprache übersetzen", "(Regel)"),
        "process": ("<span>Fehlgeschlagen</span>", "Die Regel „Post vom Amt“ hat dieses Profil gewählt."),
        "annotations": ("Kommentare und Anmerkungen", "Dokumentansicht"),
    }
    for page, texts in expected.items():
        body = client.get(f"/files/{document.id}/{page}", headers={"Accept-Language": "de"}).text
        for text in texts:
            assert text in body, page
        assert "Matched pre-processing" not in body
    missing = client.get("/files/999999/detail", headers={"Accept-Language": "de"}).text
    assert "Dokument nicht gefunden." in missing


@pytest.mark.integration
def test_settings_log_in_german(client: TestClient, db_session: Session) -> None:
    """Every kind of row is shown, with the setting named in its button."""
    for action in ("update", "delete", "rollback"):
        db_session.add(SettingsAuditLog(key="site_name", old_value="A", changed_by="anna", action=action))
    db_session.commit()
    admin = {"id": "admin", "email": "admin@example.com", "is_admin": True}
    with patch("app.auth.get_current_user", return_value=admin):
        page = client.get("/admin/settings/audit-log", headers={"Accept-Language": "de"}).text
    for text in ("geändert", "gelöscht", "zurückgesetzt", "site_name auf den Wert aus dieser Zeile zurücksetzen"):
        assert text in page


@pytest.mark.integration
@pytest.mark.parametrize(
    ("address", "german"),
    [
        ("/database-wizard", "Art der Datenbank wählen"),
        ("/admin/scheduled-jobs", "So funktioniert der Zeitplan"),
        ("/admin/settings/audit-log", "Änderungen an den Einstellungen erscheinen hier."),
        ("/admin/stripe-wizard", "Bis du es einträgst, lehnt DocuElevate alle Meldungen von Stripe ab."),
    ],
)
def test_operator_page_in_german(client: TestClient, address: str, german: str) -> None:
    """The pages for operators speak German too."""
    admin = {"id": "admin", "email": "admin@example.com", "is_admin": True}
    with patch("app.auth.get_current_user", return_value=admin):
        page = client.get(address, headers={"Accept-Language": "de"}).text
    assert german in page
    assert "&lt;code" not in page
    assert "&lt;strong" not in page
