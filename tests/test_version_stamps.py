"""Time stamps for edited versions (#2084). The local authority of test_arrival_stamp.py answers."""

import hashlib
import io
import json
import subprocess
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models import ArrivalStamp, DocumentSource, DocumentVersion, FileRecord, VersionStamp
from app.tasks.arrival_stamp import stamp_new_originals
from app.utils import arrival_stamp, version_stamp
from app.utils import document_versions as versions
from app.utils.trash import delete_permanently, with_trashed
from app.utils.tribe_scope import ensure_document_scope
from tests.next_pages import make_tribe, signed_in
from tests.test_arrival_stamp import Turns, _document, authority, env  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.requires_db]

TURN = {"step": "turn", "angles": [90], "by": versions.PERSON}
TEXT = {"step": "text", "by": versions.MACHINE}


@pytest.fixture(autouse=True)
def _nothing_damaged(monkeypatch):
    monkeypatch.setattr(version_stamp, "_damaged", set())


def _received(env: SimpleNamespace, number: int, **values: object) -> FileRecord:  # noqa: F811
    path = _document(env, number, **values)
    record = env.db.get(FileRecord, number)
    record.filehash = versions.hash_file(str(path))
    versions.keep_received(env.db, record)
    env.db.commit()
    return record


def _add(env: SimpleNamespace, record: FileRecord, text: str, *steps: dict, edited: bool = True) -> DocumentVersion:  # noqa: F811
    path = env.folder / "new.pdf"
    path.unlink(missing_ok=True)  # the kept version is a hard link to it
    path.write_text(text)
    row = versions.add(env.db, record, path, list(steps) or [TURN], edited=edited, made_by="alice" if edited else None)
    env.db.commit()
    assert row is not None
    return row


def _stamped(env: SimpleNamespace, file_id: int = 1) -> dict[int, VersionStamp]:  # noqa: F811
    env.db.expire_all()
    return version_stamp.stamps_of(env.db, file_id)


def _rewrite(env: SimpleNamespace, row: DocumentVersion, **values: object) -> None:  # noqa: F811
    """Change a row behind the back of the application, which never does that."""
    table = DocumentVersion.__table__
    env.db.execute(table.update().where(table.c.id == row.id).values(**values))
    env.db.commit()
    env.db.expire_all()


def test_an_edit_is_sealed_again_and_the_original_keeps_its_stamp(env, client, tmp_path):  # noqa: F811
    record = _received(env, 1)
    stamp_new_originals()
    before = env.db.query(ArrivalStamp).one()
    first = (before.token, before.stamped_at)
    row = _add(env, record, "turned")
    env.authority.requests.clear()
    assert stamp_new_originals()["stamped"] == 1
    assert stamp_new_originals()["stamped"] == 0  # one version, one stamp
    stamps = _stamped(env)
    assert set(stamps) == {1}
    after = env.db.query(ArrivalStamp).one()
    assert (after.token, after.stamped_at) == first

    # Only the checksum of the record leaves the server.
    (sent,) = env.authority.requests
    assert hashlib.sha256(stamps[1].record.encode()).digest() in sent and len(sent) < 100
    told = json.loads(stamps[1].record)
    received = hashlib.sha256(b"letter 1").hexdigest()
    assert told["sha256"] == row.sha256 == hashlib.sha256(b"turned").hexdigest()
    assert told["made_from"] == {"version": 0, "sha256": received} and told["received_sha256"] == received
    assert told["received_stamp"]["sha256"] == received
    assert told["received_stamp"]["token_sha256"] == hashlib.sha256(first[0]).hexdigest()
    assert told["steps"] == [TURN]
    assert "alice" not in stamps[1].record and "Vertrag" not in stamps[1].record

    answer = client.get("/api/files/1/versions/1/proof")
    assert answer.status_code == 200 and answer.headers["cache-control"] == "private, no-store"
    with zipfile.ZipFile(io.BytesIO(answer.content)) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    assert not list((env.folder / "tmp").iterdir())
    (name,) = set(parts) - {"record.json", "record.json.tst"}
    assert parts[name] == b"turned" and "/" not in name
    original = client.get("/api/files/1/download?version=stamped")
    with zipfile.ZipFile(io.BytesIO(original.content)) as package:
        old = {one: package.read(one) for one in package.namelist() if one != "mimetype"}
    (tmp_path / "ca").write_bytes(env.authority.pem)

    def verified(data: bytes, token: bytes) -> bool:
        (tmp_path / "doc").write_bytes(data)
        (tmp_path / "tst").write_bytes(token)
        command = "openssl ts -verify -data doc -in tst -token_in -CAfile ca".split()
        return subprocess.run(command, check=False, cwd=tmp_path, capture_output=True).returncode == 0  # noqa: S603

    assert verified(parts["record.json"], parts["record.json.tst"])
    assert not verified(parts["record.json"].replace(b"90", b"80"), parts["record.json.tst"])
    token = old.pop("META-INF/timestamp.tst")
    assert verified(next(iter(old.values())), token)


@pytest.mark.parametrize("change", ["file", "steps", "basis", "record", "gone"])
def test_whatever_is_changed_the_proof_is_refused(env, client, change):  # noqa: F811
    record = _received(env, 1)
    row = _add(env, record, "turned")
    assert stamp_new_originals()["stamped"] == 2
    url = "/api/files/1/versions/1/proof"
    assert client.get(url).status_code == 200
    if change == "file":
        Path(row.path).write_text("turneD")
    elif change == "gone":
        Path(row.path).unlink()
    elif change == "steps":
        _rewrite(env, row, steps=json.dumps([{**TURN, "angles": [180]}]))
    elif change == "basis":
        _rewrite(env, row, made_from=None)
    else:
        stamp = _stamped(env)[1]
        stamp.record = stamp.record.replace('"version": 1', '"version": 2')
        env.db.commit()
    assert client.get(url).status_code == 404
    assert not list((env.folder / "tmp").iterdir())


def test_without_an_answer_the_version_is_there_marked_and_stamped_later(env, client):  # noqa: F811
    record = _received(env, 1)
    stamp_new_originals()
    env.authority.mode = "down"
    row = _add(env, record, "turned")
    assert stamp_new_originals()["failed"] == 1
    entry = client.get("/api/files/1/versions").json()["versions"][1]
    assert entry["open_url"] and entry["stamp_waits"] and not entry["stamps"]
    assert "Not stamped yet" in client.get("/files/1").text
    # A long outage does not matter for what a person changed, and it is noticed.
    _rewrite(env, row, created_at=datetime.now(UTC) - timedelta(days=9))
    assert arrival_stamp.overdue()
    env.authority.mode = "good"
    assert stamp_new_originals()["stamped"] == 1
    assert not arrival_stamp.overdue()
    entry = client.get("/api/files/1/versions").json()["versions"][1]
    assert not entry["stamp_waits"]
    # The time is that of the stamp, not that of the change.
    assert entry["stamps"][0]["at"].startswith("2026-12-29T21:22:23")
    assert entry["stamps"][0]["url"] == "/api/files/1/versions/1/proof"
    page = client.get("/files/1").text
    assert "Not stamped yet" not in page and "/api/files/1/versions/1/proof" in page


def test_the_machine_gets_a_stamp_only_for_a_later_run_that_changed_the_file(env, monkeypatch):  # noqa: F811
    record = _received(env, 1)
    _add(env, record, "first run", TEXT, edited=False)
    stamp_new_originals()
    assert not _stamped(env)
    assert versions.add(env.db, record, env.folder / "new.pdf", [TEXT]) is None  # the same bytes: no version at all
    _add(env, record, "second run", TEXT, edited=False)
    old = _received(env, 2)
    _add(env, old, "noted", versions.UNRECORDED, edited=False)
    _add(env, old, "noted again", versions.UNRECORDED, edited=False)
    result = stamp_new_originals()
    assert (result["stamped"], result["archive"]) == (1, 1)  # the original of document 2, and the second run
    assert set(_stamped(env)) == {2} and not _stamped(env, 2)
    # It stands back for everything new, like the archive.
    _add(env, record, "third run", TEXT, edited=False)
    turns = Turns(monkeypatch)
    turns.set("arrival-stamp:waits:copy", "1", px=1)
    stamp_new_originals()
    assert set(_stamped(env)) == {2}
    turns.pass_time()
    stamp_new_originals()
    assert set(_stamped(env)) == {2, 3}


def test_a_letter_names_the_stamp_of_its_stack(env, client, monkeypatch):  # noqa: F811
    stack = _received(env, 1)
    letter = _received(env, 2, split_parent_id=1)
    env.db.add(
        DocumentSource(
            file_id=2,
            position=0,
            source_file_id=1,
            source_version=0,
            sha256=stack.filehash,
            pages="[2, 3]",
            turns="[0, 90]",
            created_at=datetime.now(UTC),
        )
    )
    env.db.commit()
    assert letter.id == 2
    turns = Turns(monkeypatch)
    for _ in range(3):  # one request at a time: the letter, the stack, and only then where the letter came from
        assert stamp_new_originals()["stamped"] == 1
        turns.pass_time()
    assert not _stamped(env, 1)
    (source,) = json.loads(_stamped(env, 2)[0].record)["sources"]
    arrival = env.db.query(ArrivalStamp).filter_by(file_id=1).one()
    assert (source["pages"], source["sha256"], source["turns"]) == ([2, 3], stack.filehash, [0, 90])
    assert source["received_stamp"]["token_sha256"] == hashlib.sha256(arrival.token).hexdigest()
    answer = client.get("/api/files/2/versions").json()
    assert [one["label"] for one in answer["versions"][0]["stamps"]] == [
        "Time stamp",
        "Time stamp on where it came from",
    ]
    assert answer["sources"][0]["stamped_at"].startswith("2026-12-29T21:22:23")
    assert client.get("/api/files/2/versions/0/proof").status_code == 200
    env.db.query(DocumentSource).update({"turns": None})
    env.db.commit()
    assert client.get("/api/files/2/versions/0/proof").status_code == 404
    env.db.query(DocumentSource).update({"turns": "[0, 90]"})
    env.db.commit()
    # The stack goes for good: the letter still proves which one it was.
    versions.forget_sources(env.db, [1])
    env.db.commit()
    assert client.get("/api/files/2/versions/0/proof").status_code == 200


def test_a_damaged_file_is_never_stamped_and_does_not_stop_the_others(env, caplog):  # noqa: F811
    record = _received(env, 1)
    _add(env, record, "one")
    row = _add(env, record, "two")
    Path(row.path).write_text("changed on the disk")
    assert stamp_new_originals() == {"stamped": 2, "archive": 0, "failed": 0, "missing": 1}
    assert stamp_new_originals()["missing"] == 0
    assert set(_stamped(env)) == {1}
    assert caplog.text.count("no longer the file that was noted") == 1


def test_off_means_no_request_and_no_mark(env, client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "arrival_stamp_enabled", False)
    _add(env, _received(env, 1), "turned")
    stamp_new_originals()
    assert not env.authority.requests
    assert not client.get("/api/files/1/versions").json()["versions"][1]["stamp_waits"]


def test_the_issuer_is_looked_up(env, monkeypatch):  # noqa: F811
    _add(env, _received(env, 1), "turned")
    stamp_new_originals()
    monkeypatch.setattr(arrival_stamp, "_registry", lambda _country: object())
    monkeypatch.setattr(arrival_stamp, "_is_qualified", lambda *_args: True)
    assert arrival_stamp.look_up_issuers() == 2
    assert _stamped(env)[1].issuer_state == "qualified"


@pytest.mark.security
def test_other_people_do_not_get_the_proof(env, client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(env.db, "sonntag", {"alice": "Alice", "ben": "Ben"}, admin="alice")
    make_tribe(env.db, "other", {"zoe": "Zoe"}, admin="zoe")
    tenant, _ = ensure_document_scope(env.db, "alice")
    record = _received(env, 1, tenant_id=tenant, tribe_id="sonntag", is_private=True)
    _add(env, record, "turned")
    stamp_new_originals()
    url = "/api/files/1/versions/1/proof"
    with signed_in(client, "alice"):
        assert client.get(url).status_code == 200
    for other in ("ben", "zoe"):
        with signed_in(client, other):
            assert client.get(url).status_code == 404


def test_the_stamps_go_with_the_document(env):  # noqa: F811
    record = _received(env, 1)
    _add(env, record, "turned")
    record.deleted_at = datetime.now(UTC)
    env.db.commit()
    stamp_new_originals()
    assert set(_stamped(env)) == {1}
    assert delete_permanently(env.db, with_trashed(env.db.query(FileRecord)).all()) == [1]
    assert not _stamped(env)
