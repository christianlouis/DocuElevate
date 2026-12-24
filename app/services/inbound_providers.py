"""Adapters for mail providers that sign their requests: Amazon SES, SendGrid and Mailgun (#1837, #1839, #1840).

Each adapter checks the signature first and then turns the request into an
:class:`~app.services.inbound_mail.IncomingMail`. Nothing in a request decides which keys, topic or bucket are used;
they come from the settings, and without them the provider's endpoint is closed (:func:`ready`).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import io
import json
import logging
import re
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from email import message_from_bytes
from functools import lru_cache
from typing import Any
from urllib.parse import unquote_to_bytes

import requests
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.serialization import load_der_public_key
from python_multipart import parse_form
from python_multipart.exceptions import FormParserError

from app.config import settings
from app.services.inbound_mail import IncomingMail, InvalidMail

logger = logging.getLogger(__name__)

SES, SENDGRID, MAILGUN = "ses", "sendgrid", "mailgun"
PROVIDERS = (SES, SENDGRID, MAILGUN)

MAX_NOTIFICATION = 4 * 1024 * 1024  # SNS messages are far smaller; larger mails wait in S3
MAILGUN_MAX_AGE = 12 * 3600  # Mailgun repeats a request for up to eight hours
CLOCK_SKEW = 300
_TIMEOUT = (5, 15)
_TOPIC = re.compile(r"arn:aws:sns:([a-z]{2}(?:-[a-z]+)+-\d):\d{12}:[A-Za-z0-9_-]{1,256}")
_CERTIFICATE = re.compile(r"https://sns\.([a-z0-9-]+)\.amazonaws\.com/SimpleNotificationService-[0-9A-Za-z]+\.pem")
#: The signed fields of each message type, in the order Amazon puts them.
_SIGNED = {
    "Notification": ("Message", "MessageId", "Subject", "Timestamp", "TopicArn", "Type"),
    "SubscriptionConfirmation": ("Message", "MessageId", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"),
    "UnsubscribeConfirmation": ("Message", "MessageId", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"),
}


class BadSignature(RuntimeError):
    """The request does not come from the configured account of the provider."""


class TryAgain(RuntimeError):
    """Something needed to take the mail is not available right now."""


class MailTooLarge(RuntimeError):
    """The stored mail is larger than this instance accepts."""


def _setting(name: str) -> str:
    return str(getattr(settings, name) or "").strip()


def _sendgrid_key() -> ec.EllipticCurvePublicKey | None:
    """The configured public key; raises ``ValueError`` when it is unusable."""
    if not (value := _setting("inbound_mail_sendgrid_public_key")):
        return None
    key = load_der_public_key(base64.b64decode(value, validate=True))
    if not isinstance(key, ec.EllipticCurvePublicKey):
        raise ValueError("not an elliptic curve key")
    return key


def ready(provider: str) -> bool:
    """Whether everything needed to check a request of *provider* is configured."""
    if provider == SES:
        return bool(_TOPIC.fullmatch(_setting("inbound_mail_ses_topic_arn")))
    if provider == MAILGUN:
        return bool(_setting("inbound_mail_mailgun_signing_key"))
    try:
        _sendgrid_key()
    except Exception:  # noqa: BLE001 - never fall back to a weaker check because of a typing mistake
        return False
    return True


def needs_shared_secret(provider: str) -> bool:
    """Whether the shared secret is the only proof a request of *provider* carries."""
    return provider not in PROVIDERS or (provider == SENDGRID and not _setting("inbound_mail_sendgrid_public_key"))


def adapt(provider: str, body: bytes, headers: Mapping[str, str]) -> IncomingMail | None:
    """Check and read one request. ``None`` means that it is genuine but holds no mail."""
    if provider == SES:
        return from_ses(body)
    if provider == SENDGRID:
        return from_sendgrid(body, headers)
    return from_mailgun(body, headers)


# --- Amazon SES --------------------------------------------------------------------------------------------------


@lru_cache(maxsize=8)
def _signing_certificate(url: str) -> x509.Certificate:
    """Amazon's certificate at *url*, which the caller has checked."""
    try:
        with requests.get(url, timeout=_TIMEOUT, allow_redirects=False, stream=True) as response:
            content = response.raw.read(64 * 1024, decode_content=True) if response.status_code == 200 else b""
        return x509.load_pem_x509_certificate(content)
    except (requests.RequestException, OSError, ValueError) as exc:
        raise TryAgain(f"signing certificate: {type(exc).__name__}") from None


def _verified_sns(body: bytes) -> dict[str, Any]:
    """The SNS message in *body*, once its topic and its signature are checked."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise BadSignature("not JSON") from None
    topic = _setting("inbound_mail_ses_topic_arn")
    if not isinstance(data, dict) or data.get("TopicArn") != topic or data.get("Type") not in _SIGNED:
        raise BadSignature("other topic or type")
    region = topic.split(":")[3]
    url = data.get("SigningCertURL")
    found = _CERTIFICATE.fullmatch(url) if isinstance(url, str) else None
    if found is None or found[1] != region:
        raise BadSignature("certificate is not Amazon's")
    signed = ""
    for name in _SIGNED[data["Type"]]:
        value = data.get(name)
        if name == "Subject" and value is None:
            continue
        if not isinstance(value, str):
            raise BadSignature(f"{name} is missing")
        signed += f"{name}\n{value}\n"
    algorithm = {"1": hashes.SHA1(), "2": hashes.SHA256()}.get(str(data.get("SignatureVersion")))  # noqa: S303
    certificate = _signing_certificate(found[0])
    key = certificate.public_key()
    now = datetime.now(timezone.utc)
    if not certificate.not_valid_before_utc <= now <= certificate.not_valid_after_utc:
        _signing_certificate.cache_clear()
        raise BadSignature("certificate is not valid now")
    if algorithm is None or not isinstance(key, rsa.RSAPublicKey):
        raise BadSignature("unknown signature version")
    try:
        signature = base64.b64decode(str(data.get("Signature")), validate=True)
        key.verify(signature, signed.encode(), padding.PKCS1v15(), algorithm)
    except (binascii.Error, ValueError, InvalidSignature):
        raise BadSignature("wrong signature") from None
    return data


def _confirm_subscription(data: dict[str, Any]) -> None:
    region = str(data["TopicArn"]).split(":")[3]
    url = str(data["SubscribeURL"])
    if not url.startswith(f"https://sns.{region}.amazonaws.com/?"):
        raise BadSignature("subscription is not Amazon's")
    try:
        response = requests.get(url, timeout=_TIMEOUT, allow_redirects=False)
    except requests.RequestException as exc:
        raise TryAgain(f"subscription: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise TryAgain(f"subscription: HTTP {response.status_code}")
    logger.info("SNS subscription for incoming mail confirmed")


def _mail_from_s3(action: dict[str, Any], region: str) -> bytes:
    """Read the stored mail. The bucket is the configured one, whatever the notification says."""
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError

    bucket, key = _setting("inbound_mail_ses_bucket"), action.get("objectKey")
    if not bucket or action.get("bucketName") != bucket or not isinstance(key, str) or not key:
        logger.error("Mail in S3 not read: INBOUND_MAIL_SES_BUCKET is missing or names another bucket")
        raise InvalidMail("not in the configured bucket")
    limit = settings.inbound_mail_max_mb * 1024 * 1024
    try:
        client = boto3.client(
            "s3",
            region_name=region,
            aws_access_key_id=settings.aws_access_key_id or None,
            aws_secret_access_key=settings.aws_secret_access_key or None,
        )
        stored = client.get_object(Bucket=bucket, Key=key)
        if int(stored["ContentLength"]) > limit:
            raise MailTooLarge
        return bytes(stored["Body"].read())
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code"))
        if code == "NoSuchKey":
            raise InvalidMail("no longer in the bucket") from None
        raise TryAgain(f"S3: {code}") from None
    except BotoCoreError as exc:
        raise TryAgain(f"S3: {type(exc).__name__}") from None


def _ses_doubts(receipt: dict[str, Any]) -> bool:
    """Whether SES calls the mail spam or a virus, or could not confirm its sender."""

    def verdict(name: str) -> str:
        row = receipt.get(f"{name}Verdict")
        return str(row.get("status")).upper() if isinstance(row, dict) else ""

    if verdict("spam") == "FAIL" or verdict("virus") in {"FAIL", "PROCESSING_FAILED"}:
        return True
    if verdict("dmarc") in {"PASS", "FAIL"}:
        return verdict("dmarc") == "FAIL"
    # No DMARC result, usually because the sender's domain has no policy: then SPF or DKIM has to confirm the mail.
    return "PASS" not in (verdict("spf"), verdict("dkim"))


def from_ses(body: bytes) -> IncomingMail | None:
    """Read a notification of an SES receipt rule, delivered by SNS; also confirms the subscription."""
    data = _verified_sns(body)
    if data["Type"] == "SubscriptionConfirmation":
        _confirm_subscription(data)
        return None
    if data["Type"] != "Notification":
        return None
    try:
        event = json.loads(data["Message"])
    except (ValueError, RecursionError):
        raise InvalidMail("not an SES notification") from None
    if not isinstance(event, dict) or event.get("notificationType") != "Received":
        return None  # for example the test message SES sends when the rule is created
    receipt, mail = event.get("receipt"), event.get("mail")
    action = receipt.get("action") if isinstance(receipt, dict) else None
    if not isinstance(receipt, dict) or not isinstance(action, dict) or not isinstance(mail, dict):
        raise InvalidMail("not an SES notification")
    if action.get("type") == "S3":
        raw = _mail_from_s3(action, str(data["TopicArn"]).split(":")[3])
    else:
        content = event.get("content")
        if not isinstance(content, str) or not content:
            raise InvalidMail("notification without the mail")
        raw = content.encode("utf-8", "replace")
        if str(action.get("encoding")).upper() == "BASE64":
            try:
                raw = base64.b64decode(content, validate=True)
            except (binascii.Error, ValueError):
                raise InvalidMail("mail is not valid base64") from None
    recipients = receipt.get("recipients")
    message_id = mail.get("messageId")
    return IncomingMail(
        provider=SES,
        raw=raw,
        recipients=[r for r in recipients if isinstance(r, str)] if isinstance(recipients, list) else [],
        fallback_id=message_id if isinstance(message_id, str) else None,
        suspicious=_ses_doubts(receipt),
    )


# --- Forms -------------------------------------------------------------------------------------------------------


def _form(body: bytes, headers: Mapping[str, str]) -> dict[str, bytes]:
    """The text fields of a form as bytes: a raw mail can hold several character sets. Files are left out."""
    content_type = headers.get("content-type", "")
    fields: dict[str, bytes] = {}
    if content_type.split(";")[0].strip().lower() == "application/x-www-form-urlencoded":
        for pair in body.split(b"&"):
            name, _, value = pair.partition(b"=")
            key = unquote_to_bytes(name.replace(b"+", b" ")).decode("utf-8", "replace")
            fields.setdefault(key, unquote_to_bytes(value.replace(b"+", b" ")))
        return fields

    def keep(found: Any) -> None:
        fields.setdefault((found.field_name or b"").decode("utf-8", "replace"), found.value or b"")

    try:
        parse_form({"Content-Type": content_type.encode("latin-1")}, io.BytesIO(body), keep, lambda _file: None)
    except (FormParserError, ValueError):
        raise InvalidMail("not a readable form") from None
    return fields


def _field(fields: dict[str, bytes], name: str) -> str:
    return fields.get(name, b"").decode("utf-8", "replace").strip()


# --- SendGrid ----------------------------------------------------------------------------------------------------


def from_sendgrid(body: bytes, headers: Mapping[str, str]) -> IncomingMail:
    """Read a request of SendGrid's Inbound Parse webhook with "POST the raw, full MIME message"."""
    if key := _sendgrid_key():
        stamp = headers.get("x-twilio-email-event-webhook-timestamp", "")
        try:
            signature = base64.b64decode(headers.get("x-twilio-email-event-webhook-signature", ""), validate=True)
            key.verify(signature, stamp.encode() + body, ec.ECDSA(hashes.SHA256()))
        except (binascii.Error, ValueError, InvalidSignature):
            raise BadSignature("wrong signature") from None
    fields = _form(body, headers)
    if not fields.get("email"):
        logger.error('SendGrid sent no raw mail: switch on "POST the raw, full MIME message" in its settings')
        raise InvalidMail("no raw mail")
    try:
        envelope = json.loads(_field(fields, "envelope"))
        recipients = [r for r in envelope["to"] if isinstance(r, str)]
    except (ValueError, KeyError, TypeError, RecursionError):
        raise InvalidMail("no envelope") from None
    verdict = [("X-Spam-Score", _field(fields, "spam_score")), ("Received-SPF", _field(fields, "SPF"))]
    return IncomingMail(provider=SENDGRID, raw=fields["email"], recipients=recipients, verdict_headers=verdict)


# --- Mailgun -----------------------------------------------------------------------------------------------------


def _token_store() -> Any:
    import redis

    return redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)


def _token_key(token: str) -> str:
    return f"inbound-mail:mailgun:{hashlib.sha256(token.encode()).hexdigest()}"


def _token_seen(token: str) -> bool:
    try:
        return bool(_token_store().exists(_token_key(token)))
    except Exception as exc:  # noqa: BLE001 - without the check nothing is taken; Mailgun sends it again
        raise TryAgain(f"used tokens: {type(exc).__name__}") from None


def remember(incoming: IncomingMail) -> None:
    """Refuse the token of *incoming* from now on. Called once the mail is stored, so a failed attempt can repeat."""
    if not incoming.once_token:
        return
    try:
        _token_store().set(_token_key(incoming.once_token), 1, ex=MAILGUN_MAX_AGE + 2 * CLOCK_SKEW)
    except Exception as exc:  # noqa: BLE001 - the Message-ID still keeps the same mail from arriving twice
        logger.warning("Token of a Mailgun request not kept: %s", type(exc).__name__)


def from_mailgun(body: bytes, headers: Mapping[str, str]) -> IncomingMail:
    """Read a request of a Mailgun route whose address ends in ``mime``."""
    try:
        fields = _form(body, headers)
    except InvalidMail:
        raise BadSignature("no signature") from None
    stamp, token = _field(fields, "timestamp"), _field(fields, "token")
    key = _setting("inbound_mail_mailgun_signing_key")
    expected = hmac.new(key.encode(), f"{stamp}{token}".encode(), hashlib.sha256).hexdigest()
    if not token or not hmac.compare_digest(_field(fields, "signature").encode(), expected.encode()):
        raise BadSignature("wrong signature")
    if not re.fullmatch(r"[0-9]{1,12}", stamp) or not -MAILGUN_MAX_AGE <= int(stamp) - time.time() <= CLOCK_SKEW:
        raise BadSignature("too old")
    if _token_seen(token):
        raise BadSignature("token was used before")
    raw = fields.get("body-mime")
    if not raw:
        logger.error('Mailgun sent no raw mail: the address in the route has to end in "/mime"')
        raise InvalidMail("no raw mail")
    # Any place that calls the mail bad counts, so a sender cannot whitewash it with headers of their own.
    rows = [(name, str(value)) for name, value in message_from_bytes(raw).items()]
    try:
        rows += [(str(name), str(value)) for name, value in json.loads(_field(fields, "message-headers") or "[]")]
    except (ValueError, TypeError, RecursionError):
        raise InvalidMail("unreadable headers") from None
    rows += [(name, _field(fields, name)) for name in fields if name.lower().startswith("x-mailgun-")]
    names = {"x-mailgun-sflag": "X-Spam-Flag", "x-mailgun-spf": "Received-SPF"}
    verdict = [(names[name.lower()], value) for name, value in rows if name.lower() in names]
    return IncomingMail(
        provider=MAILGUN,
        raw=raw,
        recipients=_field(fields, "recipient").split(","),
        verdict_headers=verdict,
        once_token=token,
    )
