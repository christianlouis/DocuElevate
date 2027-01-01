"""Time stamps for new originals. A local authority answers the requests; nothing leaves the test."""

import hashlib
import io
import shutil
import subprocess
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from asn1crypto import keys, tsp, x509
from cryptography import x509 as cx509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from pyhanko.sign.timestamps.dummy_client import DummyTimeStamper
from pyhanko_certvalidator.registry import SimpleCertificateStore
from sqlalchemy.orm import Session, sessionmaker

from app import database
from app.config import Settings, settings
from app.models import ArrivalStamp, FileRecord
from app.tasks.arrival_stamp import stamp_new_originals
from app.utils import arrival_stamp
from app.utils.data_processors import list_data_processors
from app.utils.trash import delete_permanently, with_trashed
from app.utils.tribe_scope import ensure_document_scope
from tests.next_pages import make_tribe, signed_in

NOW = datetime(2026, 12, 29, 21, 22, 23, tzinfo=UTC)


class Authority:
    """Answers like a time stamping service (RFC 3161)."""

    def __init__(
        self,
        until: datetime = datetime(2040, 1, 1),
        crl_url: str | None = None,
        moment: datetime = NOW,
        name: str = "Test Authority",
    ) -> None:
        self.until, self.crl_url = until, crl_url
        authority_key, authority = self._certificate(name, None)
        key, certificate = self._certificate("Test Stamp", (authority_key, authority))
        self.issuer = (authority_key, authority)
        self.pem = authority.public_bytes(serialization.Encoding.PEM)
        self.listed = self._load(authority)  # the lists name the authority, not the certificate that signs
        embedded = SimpleCertificateStore()
        embedded.register(self.listed)
        private = key.private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        self.signer = DummyTimeStamper(
            self._load(certificate), keys.PrivateKeyInfo.load(private), certs_to_embed=embedded, fixed_dt=moment
        )
        self.requests: list[bytes] = []
        self.mode = "good"

    @staticmethod
    def _load(certificate: cx509.Certificate) -> x509.Certificate:
        return x509.Certificate.load(certificate.public_bytes(serialization.Encoding.DER))

    def _certificate(
        self, common_name: str, issuer: tuple[Any, cx509.Certificate] | None
    ) -> tuple[Any, cx509.Certificate]:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = cx509.Name(
            [
                cx509.NameAttribute(NameOID.COUNTRY_NAME, "ES"),
                cx509.NameAttribute(NameOID.ORGANIZATION_NAME, "Test Authority"),
                cx509.NameAttribute(NameOID.COMMON_NAME, common_name),
            ]
        )
        issuer_key, issuer_name = (issuer[0], issuer[1].subject) if issuer else (key, name)
        builder = (
            cx509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(issuer_name)
            .public_key(key.public_key())
            .serial_number(cx509.random_serial_number())
            .not_valid_before(datetime(2020, 1, 1))
            .not_valid_after(self.until)
            .add_extension(cx509.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
        )
        if issuer:
            purpose = cx509.ExtendedKeyUsage([ExtendedKeyUsageOID.TIME_STAMPING])
            builder = builder.add_extension(purpose, critical=True)
            if self.crl_url:
                point = cx509.DistributionPoint([cx509.UniformResourceIdentifier(self.crl_url)], None, None, None)
                builder = builder.add_extension(cx509.CRLDistributionPoints([point]), critical=False)
        return key, builder.sign(issuer_key, hashes.SHA256())

    def post(self, url: str, data: bytes, **_options: Any) -> SimpleNamespace:
        self.requests.append(data)
        if self.mode == "down":
            raise requests.ConnectionError("no route")
        query = tsp.TimeStampReq.load(data)
        if self.mode == "other nonce":
            query["nonce"] = 1
        if self.mode == "other file":
            query["message_imprint"]["hashed_message"] = hashlib.sha256(b"something else").digest()
        answer = self.signer.request_tsa_response(tsp.TimeStampReq.load(query.dump(force=True)))
        if self.mode == "refused":
            answer = tsp.TimeStampResp({"status": {"status": "rejection"}})
        content = answer.dump()
        if self.mode == "damaged":
            content = content[:-20] + bytes(20)
        return SimpleNamespace(content=content, raise_for_status=lambda: None)


class Turns:
    """The few commands of Redis that share out the turns. Time only passes when a test says so."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.values: dict[str, bytes] = {}
        self.short: set[str] = set()
        monkeypatch.setattr(arrival_stamp.redis.Redis, "from_url", lambda *_args, **_options: self)
        monkeypatch.setattr(settings, "arrival_stamp_per_run", 1)

    def set(self, key: str, value: object, nx: bool = False, px: int | None = None, ex: int | None = None) -> bool:
        if nx and key in self.values:
            return False
        self.values[key] = str(value).encode()
        if px:
            self.short.add(key)
        return True

    def get(self, key: str) -> bytes | None:
        return self.values.get(key)

    def exists(self, key: str) -> bool:
        return key in self.values

    def delete(self, key: str) -> None:
        self.values.pop(key, None)

    def pass_time(self) -> None:
        """The next turn is free, and who no longer asks is forgotten."""
        for key in self.short:
            self.values.pop(key, None)

    def next_turn(self) -> None:
        self.values.pop("arrival-stamp:turn", None)


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_session: Session, authority: Authority) -> SimpleNamespace:
    """A work directory, a database, the switch on and no way to the trusted lists."""
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    monkeypatch.setattr(arrival_stamp.requests, "post", authority.post)
    monkeypatch.setattr(arrival_stamp, "_registry", lambda _country: None)
    authority.mode = "good"
    authority.requests.clear()
    for name, value in {"workdir": str(tmp_path), "arrival_stamp_enabled": True, "arrival_stamp_per_run": 10}.items():
        monkeypatch.setattr(settings, name, value)
    (tmp_path / "original").mkdir()
    return SimpleNamespace(db=db_session, folder=tmp_path, authority=authority)


def _document(env: SimpleNamespace, number: int, *, age: timedelta = timedelta(minutes=2), **values: object) -> Path:
    path = env.folder / "original" / f"{number}.pdf"
    path.write_bytes(f"letter {number}".encode())
    columns = {
        "id": number,
        "owner_id": "alice",
        "filehash": str(number),
        "original_filename": "Müller/Vertrag.pdf",
        "local_filename": str(path),
        "original_file_path": str(path),
        "file_size": 8,
        "created_at": datetime.now(UTC) - age,
    }
    env.db.add(FileRecord(**{**columns, **values}))
    env.db.commit()
    return path


def _stamps(env: SimpleNamespace) -> dict[int, ArrivalStamp]:
    env.db.expire_all()
    return {row.file_id: row for row in env.db.query(ArrivalStamp)}


@pytest.mark.unit
def test_off_by_default(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings.model_fields["arrival_stamp_enabled"].default is False
    monkeypatch.setattr(settings, "arrival_stamp_enabled", False)
    _document(env, 1)
    assert not any(stamp_new_originals().values())
    assert not env.authority.requests


@pytest.mark.unit
def test_new_originals_are_stamped_once_and_stay_as_they_are(env: SimpleNamespace) -> None:
    path = _document(env, 1)
    _document(env, 2, age=timedelta(days=30))  # belongs to the archive from before the switch
    _document(env, 3, original_file_path=None)
    _document(env, 4, deleted_at=datetime.now(UTC))  # can still be restored from the trash
    assert stamp_new_originals()["stamped"] == 2
    assert stamp_new_originals()["stamped"] == 0
    assert set(_stamps(env)) == {1, 4}
    stamp = _stamps(env)[1]
    assert stamp.sha256 == hashlib.sha256(b"letter 1").hexdigest()
    assert stamp.stamped_at.replace(tzinfo=UTC) == NOW
    assert (stamp.authority, stamp.issuer_state) == ("Test Authority", "pending")
    assert path.read_bytes() == b"letter 1"


@pytest.mark.unit
def test_only_a_checksum_leaves_the_server(env: SimpleNamespace) -> None:
    _document(env, 1)
    stamp_new_originals()
    (sent,) = env.authority.requests
    assert hashlib.sha256(b"letter 1").digest() in sent
    assert b"letter" not in sent and b"Vertrag" not in sent
    assert len(sent) < 100


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["down", "refused", "other nonce", "other file", "damaged"])
def test_a_bad_answer_is_never_stored_and_asked_for_again(env: SimpleNamespace, mode: str) -> None:
    _document(env, 1)
    _document(env, 2)
    env.authority.mode = mode
    assert stamp_new_originals() == {"stamped": 0, "archive": 0, "failed": 1, "missing": 0}
    assert len(env.authority.requests) == 1  # one try per run while the service has a problem
    assert not _stamps(env)
    env.authority.mode = "good"
    assert stamp_new_originals()["stamped"] == 2


@pytest.mark.unit
def test_a_run_asks_no_more_often_than_allowed_and_takes_the_newest_first(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "arrival_stamp_per_run", 1)
    _document(env, 1)
    _document(env, 2)
    stamp_new_originals()
    assert set(_stamps(env)) == {2}


@pytest.mark.unit
def test_a_missing_file_or_a_path_outside_does_not_stop_the_others(env: SimpleNamespace) -> None:
    _document(env, 1)
    _document(env, 2).unlink()
    _document(env, 3, original_file_path="/etc/hostname")
    assert stamp_new_originals() == {"stamped": 1, "archive": 0, "failed": 0, "missing": 2}


@pytest.mark.unit
def test_an_unreadable_file_does_not_stop_the_others(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    _document(env, 1)
    bad = _document(env, 2)
    read = arrival_stamp.original_copy.sha256_of

    def sha256_of(path: Path) -> str:
        if path.name == bad.name:
            raise PermissionError
        return read(path)

    monkeypatch.setattr(arrival_stamp.original_copy, "sha256_of", sha256_of)
    assert stamp_new_originals() == {"stamped": 1, "archive": 0, "failed": 1, "missing": 0}


@pytest.mark.unit
def test_an_original_that_was_replaced_gets_its_own_stamp(env: SimpleNamespace) -> None:
    _document(env, 1)
    stamp_new_originals()
    readable = env.folder / "original" / "1.unlocked.pdf"
    readable.write_bytes(b"letter 1 without password")
    record = env.db.get(FileRecord, 1)
    record.original_file_path = str(readable)
    env.db.commit()
    assert arrival_stamp.stamp_of(env.db, record) is None
    stamp_new_originals()
    assert env.db.query(ArrivalStamp).count() == 2
    env.db.expire_all()
    stamp = arrival_stamp.stamp_of(env.db, record)
    assert stamp and stamp.sha256 == hashlib.sha256(b"letter 1 without password").hexdigest()


@pytest.mark.unit
def test_the_archive_only_gets_the_turns_that_nothing_new_needs(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = timedelta(days=30)
    for number in (1, 2, 3):
        _document(env, number, age=old)
    _document(env, 4, age=old).unlink()  # the archive goes on after a file that is gone
    _document(env, 5, age=old, deleted_at=datetime.now(UTC))
    turns = Turns(monkeypatch)
    assert stamp_new_originals()["archive"] == 0  # off by default
    monkeypatch.setattr(settings, "arrival_stamp_archive_enabled", True)

    def sweep() -> list[int]:
        before = set(_stamps(env))
        stamp_new_originals()
        return sorted(set(_stamps(env)) - before)

    assert sweep() == [3]
    assert sweep() == []  # the service was asked a moment ago
    _document(env, 6)
    record = env.db.get(FileRecord, 3)
    replaced = env.folder / "original" / "3.unlocked.pdf"
    replaced.write_bytes(b"readable")
    record.original_file_path = str(replaced)
    env.db.commit()
    turns.next_turn()
    assert sweep() == [6]  # new, so before document 2, which waited longer
    turns.next_turn()
    assert sweep() == []
    assert arrival_stamp.stamp_of(env.db, record) is not None  # changed, so new again
    turns.set("arrival-stamp:waits:copy", "1", px=1)
    turns.next_turn()
    assert sweep() == []  # a document that is being processed goes first
    turns.pass_time()
    assert sweep() == [2]
    turns.pass_time()
    assert sweep() == [1]
    turns.pass_time()
    assert sweep() == []
    assert turns.exists("arrival-stamp:archive-done")


@pytest.mark.unit
def test_originals_and_filed_copies_take_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    turns = Turns(monkeypatch)
    order = []
    for _ in range(6):
        for lane in (arrival_stamp.ARCHIVE, arrival_stamp.COPY, arrival_stamp.ORIGINAL, arrival_stamp.COPY):
            if arrival_stamp._try_turn(turns, lane):
                order.append(lane)
        turns.next_turn()
    assert order.count("archive") == 1  # only the very first, before anybody else asked
    assert abs(order.count("copy") - order.count("original")) <= 1


@pytest.mark.unit
def test_long_waiting_documents_are_noticed(env: SimpleNamespace) -> None:
    _document(env, 1)
    assert not arrival_stamp.overdue()
    _document(env, 2, age=timedelta(hours=7))
    assert arrival_stamp.overdue()
    stamp_new_originals()
    assert not arrival_stamp.overdue()


@pytest.mark.unit
@pytest.mark.parametrize("known", [True, False])
def test_the_trusted_list_decides_whether_the_service_is_qualified(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    from pyhanko.sign.validation.qualified.tsp import (
        BaseServiceInformation,
        QTSTServiceInformation,
        TSPRegistry,
    )

    registry = TSPRegistry()
    if known:
        registry.register_tst(
            QTSTServiceInformation(
                base_info=BaseServiceInformation(
                    service_type="http://uri.etsi.org/TrstSvc/Svctype/TSA/QTST",
                    service_name="Test",
                    valid_from=datetime(2021, 1, 1, tzinfo=UTC),
                    valid_until=None,
                    provider_certs=(env.authority.listed,),
                    additional_info_certificate_type=frozenset(),
                    other_additional_info=frozenset(),
                ),
                qualifications=frozenset(),
            )
        )
    _document(env, 1)
    stamp_new_originals()
    assert _stamps(env)[1].issuer_state == "pending"  # the list could not be read
    monkeypatch.setattr(arrival_stamp, "_registry", lambda country: registry if country == "ES" else None)
    assert arrival_stamp.look_up_issuers() == 1
    assert _stamps(env)[1].issuer_state == ("qualified" if known else "other")


def _container(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        first = package.infolist()[0]
        assert (first.filename, first.compress_type) == ("mimetype", zipfile.ZIP_STORED)
        return {name: package.read(name) for name in package.namelist()}


@pytest.mark.unit
def test_download_holds_the_untouched_original_and_a_stamp_that_openssl_accepts(
    env: SimpleNamespace, client: Any
) -> None:
    _document(env, 1)
    assert client.get("/api/files/1/download?version=stamped").status_code == 404
    assert "version=stamped" not in client.get("/files/1").text
    stamp_new_originals()
    page = client.get("/files/1").text
    assert "/api/files/1/versions/proof" in page and "Test Authority" in page
    answer = client.get("/api/files/1/download?version=stamped")
    assert answer.status_code == 200
    assert answer.headers["content-type"] == "application/vnd.etsi.asic-s+zip"
    assert answer.headers["cache-control"] == "private, no-store"
    parts = _container(answer.content)
    assert parts["mimetype"] == b"application/vnd.etsi.asic-s+zip"
    (name,) = set(parts) - {"mimetype", "META-INF/timestamp.tst"}
    assert parts[name] == b"letter 1" and name.endswith(".pdf") and "/" not in name
    assert not list((env.folder / "tmp").iterdir())

    if shutil.which("openssl") is None:
        pytest.skip("openssl is not installed")
    for file_name, content in (
        ("doc", parts[name]),
        ("tst", parts["META-INF/timestamp.tst"]),
        ("ca", env.authority.pem),
    ):
        (env.folder / file_name).write_bytes(content)

    def verified() -> bool:
        command = "openssl ts -verify -data doc -in tst -token_in -CAfile ca".split()
        return subprocess.run(command, check=False, cwd=env.folder, capture_output=True).returncode == 0  # noqa: S603

    assert verified()
    (env.folder / "doc").write_bytes(b"letter 2")
    assert not verified()


@pytest.mark.unit
def test_a_changed_original_is_not_handed_out_as_proven(env: SimpleNamespace, client: Any) -> None:
    path = _document(env, 1)
    stamp_new_originals()
    path.write_bytes(b"letter X")
    assert client.get("/api/files/1/download?version=stamped").status_code == 404
    assert not list((env.folder / "tmp").iterdir())


@pytest.mark.security
def test_other_people_get_neither_the_file_nor_the_stamp(
    env: SimpleNamespace, client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(env.db, "sonntag", {"alice": "Alice", "ben": "Ben"}, admin="alice")
    make_tribe(env.db, "other", {"zoe": "Zoe"}, admin="zoe")
    tenant, _ = ensure_document_scope(env.db, "alice")
    _document(env, 1, tenant_id=tenant, tribe_id="sonntag", is_private=True)
    stamp_new_originals()
    url = "/api/files/1/download?version=stamped"
    with signed_in(client, "alice"):
        assert client.get(url).status_code == 200
    for other in ("ben", "zoe"):
        with signed_in(client, other):
            assert client.get(url).status_code == 404
            assert "Test Authority" not in client.get("/files/1").text


@pytest.mark.unit
def test_the_stamp_goes_with_the_document(env: SimpleNamespace) -> None:
    _document(env, 1, deleted_at=datetime.now(UTC))
    stamp_new_originals()
    assert set(_stamps(env)) == {1}
    assert delete_permanently(env.db, with_trashed(env.db.query(FileRecord)).all()) == [1]
    assert not _stamps(env)


@pytest.mark.unit
def test_the_service_is_on_the_page_about_data_processors(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def listed() -> bool:
        return any(entry["name"] == "timestamp.sectigo.com" for entry in list_data_processors())

    assert listed()
    monkeypatch.setattr(settings, "arrival_stamp_enabled", False)
    assert not listed()
