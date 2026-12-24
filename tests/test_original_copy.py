"""External copies of new originals (#1829). The storage is a dictionary; nothing leaves the test."""

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from click.testing import CliRunner
from sqlalchemy.orm import Session, sessionmaker

from app import database
from app.cli import cli
from app.config import Settings, settings
from app.models import FileRecord, OriginalCopy
from app.tasks.original_copy import copy_new_originals
from app.utils import original_copy
from app.utils.data_processors import list_data_processors


class Storage:
    """Stands in for the S3 client."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.uploads = 0
        self.fail_with: str | None = None

    def _check(self) -> None:
        if self.fail_with:
            raise ClientError({"Error": {"Code": self.fail_with, "Message": "secret detail"}}, "PutObject")

    def upload_file(self, name: str, bucket: str, key: str) -> None:
        self._check()
        self.uploads += 1
        self.objects[bucket, key] = Path(name).read_bytes()

    def delete_object(self, *, Bucket: str, Key: str) -> None:  # noqa: N803
        self._check()
        self.objects.pop((Bucket, Key), None)

    def download_file(self, bucket: str, key: str, name: str) -> None:
        self._check()
        Path(name).write_bytes(self.objects[bucket, key])

    @property
    def keys(self) -> set[str]:
        return {key for _bucket, key in self.objects}


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_session: Session) -> SimpleNamespace:
    """A work directory, a database and the switch on."""
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    storage = Storage()
    monkeypatch.setattr(original_copy.boto3, "client", lambda *_args, **_kwargs: storage)
    values = {
        "workdir": str(tmp_path),
        "original_copy_destination": "s3",
        "original_copy_folder": "copies",
        "s3_bucket_name": "bucket",
        "aws_access_key_id": "id",
        "aws_secret_access_key": "key",
    }
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)
    (tmp_path / "original").mkdir()
    return SimpleNamespace(db=db_session, folder=tmp_path, storage=storage)


def _document(env: SimpleNamespace, number: int, *, age: timedelta = timedelta(minutes=2), **values: object) -> Path:
    path = env.folder / "original" / f"{number}.pdf"
    path.write_bytes(f"letter {number}".encode())
    columns = {
        "id": number,
        "owner_id": "alice",
        "filehash": str(number),
        "local_filename": str(path),
        "original_file_path": str(path),
        "file_size": 8,
        "created_at": datetime.now(UTC) - age,
    }
    env.db.add(FileRecord(**{**columns, **values}))
    env.db.commit()
    return path


def _copies(env: SimpleNamespace) -> dict[int, OriginalCopy]:
    env.db.expire_all()
    return {row.document_id: row for row in env.db.query(OriginalCopy)}


@pytest.mark.unit
def test_off_by_default() -> None:
    assert Settings.model_fields["original_copy_destination"].default == ""


@pytest.mark.unit
def test_nothing_is_copied_while_off(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "original_copy_destination", "")
    _document(env, 1)
    assert not any(copy_new_originals().values())
    assert not env.storage.objects


@pytest.mark.unit
def test_new_originals_are_copied_once(env: SimpleNamespace) -> None:
    _document(env, 1)
    _document(env, 2, age=timedelta(days=30))  # in the regular file backup for a long time
    _document(env, 3, original_file_path=None)
    assert copy_new_originals()["copied"] == 1
    assert copy_new_originals()["copied"] == 0
    assert env.storage.objects == {("bucket", "copies/original/1.pdf"): b"letter 1"}
    assert _copies(env)[1].size_bytes == 8


@pytest.mark.unit
def test_document_in_the_trash_keeps_its_copy_until_it_is_deleted_for_good(env: SimpleNamespace) -> None:
    _document(env, 1)
    _document(env, 2, deleted_at=datetime.now(UTC))
    assert copy_new_originals()["copied"] == 2
    env.db.get(FileRecord, 1).deleted_at = datetime.now(UTC)
    env.db.commit()
    assert copy_new_originals()["removed"] == 0

    env.db.execute(FileRecord.__table__.delete().where(FileRecord.__table__.c.id == 1))
    env.db.commit()
    assert copy_new_originals()["removed"] == 1
    assert env.storage.keys == {"copies/original/2.pdf"}
    assert set(_copies(env)) == {2}


@pytest.mark.unit
def test_copies_of_deleted_documents_go_even_after_switching_off(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _document(env, 1)
    copy_new_originals()
    monkeypatch.setattr(settings, "original_copy_destination", "")
    env.db.execute(FileRecord.__table__.delete())
    env.db.commit()
    assert copy_new_originals()["removed"] == 1
    assert not env.storage.objects


@pytest.mark.unit
def test_failed_removal_is_tried_again(env: SimpleNamespace) -> None:
    _document(env, 1)
    copy_new_originals()
    env.db.execute(FileRecord.__table__.delete())
    env.db.commit()
    env.storage.fail_with = "SlowDown"
    assert copy_new_originals()["removed"] == 0
    assert set(_copies(env)) == {1}
    env.storage.fail_with = None
    assert copy_new_originals()["removed"] == 1


@pytest.mark.unit
def test_account_deletion_leaves_the_note_that_removes_the_copy() -> None:
    """The deletion empties every table with one of these columns before the external object is gone."""
    swept = {"file_id", "owner_id", "user_id", "principal_id", "invitee_id", "invited_by", "accepted_by"}
    assert not swept & set(OriginalCopy.__table__.c.keys())
    assert not OriginalCopy.__table__.foreign_keys


@pytest.mark.unit
def test_replaced_original_replaces_the_copy(env: SimpleNamespace) -> None:
    _document(env, 1, age=timedelta(days=1))
    copy_new_originals()
    unlocked = env.folder / "original" / "1.unlocked.pdf"
    unlocked.write_bytes(b"unlocked")
    record = env.db.get(FileRecord, 1)
    record.original_file_path, record.created_at = str(unlocked), datetime.now(UTC) - timedelta(days=300)
    env.db.commit()

    env.storage.fail_with = "SlowDown"
    copy_new_originals()
    assert env.storage.keys == {"copies/original/1.pdf"}  # the old copy stays until the new one is there
    env.storage.fail_with = None
    assert copy_new_originals()["copied"] == 1
    assert env.storage.keys == {"copies/original/1.unlocked.pdf"}
    assert _copies(env)[1].source_path == str(unlocked)


@pytest.mark.unit
def test_object_shared_by_two_documents_stays(env: SimpleNamespace) -> None:
    path = _document(env, 1)
    _document(env, 2, original_file_path=str(path))
    copy_new_originals()
    env.db.execute(FileRecord.__table__.delete().where(FileRecord.__table__.c.id == 2))
    env.db.commit()
    assert copy_new_originals()["removed"] == 1
    assert env.storage.keys == {"copies/original/1.pdf"}


@pytest.mark.unit
def test_outage_is_caught_up_and_reported(env: SimpleNamespace, caplog: pytest.LogCaptureFixture) -> None:
    for number in range(1, 6):
        _document(env, number, age=timedelta(hours=2))
    env.storage.fail_with = "AccessDenied"
    assert copy_new_originals()["failed"] == 3  # gives up early, the next minute tries again
    assert "AccessDenied" in caplog.text
    assert "secret detail" not in caplog.text
    assert "5 new original(s) still have no external copy" in caplog.text
    env.storage.fail_with = None
    assert copy_new_originals()["copied"] == 5


@pytest.mark.unit
def test_missing_file_does_not_block_the_others(env: SimpleNamespace) -> None:
    _document(env, 1).unlink()
    _document(env, 2)
    result = copy_new_originals()
    assert (result["missing"], result["copied"]) == (1, 1)


@pytest.mark.unit
def test_files_outside_the_work_directory_are_never_copied(
    env: SimpleNamespace, tmp_path_factory: pytest.TempPathFactory
) -> None:
    secret = tmp_path_factory.mktemp("outside") / "secret"
    secret.write_text("secret")
    link = env.folder / "original" / "link.pdf"
    link.symlink_to(secret)
    _document(env, 1, original_file_path=str(secret))
    _document(env, 2, original_file_path=str(link))
    assert copy_new_originals()["missing"] == 2
    assert not env.storage.objects


@pytest.mark.unit
def test_run_ends_at_the_deadline(env: SimpleNamespace) -> None:
    _document(env, 1)
    assert original_copy.copy_new_originals(time.monotonic() - 1)["copied"] == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    ("destination", "values"),
    [
        ("s3", {"s3_bucket_name": None}),
        ("s3_secondary", {"s3_secondary_endpoint": "http://storage.example.com"}),
        ("s3_secondary", {"s3_secondary_endpoint": "https://storage.example.com", "s3_secondary_bucket": None}),
    ],
)
def test_incomplete_settings_are_reported(
    env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    destination: str,
    values: dict[str, str | None],
) -> None:
    for name, value in {"original_copy_destination": destination, **values}.items():
        monkeypatch.setattr(settings, name, value)
    _document(env, 1)
    copy_new_originals()
    assert "New originals are not copied to external storage" in caplog.text


@pytest.mark.unit
def test_secondary_storage_uses_its_own_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "endpoint": "https://storage.example.com",
        "bucket": "second",
        "access_key": "id2",
        "secret_key": "key2",
        "region": "eu",
    }.items():
        monkeypatch.setattr(settings, f"s3_secondary_{name}", value)
    monkeypatch.setattr(settings, "original_copy_destination", "s3_secondary")
    target = original_copy.target_for("s3_secondary")
    assert (target.bucket, target.endpoint, target.access_key) == ("second", "https://storage.example.com", "id2")
    assert target.client().meta.endpoint_url == "https://storage.example.com"
    assert "S3 (storage.example.com)" in {entry["name"] for entry in list_data_processors()}


def _restore(*extra: str) -> tuple[int, dict[str, object]]:
    result = CliRunner().invoke(cli, ["--format", "json", "restore-originals", *extra])
    return result.exit_code, json.loads(result.output)


@pytest.mark.unit
def test_missing_originals_come_back(env: SimpleNamespace) -> None:
    lost, kept = _document(env, 1), _document(env, 2)
    copy_new_originals()
    lost.unlink()
    kept.write_bytes(b"newer content")

    assert _restore() == (0, {"applied": False, "present": 1, "missing": 1, "restored": 0, "failed": 0})
    assert not lost.exists()
    assert _restore("--apply") == (0, {"applied": True, "present": 1, "missing": 1, "restored": 1, "failed": 0})
    assert lost.read_bytes() == b"letter 1"
    assert kept.read_bytes() == b"newer content"


@pytest.mark.unit
def test_damaged_copy_is_not_restored(env: SimpleNamespace) -> None:
    lost = _document(env, 1)
    copy_new_originals()
    lost.unlink()
    env.storage.objects["bucket", "copies/original/1.pdf"] = b"damaged"
    code, report = _restore("--apply")
    assert (code, report["failed"]) == (1, 1)
    assert list(lost.parent.iterdir()) == []


@pytest.mark.unit
def test_backup_page_shows_the_state(env: SimpleNamespace) -> None:
    from app.views.base import templates

    _document(env, 1)
    copy_new_originals()
    _document(env, 2, age=timedelta(hours=2))
    status = original_copy.copy_status(env.db)
    assert (status["copies"], status["bytes"], status["waiting"], status["overdue"]) == (1, 8, 1, True)
    source = Path(templates.env.loader.searchpath[0], "backup.html").read_text("utf-8")
    block = source[source.index("  {% if original_copies.destination") : source.index("  <!-- Upload restore section")]
    from app.utils.i18n import translate

    html = templates.env.from_string(block).render(original_copies=status, _=translate)
    assert 'role="alert"' in html
    assert "Amazon Web Services (S3)" in html
