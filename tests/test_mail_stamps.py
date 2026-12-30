"""The received mail as the origin of its documents, with a time stamp of its own (#2086)."""

import hashlib
import io
import subprocess
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models import FileRecord, InboundMail, InboundMailFile, MailStamp
from app.services import inbound_mail
from app.tasks.arrival_stamp import stamp_new_originals
from app.utils import arrival_stamp
from app.utils.trash import delete_permanently
from app.utils.tribe_scope import ensure_document_scope
from tests.next_pages import make_tribe, signed_in
from tests.test_arrival_stamp import NOW, Turns, _document, authority, env  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.requires_db]
RAW = b"Subject: Rechnung\r\n\r\nSecret words"


def _mail(env: SimpleNamespace, number: int, *files: int, age: timedelta = timedelta(minutes=2)) -> Path:  # noqa: F811
    path = inbound_mail._store(RAW + str(number).encode())
    env.db.add(
        InboundMail(
            id=number,
            owner_id="alice",
            provider="raw",
            message_key=str(number),
            sender="shop@example.org",
            subject="Rechnung",
            raw_path=str(path),
            state="done",
            received_at=datetime.now(UTC) - age,
        )
    )
    env.db.flush()
    for file_id in files:
        env.db.add(InboundMailFile(mail_id=number, file_id=file_id))
    env.db.commit()
    return path


def _stamped(env: SimpleNamespace) -> dict[int, MailStamp]:  # noqa: F811
    env.db.expire_all()
    return {row.mail_id: row for row in env.db.query(MailStamp)}


def test_a_mail_with_documents_is_stamped_once_and_stays_as_it_is(env, monkeypatch):  # noqa: F811
    _document(env, 1)
    path = _mail(env, 1, 1)
    _mail(env, 2)  # brought nothing
    _mail(env, 3, 1, age=timedelta(days=30))
    assert stamp_new_originals()["stamped"] == 2  # the document and its mail
    assert not any(stamp_new_originals().values())
    (stamp,) = _stamped(env).values()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert (stamp.mail_id, stamp.sha256, stamp.issuer_state) == (1, digest, "pending")
    assert path.read_bytes() == RAW + b"1"
    assert not any(b"Secret" in sent for sent in env.authority.requests)

    # Older mails wait for the switch of the archive.
    Turns(monkeypatch)
    monkeypatch.setattr(settings, "arrival_stamp_archive_enabled", True)
    assert stamp_new_originals()["archive"] == 1
    assert set(_stamped(env)) == {1, 3}


def test_originals_come_before_mails(env, monkeypatch):  # noqa: F811
    _document(env, 1)
    _mail(env, 1, 1)
    turns = Turns(monkeypatch)
    stamp_new_originals()
    assert not _stamped(env)
    turns.pass_time()
    stamp_new_originals()
    assert set(_stamped(env)) == {1}


def test_a_service_that_is_down_is_noticed(env):  # noqa: F811
    _document(env, 1)
    stamp_new_originals()
    _mail(env, 1, 1, age=timedelta(hours=7))
    env.authority.mode = "down"
    assert stamp_new_originals()["failed"] == 1
    assert not _stamped(env) and arrival_stamp.overdue()
    env.authority.mode = "good"
    stamp_new_originals()
    assert _stamped(env) and not arrival_stamp.overdue()


def test_the_issuer_is_looked_up(env, monkeypatch):  # noqa: F811
    _document(env, 1)
    _mail(env, 1, 1)
    stamp_new_originals()
    monkeypatch.setattr(arrival_stamp, "_registry", lambda _country: object())
    monkeypatch.setattr(arrival_stamp, "_is_qualified", lambda *_args: True)
    assert arrival_stamp.look_up_issuers() == 2
    assert _stamped(env)[1].issuer_state == "qualified"


def test_the_mail_is_named_only_for_who_may_read_it(env, client, monkeypatch, tmp_path):  # noqa: F811
    """Ben may read one letter of the mail. That it came with a mail, and with which, is not his business."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(env.db, "house", {"alice": "Alice", "ben": "Ben"}, admin="alice")
    make_tribe(env.db, "other", {"zoe": "Zoe"}, admin="zoe")
    tenant, _ = ensure_document_scope(env.db, "alice")
    _document(env, 1, tenant_id=tenant, tribe_id="house")
    _document(env, 2, tenant_id=tenant, tribe_id="house", is_private=True)
    path = _mail(env, 1, 1, 2)
    stamp_new_originals()
    with signed_in(client, "alice", language="de"):
        (source,) = client.get("/api/files/1/versions").json()["sources"]
        assert source["text"] == "Kam mit der Mail „Rechnung“ von shop@example.org."
        assert client.get(source["url"]).content == path.read_bytes()
        assert datetime.fromisoformat(source["stamped_at"]).replace(tzinfo=UTC) == NOW
        package = client.get(source["proof_url"])
        assert "Mail mit Zeitstempel herunterladen" in client.get("/files/1").text
    assert package.status_code == 200
    with zipfile.ZipFile(io.BytesIO(package.content)) as content:
        assert content.read("mail-1.eml") == path.read_bytes()
        (tmp_path / "tst").write_bytes(content.read("META-INF/timestamp.tst"))
    (tmp_path / "ca").write_bytes(env.authority.pem)
    command = ["openssl", "ts", "-verify", "-data", str(path), "-in", "tst", "-token_in", "-CAfile", "ca"]
    assert subprocess.run(command, check=False, cwd=tmp_path, capture_output=True).returncode == 0  # noqa: S603

    for person, status in (("ben", 200), ("zoe", 404)):
        with signed_in(client, person):
            answer = client.get("/api/files/1/versions")
            assert answer.status_code == status and "Rechnung" not in answer.text and "shop@" not in answer.text
            assert not answer.json().get("sources")
            assert "shop@" not in client.get("/files/1").text
            assert client.get("/api/files/1/mail?stamped=true").status_code == 404

    path.write_bytes(b"changed")
    with signed_in(client, "alice"):
        assert client.get("/api/files/1/mail?stamped=true").status_code == 404
    assert not list((env.folder / "tmp").iterdir())


def test_the_stamp_goes_with_the_mail(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr("app.utils.meilisearch_client.delete_document", lambda file_id: True)
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_property_index", lambda *args: None)
    monkeypatch.setattr(settings, "vector_index_enabled", False)
    _document(env, 1)
    _document(env, 2)
    path = _mail(env, 1, 1, 2)
    stamp_new_originals()
    delete_permanently(env.db, [env.db.get(FileRecord, 1)])
    assert set(_stamped(env)) == {1} and path.exists()  # still the proof for the other one
    delete_permanently(env.db, [env.db.get(FileRecord, 2)])
    assert not _stamped(env) and not path.exists()
