"""The package that proves a document without DocuElevate (#2089). The local authority of test_arrival_stamp.py answers."""

import hashlib
import io
import json
import re
import shlex
import shutil
import subprocess
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from app.config import settings
from app.models import ArrivalStamp, DocumentSource, FileRecord, VersionStamp
from app.tasks.arrival_stamp import stamp_new_originals
from app.utils import document_versions as versions
from app.utils import version_stamp
from app.utils.i18n import translate
from app.utils.tribe_scope import ensure_document_scope
from tests.next_pages import make_tribe, signed_in
from tests.test_arrival_stamp import authority, env  # noqa: F401
from tests.test_version_stamps import TEXT, _add, _received, _rewrite

pytestmark = [pytest.mark.integration, pytest.mark.requires_db]
URL = "/api/files/{}/versions/proof"


@pytest.fixture(autouse=True)
def _nothing_damaged(monkeypatch):
    monkeypatch.setattr(version_stamp, "_damaged", set())


def _parts(client, file_id: int = 1, **options: str) -> dict[str, bytes]:
    answer = client.get(URL.format(file_id), params=options)
    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "private, no-store"
    with zipfile.ZipFile(io.BytesIO(answer.content)) as package:
        assert package.testzip() is None
        return {name: package.read(name) for name in package.namelist()}


def _files(parts: dict[str, bytes]) -> set[str]:
    return {name for name in parts if name.startswith("files/")}


def _page(parts: dict[str, bytes]) -> str:
    text = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(parts["proof.pdf"])).pages)
    return re.sub(r"\s+", " ", text)


def _unpack(parts: dict[str, bytes], folder: Path) -> Path:
    for name, data in parts.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    return folder


def _run(command: str, folder: Path) -> subprocess.CompletedProcess:
    words = shlex.split(command, comments=True)
    return subprocess.run(words, check=False, cwd=folder, capture_output=True, text=True)  # noqa: S603


def _cut(env: SimpleNamespace) -> tuple[FileRecord, FileRecord]:  # noqa: F811
    """A stack of alice and the letter that was cut from it."""
    stack = _received(env, 1)
    letter = _received(env, 2, split_parent_id=1)
    source = DocumentSource(file_id=2, position=0, source_file_id=1, source_version=0, sha256=stack.filehash)
    source.pages, source.created_at = "[2, 3]", datetime.now(UTC)
    env.db.add(source)
    env.db.commit()
    return stack, letter


def test_the_written_commands_confirm_every_stamp(env, client, tmp_path):  # noqa: F811
    if shutil.which("openssl") is None or shutil.which("sha256sum") is None:
        pytest.skip("openssl or sha256sum is not installed")
    record = _received(env, 1)
    _add(env, record, "first run", TEXT, edited=False)
    _add(env, record, "turned")
    stamp_new_originals()
    folder = _unpack(_parts(client), tmp_path / "package")
    lines = (folder / "check.txt").read_text().splitlines()
    checks = [line for line in lines if line.startswith("openssl ts -verify")]
    assert len(checks) == 2
    for command in checks:
        done = _run(command, folder)
        assert done.returncode == 0 and "Verification: OK" in done.stdout + done.stderr, done.stderr
    for command in (line for line in lines if line.startswith("openssl ts -reply")):
        assert "Dec 29 21:22:23 2026 GMT" in _run(command, folder).stdout
    (digest,) = [line for line in lines if line.startswith("openssl dgst")]
    noted = json.loads((folder / "stamps/version-2.json").read_text())["sha256"]
    assert noted in _run(digest, folder).stdout
    sums = next(line for line in lines if line.startswith("sha256sum"))
    assert _run(sums, folder).returncode == 0
    listed = {line.split("  ")[1] for line in (folder / "SHA256SUMS").read_text().splitlines()}
    assert listed == {str(one.relative_to(folder)) for one in folder.rglob("*") if one.is_file()} - {"SHA256SUMS"}

    # And they notice a change.
    (folder / "files/received.pdf").write_bytes(b"letter 2")
    assert _run(checks[0], folder).returncode != 0 and _run(sums, folder).returncode != 0


def test_what_is_inside_and_what_the_page_says(env, client):  # noqa: F811
    record = _received(env, 1)
    _add(env, record, "first run", TEXT, edited=False)
    _add(env, record, "turned")
    stamp_new_originals()
    parts = _parts(client)
    assert _files(parts) == {"files/received.pdf", "files/version-2.pdf"}
    assert (parts["files/received.pdf"], parts["files/version-2.pdf"]) == (b"letter 1", b"turned")
    told = json.loads(parts["versions.json"])
    assert [one["file"] is None for one in told["versions"]] == [False, True, False]
    assert told["versions"][1]["sha256"] == hashlib.sha256(b"first run").hexdigest()
    assert "alice" not in parts["versions.json"].decode()
    page = _page(parts)
    assert "by you" not in page  # somebody else reads it
    for text in ("Page 1 turned", "2026-12-29 21:22:23 UTC", "Test Authority", "who wrote", "matches the paper"):
        assert text.lower() in page.lower(), text
    assert "files/version-1.pdf" in _files(_parts(client, every="true"))
    assert not list((env.folder / "tmp").iterdir())

    # A version that still waits is there, and the page says that it has no stamp.
    _add(env, record, "turned again")
    parts = _parts(client)
    assert "files/version-3.pdf" in parts and "no time stamp of its own" in _page(parts)


def test_the_limits_are_told_in_german_too(env, client):  # noqa: F811
    _received(env, 1)
    stamp_new_originals()
    with signed_in(client, "alice", language="de"):
        page = _page(_parts(client))
    for name in ("proves_bytes", "not_author", "not_paper", "not_arrival"):
        assert translate(f"proof.{name}", "de") != translate(f"proof.{name}", "en")
        assert translate(f"proof.{name}", "de") in page
    for word in ("gerichtsfest", "rechtssicher"):
        assert word not in page.lower()


@pytest.mark.parametrize("change", ["original", "version", "steps", "stamp", "gone"])
def test_what_was_changed_is_named_and_not_handed_out(env, client, change):  # noqa: F811
    record = _received(env, 1)
    row = _add(env, record, "turned")
    stamp_new_originals()
    _parts(client)
    called = "Version 1"
    if change == "original":
        Path(record.original_file_path).write_bytes(b"letter 9")
        called = "Original"
    elif change == "version":
        Path(row.path).write_text("turneD")
    elif change == "gone":
        Path(row.path).unlink()
    elif change == "steps":
        _rewrite(env, row, steps="[]")
    else:
        stamp = env.db.query(ArrivalStamp).one()
        stamp.token = env.db.query(VersionStamp).one().token
        env.db.commit()
        called = "Original"
    answer = client.get(URL.format(1))
    assert answer.status_code == 409 and called in answer.json()["detail"]
    assert not list((env.folder / "tmp").iterdir())


def test_the_stack_only_when_asked_for(env, client, tmp_path):  # noqa: F811
    stack, _ = _cut(env)
    stamp_new_originals()
    parts = _parts(client, 2)
    assert _files(parts) == {"files/received.pdf"} and b"letter 1" not in parts.values()
    (origin,) = json.loads(parts["versions.json"])["sources"]
    assert (origin["sha256"], origin["pages"], origin["files"]) == (stack.filehash, [2, 3], [])
    assert "Pages 2 to 3" in _page(parts)
    if shutil.which("openssl"):  # the stamp of the scan can be checked without the scan
        folder = _unpack(parts, tmp_path / "package")
        (command,) = [one for one in parts["check.txt"].decode().splitlines() if f"-digest {stack.filehash}" in one]
        assert _run(command, folder).returncode == 0
    assert _parts(client, 2, sources="true")["files/source-1.pdf"] == b"letter 1"

    Path(stack.original_file_path).write_bytes(b"other")
    _parts(client, 2)
    assert client.get(URL.format(2), params={"sources": "true"}).status_code == 409


@pytest.mark.security
def test_nobody_gets_pages_that_are_not_theirs(env, client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(env.db, "home", {"alice": "Alice", "ben": "Ben"})
    make_tribe(env.db, "other", {"zoe": "Zoe"})
    stack, letter = _cut(env)
    tenant, _ = ensure_document_scope(env.db, "alice")
    letter.tenant_id, letter.tribe_id = tenant, "home"
    stack.tenant_id, stack.tribe_id, stack.is_private = tenant, "home", True
    env.db.commit()
    stamp_new_originals()
    with signed_in(client, "zoe"):
        assert client.get(URL.format(2)).status_code == 404
    with signed_in(client, "ben"):
        assert client.get(URL.format(1)).status_code == 404
        assert _files(_parts(client, 2, sources="true")) == {"files/received.pdf"}
        assert 'name="sources"' not in client.get("/files/2").text
    with signed_in(client, "alice"):
        assert "files/source-1.pdf" in _parts(client, 2, sources="true")
        assert 'name="sources"' in client.get("/files/2").text

    # A deleted stack that stays as proof is for its owner only, one that lies in the trash for nobody.
    stack.is_private = False
    stack.deleted_at = datetime.now(UTC)
    env.db.commit()
    with signed_in(client, "alice"):
        assert _files(_parts(client, 2, sources="true")) == {"files/received.pdf"}
    stack.kept_as_proof_at = datetime.now(UTC)
    env.db.commit()
    with signed_in(client, "alice"):
        assert "files/source-1.pdf" in _parts(client, 2, sources="true")
    with signed_in(client, "ben"):
        assert _files(_parts(client, 2, sources="true")) == {"files/received.pdf"}


def test_without_a_stamp_there_is_no_proof(env, client):  # noqa: F811
    _received(env, 1)
    assert client.get(URL.format(1)).status_code == 404
    assert "data-versions-proof" not in client.get("/files/1").text
    stamp_new_originals()
    assert "data-versions-proof" in client.get("/files/1").text


def test_a_document_from_before_versions_were_kept(env, client):  # noqa: F811
    record = _received(env, 1)
    stamp_new_originals()
    env.db.execute(versions.DocumentVersion.__table__.delete())
    present = env.folder / "present.pdf"
    present.write_bytes(b"present")
    record.processed_file_path = str(present)
    env.db.commit()
    assert _files(_parts(client)) == {"files/received.pdf", "files/present.pdf"}
    Path(record.original_file_path).write_bytes(b"other")
    assert client.get(URL.format(1)).status_code == 409


def test_in_the_browser(env, client):  # noqa: F811
    """A click saves the package, and a refusal is a sentence on the page."""
    pytest.importorskip("playwright.sync_api")
    from tests.browser import launch_browser
    from tests.next_pages import open_page

    _received(env, 1)
    _add(env, env.db.get(FileRecord, 1), "turned")
    stamp_new_originals()
    html = client.get("/files/1").text
    refused = [True]

    def answer(route) -> bool:
        if "/versions/proof" not in route.request.url:
            return False
        if refused[0]:
            route.fulfill(status=409, json={"detail": "Something has changed: Original."})
        else:
            headers = {"Content-Disposition": "attachment; filename*=utf-8''Vertr%C3%A4ge%20%28Proof%29.zip"}
            route.fulfill(status=200, body=b"PK", headers=headers)
        return True

    with launch_browser() as browser:
        page = open_page(browser, html, answer, path="/files/1")
        page.locator("#versions summary").click()
        page.locator("[data-versions-proof] button").click()
        page.get_by_text("Something has changed: Original.").wait_for()
        refused[0] = False
        with page.expect_download() as download:
            page.locator("[data-versions-proof] button").click()
        assert download.value.suggested_filename == "Verträge (Proof).zip"
