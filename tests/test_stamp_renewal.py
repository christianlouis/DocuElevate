"""Renewal of time stamps (#2108). Local authorities with short certificates answer; nothing leaves the test."""

import hashlib
import io
import json
import re
import shutil
import subprocess
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from asn1crypto import cms
from click.testing import CliRunner
from cryptography import x509 as cx509
from cryptography.hazmat.primitives import hashes, serialization
from pyhanko.sign.timestamps import TimeStamper

from app.cli import cli
from app.config import settings
from app.models import ArrivalStamp, InboundMail, MailStamp, StampRenewal, VersionStamp
from app.tasks.arrival_stamp import stamp_new_originals
from app.tasks.stamp_renewal import renew_stamps
from app.utils import arrival_stamp, evidence_record, stamp_renewal, version_stamp
from tests.test_arrival_stamp import Authority, _document, authority, env  # noqa: F401
from tests.test_proof_package import _parts, _unpack
from tests.test_version_stamps import _add, _received

pytestmark = [pytest.mark.integration, pytest.mark.requires_db]
LIST_URL = "http://crl.example.com/test.crl"


def _soon(days: int) -> datetime:
    return (datetime.now(UTC) + timedelta(days=days)).replace(tzinfo=None, microsecond=0)


def _revocation_list(issuer: tuple[Any, cx509.Certificate], days: int = 7) -> bytes:
    builder = cx509.CertificateRevocationListBuilder().issuer_name(issuer[1].subject)
    builder = builder.last_update(_soon(-10)).next_update(_soon(days))
    return builder.sign(issuer[0], hashes.SHA256()).public_bytes(serialization.Encoding.DER)


class Lists:
    """The server with the revocation lists."""

    def __init__(self, content: bytes) -> None:
        self.content, self.asked, self.down = content, [], False

    def get(self, url: str, **options: Any) -> Any:
        assert options["allow_redirects"] is False
        self.asked.append(url)
        if self.down:
            raise stamp_renewal.requests.ConnectionError("no route")

        class Answer:
            raw = SimpleNamespace(read=lambda size, decode_content: self.content[:size])

            def __enter__(self) -> "Answer":
                return self

            def __exit__(self, *_error: object) -> None: ...

            def raise_for_status(self) -> None: ...

        return Answer()


@pytest.fixture(scope="module")
def ending() -> Authority:
    """Its certificates run out in 300 days."""
    return Authority(until=_soon(300), crl_url=LIST_URL)


@pytest.fixture(scope="module")
def newer() -> Authority:
    return Authority(until=_soon(3000), moment=datetime.now(UTC).replace(microsecond=0), name="Newer Authority")


@pytest.fixture()
def old(env, ending, newer, monkeypatch) -> SimpleNamespace:  # noqa: F811
    """The first stamps come from the service that ends soon, later ones from the newer service."""
    monkeypatch.setattr(version_stamp, "_damaged", set())
    monkeypatch.setattr(settings, "arrival_stamp_renewal_enabled", True)
    monkeypatch.setattr(stamp_renewal, "is_private_ip", lambda _host: False)
    env.lists = Lists(_revocation_list(ending.issuer))
    monkeypatch.setattr(stamp_renewal.requests, "get", env.lists.get)
    monkeypatch.setattr(arrival_stamp.requests, "post", ending.post)
    env.switch_service = lambda: monkeypatch.setattr(arrival_stamp.requests, "post", newer.post)
    ending.requests.clear()
    newer.requests.clear()
    env.newer = newer
    return env


def _all(env: SimpleNamespace) -> list[Any]:  # noqa: F811
    env.db.expire_all()
    return [row for model in (ArrivalStamp, VersionStamp, MailStamp) for row in env.db.query(model)]


@pytest.mark.parametrize("count", [1, 2, 3, 5, 8, 13])
def test_every_leaf_finds_its_way_to_the_root(count):
    leaves = [hashlib.sha256(bytes([number])).digest() for number in range(count)]
    root, ways = evidence_record.build_tree(leaves)
    assert {evidence_record.climb(leaf, way) for leaf, way in zip(leaves, ways, strict=True)} == {root}
    assert max(map(len, ways)) <= 4
    if count > 1:
        assert evidence_record.climb(b"x" * 32, ways[0]) != root


def test_the_tree_of_the_standard():
    # RFC 4998, figure 1, for three documents: h123 = H(sorted(H(sorted(h1, h2)), h3))
    one, two, three = (hashlib.sha256(name).digest() for name in (b"d1", b"d2", b"d3"))
    below = hashlib.sha256(min(one, two) + max(one, two)).digest()
    root, ways = evidence_record.build_tree([one, two, three])
    assert root == hashlib.sha256(min(below, three) + max(below, three)).digest()
    assert ways == [[two, three], [one, three], [below]]


def test_one_request_renews_originals_versions_and_mails(old):
    record = _received(old, 1)
    _add(old, record, "turned")
    _document(old, 2)
    stamp_new_originals()
    values = {name: getattr(_all(old)[0], name) for name in ("sha256", "token", "stamped_at", "authority")}
    mail = InboundMail(
        owner_id="alice", provider="postmark", message_key="m", sender="x@example.com", received_at=datetime.now(UTC)
    )
    old.db.add(mail)
    old.db.flush()
    old.db.add(MailStamp(mail_id=mail.id, issuer_state="other", **values))  # from before the end was noted
    old.db.commit()
    before = {(type(one), one.id): bytes(one.token) for one in _all(old)}
    assert len(before) >= 4

    old.switch_service()
    result = renew_stamps()
    assert result == {"read": 1, "renewed": len(before)}
    assert len(old.newer.requests) == 1 and old.lists.asked == [LIST_URL]
    after = _all(old)
    assert {(type(one), one.id): bytes(one.token) for one in after} == before  # the old stamps stay as they are
    assert {one.renewal_id for one in after} == {1}
    for one in after:
        sha256 = getattr(one, "sha256", None) or hashlib.sha256(one.record.encode()).hexdigest()
        links = stamp_renewal.chain_of(one, sha256)
        assert len(links) == 2 and links[1].expires_at > links[0].expires_at
    # Nothing is left to do, so nothing is sent.
    assert renew_stamps()["renewed"] == 0 and len(old.newer.requests) == 1


def test_the_evidence_record_holds_both_stamps_and_the_list(old, client):
    _document(old, 1)
    _document(old, 2)
    stamp_new_originals()
    old.switch_service()
    renew_stamps()
    answer = client.get("/api/files/1/download?version=stamped")
    assert answer.status_code == 200
    with zipfile.ZipFile(io.BytesIO(answer.content)) as package:
        names = package.namelist()
        assert names[0] == "mimetype" and names[2] == "META-INF/evidencerecord.ers"
        document, data = package.read(names[1]), package.read(names[2])
    record = evidence_record.EvidenceRecord.load(data, strict=True)
    ((first, second),) = record["archive_time_stamp_sequence"]
    imprint = first["time_stamp"]["content"]["encap_content_info"]["content"].parsed["message_imprint"]
    assert imprint["hashed_message"].native == hashlib.sha256(document).digest()
    assert first["time_stamp"]["content"]["crls"][0].chosen.dump() == old.lists.content
    # Checked by the words of RFC 4998, 4.3 and 5.3, without the code that built it.
    value = hashlib.sha256(first["time_stamp"].dump()).digest()
    ways = [[one.native for one in part] for part in second["reduced_hashtree"]]
    assert value in ways[0]
    for index, part in enumerate(ways):
        value = hashlib.sha256(b"".join(sorted(part if index == 0 else [*part, value]))).digest()
    imprint = second["time_stamp"]["content"]["encap_content_info"]["content"].parsed["message_imprint"]
    assert imprint["hashed_message"].native == value


def test_a_renewal_is_renewed_with_one_leaf(old, monkeypatch):
    for number in (1, 2, 3):
        _document(old, number)
    stamp_new_originals()
    middle = Authority(until=_soon(600), crl_url=None, moment=datetime.now(UTC).replace(microsecond=0))
    monkeypatch.setattr(arrival_stamp.requests, "post", middle.post)
    renew_stamps()
    later = datetime.now(UTC) + timedelta(days=299)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            return later

    last = Authority(until=_soon(3000), moment=later.replace(microsecond=0))
    monkeypatch.setattr(stamp_renewal, "datetime", Later)
    monkeypatch.setattr(arrival_stamp.requests, "post", last.post)
    assert stamp_renewal.renew() == 1
    old.db.expire_all()
    first, second = old.db.query(StampRenewal).order_by(StampRenewal.id)
    assert (first.covered, second.covered, first.renewal_id, second.renewal_id) == (3, 1, second.id, None)
    stamp = old.db.query(ArrivalStamp).first()
    assert [link.renewal and link.renewal.id for link in stamp_renewal.chain_of(stamp, stamp.sha256)] == [None, 1, 2]
    assert stamp_renewal.record_of(stamp, stamp.sha256)
    assert stamp_renewal.renewed_at(stamp) == second.stamped_at


@pytest.mark.parametrize("damage", ["token", "way", "lists", "order"])
def test_a_damaged_chain_is_not_handed_out(old, client, damage):
    _document(old, 1)
    _document(old, 2)
    stamp_new_originals()
    old.switch_service()
    renew_stamps()
    stamp, renewal = old.db.query(ArrivalStamp).filter_by(file_id=1).one(), old.db.query(StampRenewal).one()
    if damage == "token":
        renewal.token = stamp.token
    elif damage == "way":
        stamp.renewal_way = b"x" * 32
    elif damage == "lists":
        renewal.lists = stamp_renewal._pack_lists([])
    else:
        # Somebody asks the service again years later for a stamp that had run out.
        late = Authority(until=_soon(3000), moment=datetime.now(UTC) + timedelta(days=301))
        answer = late.signer.request_tsa_response
        _, query = TimeStamper().request_cms(bytes.fromhex(renewal.sha256), "sha256")
        renewal.token = answer(query)["time_stamp_token"].dump()
    old.db.commit()
    with pytest.raises(stamp_renewal.BrokenChain):
        stamp_renewal.chain_of(stamp, stamp.sha256)
    assert client.get("/api/files/1/download?version=stamped").status_code == 404
    assert client.get("/api/files/1/versions/proof").status_code == 409


def test_nothing_happens_with_the_switch_off(old, monkeypatch, caplog):
    monkeypatch.setattr(settings, "arrival_stamp_renewal_enabled", False)
    _document(old, 1)
    stamp_new_originals()
    old.switch_service()
    assert renew_stamps()["renewed"] == 0
    assert not old.newer.requests and not old.lists.asked
    assert "1 time stamp(s) have to be renewed" in caplog.text


def test_a_service_that_ends_as_soon_is_no_help(old):
    _document(old, 1)
    stamp_new_originals()
    with pytest.raises(stamp_renewal.NotRenewed, match="hardly last longer"):
        stamp_renewal.renew()
    assert not old.db.query(StampRenewal).count()


def test_without_the_list_it_waits_until_time_runs_out(old, monkeypatch):
    _document(old, 1)
    stamp_new_originals()
    old.switch_service()
    for content in (b"<html>", _revocation_list(old.newer.issuer)[:-1], _revocation_list(old.authority.issuer, -1)):
        old.lists.content = content
        with pytest.raises(stamp_renewal.NotRenewed, match="revocation list"):
            stamp_renewal.renew()
    old.lists.down = True
    with pytest.raises(stamp_renewal.NotRenewed, match="revocation list"):
        stamp_renewal.renew()
    assert not old.newer.requests
    monkeypatch.setattr(stamp_renewal, "URGENT", timedelta(days=320))
    assert stamp_renewal.renew() == 1


def test_a_list_from_the_own_network_is_not_fetched(old, monkeypatch):
    _document(old, 1)
    stamp_new_originals()
    monkeypatch.setattr(stamp_renewal, "is_private_ip", lambda _host: True)
    with pytest.raises(stamp_renewal.NotRenewed):
        stamp_renewal.renew()
    assert not old.lists.asked


def test_an_expired_stamp_is_counted_and_left_alone(old):
    _document(old, 1)
    stamp_new_originals()
    stamp = old.db.query(ArrivalStamp).one()
    stamp.expires_at = datetime.now(UTC) - timedelta(days=1)
    old.db.commit()
    old.switch_service()
    assert renew_stamps()["renewed"] == 0
    assert stamp_renewal.status(old.db)["lost"] == 1


def test_a_damaged_stamp_does_not_hold_up_the_others(old):
    _document(old, 1)
    _document(old, 2)
    stamp_new_originals()
    for stamp in old.db.query(ArrivalStamp):
        stamp.expires_at = None
        if stamp.file_id == 1:
            stamp.token = b"?"
    old.db.commit()
    assert stamp_renewal.note_expiry() == 2
    status = stamp_renewal.status(old.db)
    assert (status["due"], status["lost"], status["unread"], status["requests"]) == (1, 1, 0, 1)


def test_the_command_is_a_dry_run_by_default(old):
    _document(old, 1)
    stamp_new_originals()
    old.switch_service()
    shown = CliRunner().invoke(cli, ["renew-stamps", "--json-output"])
    assert shown.exit_code == 0, shown.output
    told = json.loads(shown.output)
    assert (told["dry_run"], told["due"], told["requests"], told["covered_now"]) == (True, 1, 1, 0)
    assert not old.newer.requests and not old.lists.asked
    shown = CliRunner().invoke(cli, ["renew-stamps", "--apply"])
    assert shown.exit_code == 0 and "Renewed now: 1" in shown.output
    assert len(old.newer.requests) == 1


def test_the_commands_in_the_proof_package_confirm_the_renewal(old, client, tmp_path):
    if any(shutil.which(name) is None for name in ("openssl", "perl")):
        pytest.skip("openssl or perl is not installed")
    for number in (1, 2, 3):
        record = _received(old, number)
    _add(old, record, "turned")
    stamp_new_originals()
    old.switch_service()
    renew_stamps()
    folder = _unpack(_parts(client, 3), tmp_path / "package")
    text = (folder / "check.txt").read_text()
    assert (folder / "stamps/received.ers").is_file() and (folder / "stamps/version-1.json.ers").is_file()
    assert len(list(folder.glob("stamps/renewal-*.tst"))) == 1

    def run(command: str) -> str:
        done = subprocess.run(["sh", "-c", command], check=False, cwd=folder, capture_output=True, text=True)  # noqa: S603, S607
        return done.stdout + done.stderr

    way = text[text.index("way() {") : text.index("\n}\n") + 3]
    ways = re.findall(r"^way stamps/.*(?:\\\n.*)*\n# must print (\w{64})$", text, re.M)
    blocks = re.findall(r"^(way stamps/.*(?:\\\n.*)*)\n# must print \w{64}$", text, re.M)
    assert len(blocks) == 2
    for command, root in zip(blocks, ways, strict=True):
        assert run(way + command).strip() == root
    checks = [line for line in text.splitlines() if line.startswith("openssl ts -verify")]
    assert len(checks) == 4 and sum("-attime" in line for line in checks) == 2
    for command in checks:
        assert "Verification: OK" in run(command), command
    # After the old certificate has run out, only the renewed proof still holds.
    later = f" -attime {int((datetime.now(UTC) + timedelta(days=400)).timestamp())}"
    old_one = next(line for line in checks if "received.tst" in line)
    new_one = next(line for line in checks if "renewal-" in line)
    assert "Verification: OK" in run(old_one)
    assert "Verification: OK" not in run(re.sub(r" -attime \d+", later, old_one))
    assert "Verification: OK" in run(new_one + later)
    told = json.loads((folder / "versions.json").read_text())
    assert told["versions"][0]["stamp"]["renewed"][0]["file"] == "stamps/renewal-1.tst"


def test_people_see_when_it_was_renewed(old, client):
    record = _received(old, 1)
    _add(old, record, "turned")
    stamp_new_originals()
    assert "Renewed on" not in client.get("/files/1").text
    old.switch_service()
    renew_stamps()
    assert "Renewed on" in client.get("/files/1").text


def test_the_certificates_are_outside_the_list_of_the_stamp(old):
    _document(old, 1)
    stamp_new_originals()
    token = bytes(old.db.query(ArrivalStamp).one().token)
    extended = evidence_record.with_lists(token, [old.lists.content])
    assert extended != token and evidence_record.with_lists(extended, [old.lists.content]) == extended
    before, after = (cms.ContentInfo.load(one)["content"] for one in (token, extended))
    for name in ("encap_content_info", "certificates", "signer_infos"):
        assert before[name].dump() == after[name].dump()
    assert evidence_record.with_lists(token, [_revocation_list((old.newer.issuer[0], _other(old)))]) == token


def _other(old: SimpleNamespace) -> cx509.Certificate:
    """A certificate of somebody else."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = cx509.Name([cx509.NameAttribute(cx509.NameOID.COMMON_NAME, "Somebody Else")])
    builder = cx509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
    builder = builder.serial_number(1).not_valid_before(_soon(-1)).not_valid_after(_soon(9))
    return builder.sign(key, hashes.SHA256())


def test_the_operator_sees_the_date_a_year_ahead(old, client, monkeypatch):
    monkeypatch.setattr("app.auth.get_current_user", lambda *_args, **_options: {"email": "a@b.c", "is_admin": True})
    assert "data-stamps" not in client.get("/admin/backup").text
    _document(old, 1)
    stamp_new_originals()
    page = client.get("/admin/backup").text
    assert _soon(300).strftime("%Y-%m-%d") in page and "once a day" in page
    monkeypatch.setattr(settings, "arrival_stamp_renewal_enabled", False)
    assert "Switch on ARRIVAL_STAMP_RENEWAL_ENABLED" in client.get("/admin/backup").text
    old.switch_service()
    stamp_renewal.renew()
    page = client.get("/admin/backup").text
    assert "Already renewed: 1" in page and "Have to be renewed" not in page
