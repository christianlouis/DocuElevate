"""Codes from an authenticator app and recovery codes for local accounts (#1710).

A password sign-in asks for the second factor once the person confirmed a first code. A passkey needs none: it checks
the person on the device. Accounts of an identity provider have their second factor there.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models import LocalUser, LocalUserPasskey, LocalUserRecoveryCode, LocalUserTotp, LoginTicket
from app.utils.branding import instance_brand
from app.utils.encryption import decrypt_value, encrypt_value

PERIOD = 30
DIGITS = 6
#: Neighbouring time steps that count as well, for clocks that are a little off.
DRIFT = 1
RECOVERY_CODES = 10
#: Letters and digits that nobody mixes up on paper.
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_RECOVERY_LENGTH = 16
#: After this many wrong codes in a row the authenticator codes rest, longer each time. Recovery codes keep working.
LOCK_AFTER = 5
_LOCK_MINUTES = 15
_MAX_LOCK_MINUTES = 60


class SecondFactorError(Exception):
    """The step is not possible. ``code`` names the reason for the page."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def totp_code(secret: str, step: int) -> str:
    """Return the code of time step *step* for a base32 *secret* (RFC 6238, SHA-1, six digits)."""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, step.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return str(number % 10**DIGITS).zfill(DIGITS)


def _matching_step(secret: str, code: str) -> int | None:
    now = int(time.time()) // PERIOD
    found = None
    for step in range(now - DRIFT, now + DRIFT + 1):
        if hmac.compare_digest(totp_code(secret, step), code):
            found = step
    return found


def _plain(code: str) -> str:
    return "".join(char for char in code.upper() if char.isalnum())


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _row(db: Session, local_user_id: int) -> LocalUserTotp | None:
    return db.query(LocalUserTotp).filter(LocalUserTotp.local_user_id == local_user_id).first()


def is_on(db: Session, local_user_id: int) -> bool:
    """Return whether a password sign-in of this account needs a second factor."""
    row = _row(db, local_user_id)
    return row is not None and row.confirmed_at is not None


def recovery_codes_left(db: Session, local_user_id: int) -> int:
    """Return how many unused recovery codes the account has."""
    return (
        db.query(LocalUserRecoveryCode)
        .filter(LocalUserRecoveryCode.local_user_id == local_user_id, LocalUserRecoveryCode.used_at.is_(None))
        .count()
    )


def start(db: Session, user: LocalUser) -> tuple[str, str]:
    """Create a secret that waits for its first code. Returns the secret and the address for the QR code."""
    row = _row(db, int(user.id))
    if row is not None and row.confirmed_at is not None:
        raise SecondFactorError("already_on")
    secret = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
    encrypted = encrypt_value(secret)
    if not encrypted or not encrypted.startswith("enc:"):
        raise SecondFactorError("no_encryption")
    if row is not None:
        db.delete(row)
        db.flush()
    db.add(LocalUserTotp(local_user_id=user.id, secret_encrypted=encrypted))
    db.commit()
    issuer = instance_brand(db).name.replace(":", " ")
    label = quote(f"{issuer}:{user.email}")
    query = urlencode({"secret": secret, "issuer": issuer, "digits": DIGITS, "period": PERIOD})
    return secret, f"otpauth://totp/{label}?{query}"


def confirm(db: Session, local_user_id: int, code: str) -> list[str]:
    """Switch the second factor on with a first code and return the recovery codes. They are shown only now."""
    row = _row(db, local_user_id)
    if row is None:
        raise SecondFactorError("not_started")
    if row.confirmed_at is not None:
        raise SecondFactorError("already_on")
    if not _check_totp(db, row, _plain(code)):
        raise SecondFactorError("wrong_code")
    db.query(LocalUserTotp).filter(LocalUserTotp.id == row.id).update(
        {LocalUserTotp.confirmed_at: datetime.now(timezone.utc)}, synchronize_session=False
    )
    return new_recovery_codes(db, local_user_id)


def new_recovery_codes(db: Session, local_user_id: int) -> list[str]:
    """Replace all recovery codes and return the new ones in readable groups."""
    codes = ["".join(secrets.choice(_ALPHABET) for _ in range(_RECOVERY_LENGTH)) for _ in range(RECOVERY_CODES)]
    db.query(LocalUserRecoveryCode).filter(LocalUserRecoveryCode.local_user_id == local_user_id).delete(
        synchronize_session=False
    )
    db.add_all(LocalUserRecoveryCode(local_user_id=local_user_id, code_hash=_hash(code)) for code in codes)
    db.commit()
    return ["-".join(code[at : at + 4] for at in range(0, _RECOVERY_LENGTH, 4)) for code in codes]


def _check_totp(db: Session, row: LocalUserTotp, code: str) -> bool:
    now = datetime.now(timezone.utc)
    if len(code) != DIGITS or not code.isdecimal():
        return False
    # Count first, in one statement: attempts in parallel must not get past the lock.
    allowed = (
        db.query(LocalUserTotp)
        .filter(LocalUserTotp.id == row.id, or_(LocalUserTotp.locked_until.is_(None), LocalUserTotp.locked_until < now))
        .update({LocalUserTotp.failed_attempts: LocalUserTotp.failed_attempts + 1}, synchronize_session=False)
    )
    db.commit()
    if allowed != 1:
        return False
    db.refresh(row)
    secret = decrypt_value(str(row.secret_encrypted)) or ""
    # A secret that cannot be decrypted (changed SESSION_SECRET) matches nothing; recovery codes still work.
    step = _matching_step(secret, code) if secret.isalnum() else None
    if step is not None:
        accepted = (
            db.query(LocalUserTotp)
            .filter(
                LocalUserTotp.id == row.id,
                or_(LocalUserTotp.last_used_step.is_(None), LocalUserTotp.last_used_step < step),
            )
            .update(
                {
                    LocalUserTotp.last_used_step: step,
                    LocalUserTotp.failed_attempts: 0,
                    LocalUserTotp.locked_until: None,
                },
                synchronize_session=False,
            )
        )
        db.commit()
        if accepted == 1:
            return True
    failed = int(row.failed_attempts)
    if failed % LOCK_AFTER == 0:
        minutes = min(_LOCK_MINUTES * failed // LOCK_AFTER, _MAX_LOCK_MINUTES)
        db.query(LocalUserTotp).filter(LocalUserTotp.id == row.id).update(
            {LocalUserTotp.locked_until: now + timedelta(minutes=minutes)}, synchronize_session=False
        )
        db.commit()
    return False


def _use_recovery_code(db: Session, local_user_id: int, code: str) -> bool:
    if len(code) != _RECOVERY_LENGTH:
        return False
    used = (
        db.query(LocalUserRecoveryCode)
        .filter(
            LocalUserRecoveryCode.local_user_id == local_user_id,
            LocalUserRecoveryCode.code_hash == _hash(code),
            LocalUserRecoveryCode.used_at.is_(None),
        )
        .update({LocalUserRecoveryCode.used_at: datetime.now(timezone.utc)}, synchronize_session=False)
    )
    db.commit()
    return used == 1


def check(db: Session, local_user_id: int, code: str) -> str | None:
    """Check a code at sign-in. Returns ``"totp"`` or ``"recovery_code"``, or ``None`` when it does not fit."""
    row = _row(db, local_user_id)
    if row is None or row.confirmed_at is None:
        return None
    plain = _plain(code)
    if _check_totp(db, row, plain):
        return "totp"
    return "recovery_code" if _use_recovery_code(db, local_user_id, plain) else None


def switch_off(db: Session, local_user_id: int) -> None:
    """Remove the authenticator app and the recovery codes. The caller commits."""
    for model in (LocalUserTotp, LocalUserRecoveryCode):
        db.query(model).filter(model.local_user_id == local_user_id).delete(synchronize_session=False)


def remove_all(db: Session, local_user_id: int) -> None:
    """Remove everything beyond the password: authenticator, recovery codes, passkeys, open steps. The caller commits."""
    switch_off(db, local_user_id)
    for model in (LocalUserPasskey, LoginTicket):
        db.query(model).filter(model.local_user_id == local_user_id).delete(synchronize_session=False)
