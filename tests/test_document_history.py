"""The original and the versions on the page of a document, and the way back to an earlier one (#2085)."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import DocumentSource, DocumentSplitProposal, FileProcessingStep, FileRecord, FileShare, UserIntegration
from app.services import document_history as history
from app.utils import delivered_copies, text_layer_backfill
from app.utils import document_versions as versions
from app.utils.page_turns import PageEdits, apply_edits
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in
from tests.test_page_turns import needs_poppler, rotations, scan, sheet

pytestmark = [pytest.mark.integration, pytest.mark.requires_db]


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as started:
        yield started


@pytest.fixture
def letter(client, db_session: Session, tmp_path: Path, monkeypatch) -> int:
    """A letter of Anna with the original, the version of the machine, and one whose second page Ben turned."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind()))
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe Sommer"}, admin="zoe")
    for name in ("original", "processed"):
        (tmp_path / name).mkdir()
    original = scan(tmp_path / "original" / "in.pdf", sheet(), sheet())
    filed = tmp_path / "processed" / "Strom.pdf"
    file_id = make_letter(
        db_session,
        "anna",
        "Strom",
        "sonntag",
        original_file_path=original,
        processed_file_path=str(filed),
        mime_type="application/pdf",
    )
    record = db_session.get(FileRecord, file_id)
    record.filehash = versions.hash_file(original)
    versions.keep_received(db_session, record)
    scan(filed, sheet(), sheet())
    apply_edits(str(filed), PageEdits.turned([180, 0]))
    straight = {"step": "straighten", "by": versions.MACHINE}
    versions.add(db_session, record, filed, [straight])
    second = filed.with_name("new.pdf")
    scan(second, sheet(), sheet())
    apply_edits(str(second), PageEdits.turned([0, 90]))
    record.page_turns, record.page_turns_by = "[0, 90]", "ben"
    versions.add_processed(db_session, record, second)
    os.replace(second, filed)
    db_session.commit()
    return file_id


def _record(db: Session, file_id: int) -> FileRecord:
    db.expire_all()
    return db.get(FileRecord, file_id)


def _use(client, file_id: int, number: int, person: str = "anna", **options):
    with signed_in(client, person, **options), patch("app.api.document_versions.replace_signed_copy.delay") as queue:
        return client.post(f"/api/files/{file_id}/versions/{number}/use"), queue


def test_going_back_adds_a_version_and_removes_none(client, db_session, letter):
    before = [(row.number, row.sha256, row.path) for row in versions.versions_of(db_session, letter)]
    answer, _ = _use(client, letter, 1)
    assert answer.status_code == 200 and answer.json()["message"] is None
    record = _record(db_session, letter)
    rows = versions.versions_of(db_session, letter)
    assert [(row.number, row.sha256, row.path) for row in rows[:3]] == before
    last = rows[3]
    assert (last.kind, last.made_by, last.made_from, last.sha256) == ("edited", "anna", 1, before[1][1])
    assert json.loads(last.steps) == [{"step": "restore", "version": 1, "by": "person"}]
    assert rotations(record.processed_file_path) == [180, 0]
    assert all(Path(row.path).is_file() and versions.hash_file(row.path) == row.sha256 for row in rows)
    # The next run starts from the original again, so it may not turn what the person has just taken back.
    assert record.page_turns is None and record.page_turns_by is None

    assert _use(client, letter, 2)[0].status_code == 200
    record = _record(db_session, letter)
    assert json.loads(record.page_turns) == [0, 90] and record.page_turns_by == "anna"
    rows = versions.versions_of(db_session, letter)
    assert versions.chosen_edits(rows, 4).turns == [0, 90] and versions.chosen_edits(rows, 3) is None


def test_a_later_run_does_not_count_as_a_new_edit(client, db_session, letter, tmp_path):
    """The run repeats the angles that came back with the version."""
    _use(client, letter, 1)
    _use(client, letter, 2)
    record = _record(db_session, letter)
    again = tmp_path / "processed" / "again.pdf"
    scan(again, sheet(), sheet(), sheet())
    versions.add_processed(db_session, record, again)
    db_session.commit()
    assert versions.versions_of(db_session, letter)[-1].kind == "processed"


def test_an_older_file_keeps_its_angles_when_it_is_turned_again(client, db_session, letter):
    """From before versions were kept: the angles are noted before new ones replace them."""
    db_session.execute(versions.DocumentVersion.__table__.delete())
    db_session.commit()
    with signed_in(client, "anna"), patch("app.api.files.process_document.delay") as queue:
        queue.return_value.id = "task"
        with patch("app.api.page_turns.edits_after", return_value=PageEdits.turned([90, 90])):
            assert client.post(f"/api/files/{letter}/page-turns", json={"turns": {"1": 90}}).status_code == 202
    assert json.loads(_record(db_session, letter).page_turns) == [90, 90]
    assert versions.chosen_edits(versions.versions_of(db_session, letter), 1).turns == [0, 90]


def test_readers_see_it_but_cannot_go_back(client, db_session, letter):
    """Ben reads the letter as a member of the Tribe. Zoe is in another Tribe and learns nothing."""
    base = f"/api/files/{letter}/versions"
    with signed_in(client, "ben"):
        found = client.get(base).json()["versions"]
        assert [one["number"] for one in found] == [0, 1, 2] and not any(one["can_use"] for one in found)
        assert found[2]["title"] == "Changed by you"
        assert client.get(f"{base}/0/file").status_code == 200
    assert _use(client, letter, 1, "ben")[0].status_code == 404
    with signed_in(client, "zoe"):
        for path in ("", "/0/file", "/0/pages", "/0/pages/1"):
            assert client.get(base + path).status_code == 404, path
    assert _use(client, letter, 1, "zoe")[0].status_code == 404
    assert len(versions.versions_of(db_session, letter)) == 3
    db_session.add(FileShare(file_id=letter, owner_id="anna", shared_with_user_id="ben", role="editor"))
    db_session.commit()
    assert _use(client, letter, 1, "ben")[0].status_code == 200


def test_the_list_in_plain_words(client, letter):
    with signed_in(client, "anna", language="de"):
        found = client.get(f"/api/files/{letter}/versions").json()["versions"]
    assert [one["name"] for one in found] == ["Original", "Fassung 1", "Fassung 2"]
    assert [one["title"] for one in found] == [
        "So ist es angekommen",
        "Automatisch bearbeitet",
        "Von Ben Sonntag geändert",
    ]
    assert found[1]["automatic"] == ["Seiten gerade gerückt"] and found[2]["changes"] == ["Seite 2 gedreht"]
    assert [one["current"] for one in found] == [False, False, True]
    assert [one["can_use"] for one in found] == [True, True, False]


def test_page_words():
    assert history.page_words([2], "de") == "Seite 2"
    assert history.page_words([4, 3, 8], "de") == "Seiten 3 bis 4, 8"
    assert history.page_words([1, 2, 3], "en") == "Pages 1 to 3"


def test_every_step_has_a_text():
    for name in history._PLAIN_STEPS:
        for locale in ("de", "en"):
            text = history._step_text({"step": name}, locale)
            assert text and "versions." not in text
    assert history._step_text({"step": "turn", "angles": [0, 0]}, "en").startswith("Pages turned back")
    assert history._step_text({"step": "from the future"}, "en") is None


def test_files_and_pages(client, db_session, letter):
    base = f"/api/files/{letter}/versions"
    rows = versions.versions_of(db_session, letter)
    with signed_in(client, "anna"):
        for row in rows:
            answer = client.get(f"{base}/{row.number}/file", params={"download": True})
            assert answer.content == Path(row.path).read_bytes()
            assert answer.headers["content-disposition"].startswith("attachment")
        assert "Version%201" in client.get(f"{base}/1/file").headers["content-disposition"]
        assert client.get(f"{base}/1/pages").json() == {"pages": 2}
        assert client.get(f"{base}/9/file").status_code == 404
        assert client.get(f"{base}/1/pages/0").status_code == 404


def test_an_uploaded_page_is_never_run(client, db_session, letter, tmp_path):
    page = tmp_path / "original" / "in.html"
    page.write_text("<script>alert(1)</script>")
    record = _record(db_session, letter)
    versions.add(db_session, record, page, [])
    db_session.commit()
    with signed_in(client, "anna"):
        answer = client.get(f"/api/files/{letter}/versions/3/file")
    assert answer.headers["content-type"].startswith("text/plain")
    assert answer.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("case", ["gone", "current", "no_pdf", "signed", "damaged", "busy"])
def test_refusals_change_nothing(client, db_session, letter, tmp_path, case):
    number = {"gone": 9, "current": 2}.get(case, 1)
    record = _record(db_session, letter)
    rows = versions.versions_of(db_session, letter)
    if case == "no_pdf":
        photo = tmp_path / "photo.png"
        sheet().save(photo)
        versions.add(db_session, record, photo, [])
        versions.add(db_session, record, record.processed_file_path, [])
        number = 3
    if case == "damaged":
        Path(rows[1].path).write_bytes(b"%PDF-other")
    if case == "busy":
        db_session.add(FileProcessingStep(file_id=letter, step_name="extract_text", status="in_progress"))
    db_session.commit()
    count, content = len(versions.versions_of(db_session, letter)), Path(record.processed_file_path).read_bytes()
    with patch("app.services.document_history.is_signed", return_value=case == "signed"):
        answer, queue = _use(client, letter, number, language="de")
    assert answer.status_code == 409
    assert answer.json()["detail"] == history.translate(f"versions.error_{case}", "de")
    queue.assert_not_called()
    record = _record(db_session, letter)
    assert len(versions.versions_of(db_session, letter)) == count
    assert Path(record.processed_file_path).read_bytes() == content and record.page_turns == "[0, 90]"


@pytest.fixture
def dropbox(db_session, letter) -> int:
    place = UserIntegration(
        owner_id="anna", direction="DESTINATION", integration_type="DROPBOX", name="Dropbox", config="{}"
    )
    db_session.add(place)
    db_session.flush()
    step = f"upload_to_user_integration_{place.id}"
    db_session.add(FileProcessingStep(file_id=letter, step_name=step, status="success"))
    db_session.commit()
    return int(place.id)


def test_the_copy_is_replaced_in_place_also_after_two_quick_changes(client, db_session, letter, dropbox, monkeypatch):
    """The worker comes only after the second change: the destination still holds the file from before the first."""
    there = {"content": Path(_record(db_session, letter).processed_file_path).read_bytes()}

    def replace(itype, config, credentials, *, old, new, **_):
        if there["content"] != Path(old).read_bytes():
            return delivered_copies.CHANGED
        there["content"] = Path(new).read_bytes()
        return delivered_copies.REPLACED

    monkeypatch.setattr(text_layer_backfill, "replace_copy", replace)
    _, queue = _use(client, letter, 1)
    queue.assert_called_once_with(letter, dropbox)
    _use(client, letter, 0)
    assert text_layer_backfill.replace_at_destination(letter, dropbox) == delivered_copies.REPLACED
    record = _record(db_session, letter)
    assert there["content"] == Path(record.processed_file_path).read_bytes()
    assert there["content"] == Path(record.original_file_path).read_bytes()


def test_a_copy_that_was_edited_at_the_destination_is_left_alone(client, db_session, letter, dropbox, monkeypatch):
    monkeypatch.setattr(text_layer_backfill, "replace_copy", lambda *args, **options: delivered_copies.CHANGED)
    _use(client, letter, 1)
    assert text_layer_backfill.replace_at_destination(letter, dropbox) == delivered_copies.CHANGED


def test_a_queue_that_is_down_is_told(client, db_session, letter, dropbox):
    with signed_in(client, "anna"), patch("app.api.document_versions.replace_signed_copy.delay", side_effect=OSError):
        answer = client.post(f"/api/files/{letter}/versions/1/use")
    assert answer.status_code == 200 and "could not be replaced" in answer.json()["message"]


def test_where_the_pages_came_from(client, db_session, letter):
    """Ben may read the letter but not the private stack: he learns the pages, not where the stack lies."""
    stack = make_letter(db_session, "anna", "Stack", "sonntag", is_private=True)
    record = _record(db_session, letter)
    record.split_parent_id = stack
    db_session.add(
        DocumentSource(
            file_id=letter,
            position=0,
            source_file_id=stack,
            sha256="0" * 64,
            pages="[3, 4]",
            turns="[0, 90]",
            created_at=versions.datetime.now(versions.timezone.utc),
        )
    )
    db_session.commit()
    for person, url in (("anna", f"/files/splits?scan={stack}"), ("ben", None)):
        with signed_in(client, person):
            found = client.get(f"/api/files/{letter}/versions").json()
            (source,) = found["sources"]
        assert found["versions"][0]["title"] == "Cut from the scan"
        assert source["turned"] == "Page 4"
        assert source["text"] == "From a scan with several letters. Pages 3 to 4"
        assert source["url"] == url and source["at"]


def test_a_split_scan_shows_what_became_of_every_page(client, db_session, letter):
    """Ben may read the scan and one letter. Of the other letter he learns the pages and nothing else."""
    parts = [{"start_page": 0, "end_page": 2}, {"start_page": 3, "end_page": 3}, {"start_page": 4, "end_page": 5}]
    stored = {"parts": parts, "dropped": [1], "ingest": {"parts": [{"name": f"{n}.pdf"} for n in (1, 2, 3)]}}
    row = DocumentSplitProposal(file_id=letter, status="applied", detector_version=1, page_count=7)
    row.parts = json.dumps(stored)
    db_session.add(row)
    ids = []
    for number, (title, private) in enumerate((("Shared", False), ("Secret", True)), start=1):
        ids.append(make_letter(db_session, "anna", title, "sonntag", is_private=private))
        part = db_session.get(FileRecord, ids[-1])
        part.split_parent_id, part.original_filename = letter, f"{number}.pdf"
    db_session.commit()
    for person, second in (("anna", ("Secret", f"/files/{ids[1]}")), ("ben", (None, None))):
        with signed_in(client, person):
            answer = client.get(f"/api/files/{letter}/versions")
            page = client.get(f"/files/{letter}").text
        made = answer.json()["made"]
        assert [one["pages"] for one in made["letters"]] == ["Pages 1, 3", "Page 4", "Pages 5 to 6"]
        assert [(one["title"], one["url"]) for one in made["letters"]] == [
            ("Shared", f"/files/{ids[0]}"),
            second,
            (None, None),  # deleted for good
        ]
        assert made["unused"] == "Pages 2, 7"
        assert "Pages 2, 7: not used in any letter" in page
        if person == "ben":
            assert "Secret" not in answer.text and f"/files/{ids[1]}" not in page
    with signed_in(client, "zoe"):
        assert client.get(f"/api/files/{letter}/versions").status_code == 404


def test_documents_from_before_show_their_two_files(client, db_session, letter):
    db_session.execute(versions.DocumentVersion.__table__.delete())
    db_session.commit()
    with signed_in(client, "anna"):
        found = client.get(f"/api/files/{letter}/versions").json()["versions"]
        assert [one["name"] for one in found] == ["Original", "Present version"]
        for one in found:
            assert client.get(one["open_url"]).status_code == client.get(one["download_url"]).status_code == 200


@needs_poppler
@pytest.mark.parametrize("interface", ["next", "classic"])
@pytest.mark.parametrize("width", [390, 1280])
def test_in_the_browser(client, browser, db_session, letter, interface, width):
    """With the keyboard: open the section, compare, go back in two steps. Nothing is wider than the screen."""
    with signed_in(client, "anna", interface=interface), live_app(client) as address:
        page = browser.new_context(viewport={"width": width, "height": 800}).new_page()
        problems = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(f"{address}/files/{letter}")
        page.wait_for_load_state("networkidle")
        section = page.locator("#versions")
        section.locator("summary").focus()
        page.keyboard.press("Enter")
        assert "Page 2 turned" in section.inner_text()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        page.get_by_role("button", name="Compare two versions").focus()
        page.keyboard.press("Enter")
        dialog = page.locator("#versions-dialog")
        dialog.get_by_text("Page 1 of 2").wait_for()
        page.keyboard.press("ArrowRight")
        dialog.get_by_text("Page 2 of 2").wait_for()
        page.wait_for_function(
            "[...document.querySelectorAll('.versions-paper img')].filter(one => one.naturalWidth).length === 2"
        )
        left, right = (one.bounding_box() for one in dialog.locator("[data-side]").all())
        assert (left["y"] < right["y"]) is (width < 700)
        assert page.evaluate("document.querySelector('#versions-dialog').scrollWidth <= innerWidth")
        page.keyboard.press("Escape")

        section.get_by_role("button", name="Use this version again: Version 1").focus()
        page.keyboard.press("Enter")
        ask = page.locator("#versions-use")
        assert "Use again: Version 1" in ask.inner_text()
        with patch("app.api.document_versions.replace_signed_copy.delay"):
            with page.expect_navigation():
                ask.get_by_role("button", name="Use this version again").press("Enter")
        page.wait_for_load_state("networkidle")
        assert problems == []
    assert versions.versions_of(db_session, letter)[-1].made_from == 1
