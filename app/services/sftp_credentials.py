"""Logins for the built-in SFTP intake service (#1707).

Every account has at most one login.  The user name is random (it must not reveal the e-mail address to a scanner
display), the password is generated, shown once and stored as a bcrypt hash.  A public key can be added for
scanners and scripts that support key login.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import secrets
import string
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlparse

import paramiko
from sqlalchemy.orm import Session

from app.config import settings
from app.models import SftpCredential
from app.utils.local_auth import hash_password, verify_password
from app.utils.network import hostname_without_port

USERNAME_PREFIX = "scan-"
_USERNAME_ALPHABET = string.ascii_lowercase + string.digits
_ALLOWED_KEY_TYPES = frozenset(
    {
        "ssh-ed25519",
        "ssh-rsa",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
    }
)
_MIN_RSA_BITS = 2048
# A real bcrypt hash of a random value, so an unknown user name costs as much time as a wrong password.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


class InvalidPublicKey(ValueError):
    """The pasted text is not a supported OpenSSH public key."""


@dataclass(frozen=True)
class ConnectionInfo:
    """What a user types into a scanner."""

    host: str
    port: int


def connection_info() -> ConnectionInfo:
    """Host and port shown on the account page."""
    host = (settings.sftp_intake_public_host or "").strip()
    if not host and settings.public_base_url:
        host = urlparse(settings.public_base_url).hostname or ""
    if not host:
        host = hostname_without_port(getattr(settings, "external_hostname", "") or "") or "localhost"
    return ConnectionInfo(host=host, port=settings.sftp_intake_public_port or settings.sftp_intake_port)


def _new_username(db: Session) -> str:
    for _ in range(10):
        candidate = USERNAME_PREFIX + "".join(secrets.choice(_USERNAME_ALPHABET) for _ in range(8))
        if not db.query(SftpCredential.id).filter(SftpCredential.username == candidate).first():
            return candidate
    raise RuntimeError("Could not find a free SFTP user name")


def new_password() -> str:
    """A generated password: 24 characters, URL-safe so scanner keypads and web forms accept it."""
    return secrets.token_urlsafe(18)


def get_credential(db: Session, owner_id: str) -> SftpCredential | None:
    """The login of *owner_id*, if any."""
    return db.query(SftpCredential).filter(SftpCredential.owner_id == owner_id).first()


def create_or_rotate_password(db: Session, owner_id: str) -> tuple[SftpCredential, str]:
    """Create the login, or give it a new password. Returns the plain password for one-time display."""
    password = new_password()
    credential = get_credential(db, owner_id)
    if credential is None:
        credential = SftpCredential(owner_id=owner_id, username=_new_username(db))
        db.add(credential)
    credential.password_hash = hash_password(password)
    credential.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(credential)
    return credential, password


def parse_public_key(text: str) -> tuple[str, str]:
    """Validate one OpenSSH public key line; return ``(normalised "type base64", SHA256 fingerprint)``."""
    parts = (text or "").strip().split()
    if len(parts) < 2 or parts[0] not in _ALLOWED_KEY_TYPES:
        raise InvalidPublicKey("Paste one public key that starts with ssh-ed25519, ssh-rsa or ecdsa-sha2-…")
    try:
        blob = base64.b64decode(parts[1], validate=True)
        key = paramiko.PKey.from_type_string(parts[0], blob)
    except (binascii.Error, ValueError, paramiko.SSHException) as exc:
        raise InvalidPublicKey("This public key cannot be read.") from exc
    if key.get_name() != parts[0]:
        raise InvalidPublicKey("This public key cannot be read.")
    if isinstance(key, paramiko.RSAKey) and key.get_bits() < _MIN_RSA_BITS:
        raise InvalidPublicKey("RSA keys need at least 2048 bits.")
    return f"{parts[0]} {key.get_base64()}", key.fingerprint


def set_public_key(db: Session, owner_id: str, text: str | None) -> SftpCredential:
    """Add, replace or (with an empty *text*) remove the login's public key. Creates the login if needed."""
    parsed = parse_public_key(text) if text and text.strip() else (None, None)
    credential = get_credential(db, owner_id)
    if credential is None:
        credential = SftpCredential(owner_id=owner_id, username=_new_username(db))
        db.add(credential)
    credential.public_key, credential.public_key_fingerprint = parsed
    credential.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(credential)
    return credential


def revoke(db: Session, owner_id: str) -> bool:
    """Delete the login. Uploads already finished are still ingested."""
    credential = get_credential(db, owner_id)
    if credential is None:
        return False
    db.delete(credential)
    db.commit()
    return True


def _by_username(db: Session, username: str) -> SftpCredential | None:
    if not username or len(username) > 64:
        return None
    return db.query(SftpCredential).filter(SftpCredential.username == username).first()


def _touch(db: Session, credential: SftpCredential) -> str:
    credential.last_login_at = datetime.now(timezone.utc)
    db.commit()
    return str(credential.owner_id)


def check_password(db: Session, username: str, password: str) -> str | None:
    """Return the owner of a matching login, else ``None``. Takes the same time for unknown user names."""
    credential = _by_username(db, username)
    hashed = credential.password_hash if credential and credential.password_hash else _DUMMY_HASH
    ok = verify_password(password or "", hashed)
    if not ok or credential is None or not credential.password_hash:
        return None
    return _touch(db, credential)


def check_public_key(db: Session, username: str, key: paramiko.PKey, *, touch: bool = True) -> str | None:
    """Return the owner when *key* is the login's stored public key, else ``None``."""
    credential = _by_username(db, username)
    if credential is None or not credential.public_key:
        return None
    offered = f"{key.get_name()} {key.get_base64()}"
    if not hmac.compare_digest(offered.encode(), credential.public_key.encode()):
        return None
    return _touch(db, credential) if touch else str(credential.owner_id)
