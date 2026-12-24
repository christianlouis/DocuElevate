"""Incoming mail from providers that sign their requests: Amazon SES, SendGrid and Mailgun."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode

import pytest
import requests
from botocore.exceptions import ClientError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.x509.oid import NameOID

from app.config import settings
from app.models import FileRecord, InboundMail
from app.services import inbound_providers
from tests.test_inbound_mail import SECRET, _address, _mail, enabled  # noqa: F401 - fixture

pytestmark = pytest.mark.integration

TO = "alex@inbox.example.org"
TOPIC = "arn:aws:sns:eu-central-1:123456789012:docuelevate-mail"
CERTIFICATE = "https://sns.eu-central-1.amazonaws.com/SimpleNotificationService-0123abcd.pem"
CONFIRM = "https://sns.eu-central-1.amazonaws.com/?Action=ConfirmSubscription&Token=abc"
PASS = {"spam": "PASS", "virus": "PASS", "spf": "PASS", "dkim": "PASS", "dmarc": "PASS"}


def _count(db) -> tuple[int, int]:
    db.expire_all()
    return db.query(InboundMail).count(), db.query(FileRecord).count()


# --- Amazon SES ---


@pytest.fixture(scope="module")
def amazon_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _pem(key, days: int = 30) -> bytes:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sns.amazonaws.com")])
    now = datetime.now(timezone.utc)
    builder = x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
    builder = builder.serial_number(1).not_valid_before(now - timedelta(days=60))
    signed = builder.not_valid_after(now + timedelta(days=days)).sign(key, hashes.SHA256())
    return signed.public_bytes(serialization.Encoding.PEM)


@pytest.fixture
def amazon(enabled, amazon_key, monkeypatch):  # noqa: F811
    """The topic is configured, and Amazon's web server is a stand-in that lists what was asked for."""
    monkeypatch.setattr(settings, "inbound_mail_ses_topic_arn", TOPIC)
    monkeypatch.setattr(settings, "inbound_mail_ses_bucket", "docs-mail")
    inbound_providers._signing_certificate.cache_clear()
    web = MagicMock(asked=[], status=200, pem=_pem(amazon_key))

    def get(url: str, **options: Any):
        assert options["allow_redirects"] is False and options["timeout"]
        web.asked.append(url)
        response = requests.Response()
        response.status_code = web.status
        response.raw = MagicMock(read=lambda *_args, **_options: web.pem)
        return response

    with patch("app.services.inbound_providers.requests.get", side_effect=get):
        yield web
    inbound_providers._signing_certificate.cache_clear()


def _sns(key, message: Any, version: str = "2", kind: str = "Notification", **changes: Any) -> dict[str, Any]:
    """A message signed as Amazon describes it."""
    data = {
        "Type": kind,
        "MessageId": "sns-1",
        "TopicArn": TOPIC,
        "Subject": "Amazon SES Email Receipt Notification",
        "Message": message if isinstance(message, str) else json.dumps(message),
        "Timestamp": "2026-12-24T10:00:00.000Z",
        "SignatureVersion": version,
        "SigningCertURL": CERTIFICATE,
    }
    if kind != "Notification":
        data |= {"SubscribeURL": CONFIRM, "Token": "abc"}
        del data["Subject"]
    data |= changes
    names = ["Message", "MessageId", "Subject", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"]
    text = "".join(f"{name}\n{data[name]}\n" for name in names if name in data)
    algorithm = hashes.SHA256() if version == "2" else hashes.SHA1()  # noqa: S303
    data["Signature"] = base64.b64encode(key.sign(text.encode(), padding.PKCS1v15(), algorithm)).decode()
    return data


def _event(raw: bytes | None = None, verdicts: dict[str, str] | None = None, **action: Any) -> dict[str, Any]:
    action = action or {"type": "SNS", "topicArn": TOPIC, "encoding": "BASE64"}
    receipt = {f"{name}Verdict": {"status": status} for name, status in (verdicts or PASS).items()}
    event = {
        "notificationType": "Received",
        "mail": {"messageId": "ses-1"},
        "receipt": {"recipients": [TO], "action": action, **receipt},
    }
    return event if raw is None else {**event, "content": base64.b64encode(raw).decode()}


def _ses(client, data: dict[str, Any]):
    return client.post(
        "/api/inbound/mail/ses", content=json.dumps(data), headers={"Content-Type": "text/plain; charset=UTF-8"}
    )


@pytest.mark.parametrize("version", ["1", "2"])
def test_ses_mail_creates_one_document_even_when_sent_twice(client, db_session, amazon, amazon_key, version):
    _address(db_session)
    data = _sns(amazon_key, _event(_mail()), version)
    assert _ses(client, data).json() == {"status": "accepted", "mails": 1}
    assert _ses(client, data).json() == {"status": "ignored", "mails": 0}
    assert _count(db_session) == (1, 1)
    assert db_session.query(InboundMail).one().provider == "ses"
    assert amazon.asked == [CERTIFICATE]  # kept for the second message


@pytest.mark.parametrize(
    "change",
    [
        {"Message": "{}"},
        {"Signature": "bm9wZQ=="},
        {"Signature": "no base64"},
        {"SignatureVersion": "3"},
        {"SigningCertURL": "https://sns.eu-central-1.amazonaws.com.evil.example/SimpleNotificationService-1.pem"},
        {"SigningCertURL": "http://sns.eu-central-1.amazonaws.com/SimpleNotificationService-1.pem"},
        {"SigningCertURL": "https://sns.us-east-1.amazonaws.com/SimpleNotificationService-1.pem"},
        {"SigningCertURL": "https://sns.eu-central-1.amazonaws.com/other/../file.pem"},
        {"TopicArn": TOPIC + "-other"},
        {"Type": "Other"},
        {"MessageId": None},
    ],
)
def test_ses_message_that_is_not_from_the_topic(client, db_session, amazon, amazon_key, change):
    _address(db_session)
    assert _ses(client, _sns(amazon_key, _event(_mail())) | change).status_code == 401
    assert _count(db_session) == (0, 0)
    assert set(amazon.asked) <= {CERTIFICATE}


def test_ses_foreign_topic_with_a_genuine_signature(client, db_session, amazon, amazon_key):
    """Anybody can have Amazon sign a message of a topic of their own."""
    _address(db_session)
    foreign = TOPIC.replace("123456789012", "999999999999")
    assert _ses(client, _sns(amazon_key, _event(_mail()), TopicArn=foreign)).status_code == 401
    assert _count(db_session) == (0, 0) and amazon.asked == []


def test_ses_expired_and_unavailable_certificate(client, db_session, amazon, amazon_key):
    _address(db_session)
    data = _sns(amazon_key, _event(_mail()))
    amazon.pem = _pem(amazon_key, days=-1)
    assert _ses(client, data).status_code == 401
    amazon.status = 500
    assert _ses(client, data).status_code == 503
    assert _count(db_session) == (0, 0)


def test_ses_subscription_is_confirmed_only_for_the_topic(client, amazon, amazon_key):
    ask = {"message": "You have chosen to subscribe", "kind": "SubscriptionConfirmation"}
    other = _sns(amazon_key, **ask, TopicArn=TOPIC + "-other")
    assert _ses(client, other).status_code == 401
    elsewhere = _sns(amazon_key, **ask, SubscribeURL="https://internal.example/?Action=ConfirmSubscription")
    assert _ses(client, elsewhere).status_code == 401
    assert CONFIRM not in amazon.asked
    assert _ses(client, _sns(amazon_key, **ask)).json() == {"status": "ignored", "mails": 0}
    assert amazon.asked[-1] == CONFIRM
    amazon.status = 500
    assert _ses(client, _sns(amazon_key, **ask)).status_code == 503


def _stored(raw: bytes) -> MagicMock:
    return MagicMock(get_object=MagicMock(return_value={"ContentLength": len(raw), "Body": io.BytesIO(raw)}))


def test_ses_large_mail_comes_from_the_configured_bucket(client, db_session, amazon, amazon_key, monkeypatch):
    _address(db_session)
    here = {"type": "S3", "topicArn": TOPIC, "bucketName": "docs-mail", "objectKey": "in/abc"}
    s3 = _stored(_mail())
    with patch("boto3.client", return_value=s3) as connect:
        foreign = _event(**{**here, "bucketName": "somebody-else"})
        assert _ses(client, _sns(amazon_key, foreign)).status_code == 400
        s3.get_object.assert_not_called()
        assert _ses(client, _sns(amazon_key, _event(**here))).json()["mails"] == 1
        s3.get_object.assert_called_once_with(Bucket="docs-mail", Key="in/abc")
        assert connect.call_args.kwargs["region_name"] == "eu-central-1"
        assert _count(db_session) == (1, 1)

        for code, status in (("NoSuchKey", 400), ("AccessDenied", 503)):
            s3.get_object.side_effect = ClientError({"Error": {"Code": code}}, "GetObject")
            assert _ses(client, _sns(amazon_key, _event(**here))).status_code == status
        monkeypatch.setattr(settings, "inbound_mail_max_mb", 1)
        s3.get_object.side_effect = None
        s3.get_object.return_value = {"ContentLength": 2 * 1024 * 1024, "Body": io.BytesIO(b"")}
        assert _ses(client, _sns(amazon_key, _event(**here))).status_code == 413


@pytest.mark.parametrize(
    ("change", "state"),
    [
        ({}, "done"),
        ({"spam": "FAIL"}, "held"),
        ({"virus": "FAIL"}, "held"),
        ({"dmarc": "FAIL"}, "held"),
        ({"dmarc": "GRAY", "spf": "GRAY"}, "done"),
        ({"dmarc": "GRAY", "spf": "FAIL", "dkim": "GRAY"}, "held"),
    ],
)
def test_ses_verdicts_decide_about_an_allowed_sender(client, db_session, amazon, amazon_key, change, state):
    _address(db_session)
    _ses(client, _sns(amazon_key, _event(_mail(), {**PASS, **change})))
    assert db_session.query(InboundMail).one().state == state


def test_ses_messages_without_a_mail(client, db_session, amazon, amazon_key):
    _address(db_session)
    test_message = {"notificationType": "AMAZON_SES_SETUP_NOTIFICATION"}
    assert _ses(client, _sns(amazon_key, test_message)).json()["status"] == "ignored"
    for broken in ("no JSON", {"notificationType": "Received"}, _event()):
        assert _ses(client, _sns(amazon_key, broken)).status_code == 400
    assert _count(db_session) == (0, 0)


# --- SendGrid ---


def _sendgrid(client, raw: bytes = b"", key=None, auth=("sendgrid", SECRET), tamper: bytes = b"", **fields: str):
    fields = {"envelope": json.dumps({"to": [TO], "from": "x@example.com"}), "SPF": "pass", **fields}
    parts = [(None, name, value.encode()) for name, value in fields.items()] + ([(None, "email", raw)] if raw else [])
    body = b"".join(
        f'--limit\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode() + value + b"\r\n"
        for _none, name, value in parts
    )
    body += b"--limit--\r\n"
    headers = {"Content-Type": "multipart/form-data; boundary=limit"}
    if key is not None:
        signature = key.sign(b"1798106400" + body, ec.ECDSA(hashes.SHA256()))
        headers["X-Twilio-Email-Event-Webhook-Signature"] = base64.b64encode(signature).decode()
        headers["X-Twilio-Email-Event-Webhook-Timestamp"] = "1798106400"
        auth = None
    return client.post("/api/inbound/mail/sendgrid", content=body + tamper, headers=headers, auth=auth)


@pytest.fixture
def sendgrid_key(enabled, monkeypatch):  # noqa: F811
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    monkeypatch.setattr(settings, "inbound_mail_sendgrid_public_key", base64.b64encode(public).decode())
    return key


def test_sendgrid_signed_mail_creates_one_document_even_when_sent_twice(client, db_session, sendgrid_key):
    _address(db_session)
    raw = _mail().replace(b"Hallo", "Grüße".encode("latin-1"))  # not UTF-8, and still kept byte for byte
    assert _sendgrid(client, raw, sendgrid_key).json() == {"status": "accepted", "mails": 1}
    assert _sendgrid(client, raw, sendgrid_key).json() == {"status": "ignored", "mails": 0}
    assert _count(db_session) == (1, 1)
    with open(db_session.query(InboundMail).one().raw_path, "rb") as stored:
        assert stored.read() == raw


def test_sendgrid_wrong_signature(client, db_session, sendgrid_key):
    _address(db_session)
    other = ec.generate_private_key(ec.SECP256R1())
    assert _sendgrid(client, _mail(), other).status_code == 401
    assert _sendgrid(client, _mail(), sendgrid_key, tamper=b" ").status_code == 401
    # With a key, the shared secret is no longer enough.
    assert _sendgrid(client, _mail()).status_code == 401
    assert _count(db_session) == (0, 0)


def test_sendgrid_shared_secret_without_a_key(client, db_session, enabled, monkeypatch):  # noqa: F811
    _address(db_session)
    assert _sendgrid(client, _mail(), auth=("sendgrid", "wrong")).status_code == 401
    assert _sendgrid(client, _mail(), auth=None).status_code == 401
    assert _sendgrid(client, _mail()).json()["mails"] == 1
    # A key with a typing mistake closes the endpoint instead of falling back to the secret.
    monkeypatch.setattr(settings, "inbound_mail_sendgrid_public_key", "typo")
    assert _sendgrid(client, _mail(message_id="<2@example.com>")).status_code == 503


@pytest.mark.parametrize("fields", [{"spam_score": "7.1"}, {"SPF": "softfail"}, {"SPF": "fail"}])
def test_sendgrid_verdicts(client, db_session, enabled, fields):  # noqa: F811
    _address(db_session)
    _sendgrid(client, _mail(), **fields)
    assert db_session.query(InboundMail).one().hold_reason == "suspicious"


def test_sendgrid_without_raw_mail_or_envelope(client, db_session, enabled):  # noqa: F811
    assert _sendgrid(client, text="Hallo").status_code == 400
    assert _sendgrid(client, _mail(), envelope="no JSON").status_code == 400
    form = {"Content-Type": "multipart/form-data"}
    broken = client.post("/api/inbound/mail/sendgrid", content=b"x", headers=form, auth=("s", SECRET))
    assert broken.status_code == 400


# --- Mailgun ---

SIGNING_KEY = "mailgun-key"


class Tokens(dict):
    """The two Redis calls the check uses."""

    def exists(self, key: str) -> int:
        return int(key in self)

    def set(self, key: str, value: int, ex: int) -> None:
        assert ex > inbound_providers.MAILGUN_MAX_AGE
        self[key] = value


@pytest.fixture
def mailgun(enabled, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "inbound_mail_mailgun_signing_key", SIGNING_KEY)
    tokens = Tokens()
    monkeypatch.setattr(inbound_providers, "_token_store", lambda: tokens)
    return tokens


def _mailgun(client, raw: bytes = b"", token: str = "t1", age: int = 0, key: str = SIGNING_KEY, **fields: str):  # noqa: S107
    stamp = str(int(time.time()) - age)
    signature = hmac.new(key.encode(), f"{stamp}{token}".encode(), hashlib.sha256).hexdigest()
    form = {"recipient": TO, "timestamp": stamp, "token": token, "signature": signature, **fields}
    if raw:
        form["body-mime"] = raw
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    return client.post("/api/inbound/mail/mailgun/mime", content=urlencode(form), headers=headers)


def test_mailgun_mail_creates_one_document_even_when_sent_twice(client, db_session, mailgun):
    _address(db_session)
    raw = _mail().replace(b"Hallo", "Grüße + 100 %".encode("latin-1"))
    assert _mailgun(client, raw).json() == {"status": "accepted", "mails": 1}
    assert _mailgun(client, raw, token="t2").json() == {"status": "ignored", "mails": 0}
    assert _count(db_session) == (1, 1)
    with open(db_session.query(InboundMail).one().raw_path, "rb") as stored:
        assert stored.read() == raw


def test_mailgun_wrong_signature_old_timestamp_and_used_token(client, db_session, mailgun):
    _address(db_session)
    assert _mailgun(client, _mail(), key="other").status_code == 401
    assert _mailgun(client, _mail(), signature="").status_code == 401
    assert _mailgun(client, _mail(), token="").status_code == 401
    assert _mailgun(client, _mail(), age=13 * 3600).status_code == 401
    assert _mailgun(client, _mail(), age=-3600).status_code == 401
    assert _count(db_session) == (0, 0)
    assert _mailgun(client, _mail()).status_code == 200
    assert _mailgun(client, _mail(message_id="<2@example.com>")).status_code == 401
    assert _count(db_session) == (1, 1)


def test_mailgun_can_repeat_a_request_that_failed(client, db_session, mailgun, monkeypatch):
    _address(db_session)
    with patch("app.services.inbound_mail.receive", side_effect=inbound_providers.TryAgain("full")):
        assert _mailgun(client, _mail()).status_code == 503
    assert _mailgun(client, _mail(), age=8 * 3600).json()["mails"] == 1
    # Without the list of used tokens nothing is taken; Mailgun sends it again.
    monkeypatch.setattr(inbound_providers, "_token_store", MagicMock(side_effect=ConnectionError))
    assert _mailgun(client, _mail(message_id="<2@example.com>"), token="t2").status_code == 503
    assert _count(db_session) == (1, 1)


@pytest.mark.parametrize(
    "fields",
    [
        {"message-headers": json.dumps([["X-Mailgun-Sflag", "Yes"]])},
        {"message-headers": json.dumps([["X-Mailgun-Spf", "SoftFail"]])},
        {"X-Mailgun-Spf": "Fail"},
    ],
)
def test_mailgun_verdicts(client, db_session, mailgun, fields):
    _address(db_session)
    raw = b"X-Mailgun-Sflag: No\r\nX-Mailgun-Spf: Pass\r\n" + _mail()  # a sender can write these
    _mailgun(client, raw, **fields)
    assert db_session.query(InboundMail).one().hold_reason == "suspicious"


def test_mailgun_without_raw_mail(client, mailgun):
    assert _mailgun(client, **{"body-plain": "Hallo"}).status_code == 400


# --- All of them ---


@pytest.mark.parametrize("provider", ["ses", "sendgrid", "mailgun/mime"])
def test_closed_without_settings(client, db_session, enabled, monkeypatch, provider):  # noqa: F811
    _address(db_session)
    if provider != "sendgrid":
        assert client.post(f"/api/inbound/mail/{provider}", content=b"{}").status_code == 503
    monkeypatch.setattr(settings, "inbound_mail_secret", None)
    monkeypatch.setattr(settings, "inbound_mail_ses_topic_arn", TOPIC)
    monkeypatch.setattr(settings, "inbound_mail_mailgun_signing_key", SIGNING_KEY)
    assert client.post(f"/api/inbound/mail/{provider}", content=b"{}").status_code == 503
