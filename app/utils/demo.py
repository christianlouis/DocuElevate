"""Public demo mode: throwaway accounts and replayed sample stacks (#1534).

A visitor gets an account for ``SESSION_MINUTES``.  "Scanning" a sample stack creates the finished documents from
results that were prepared when the sample letters were generated (``app/demo/stacks.json``).  Nothing here calls an
AI, OCR or storage provider.  Expired accounts are deleted with all their data.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import shutil
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import DemoAccount, FileRecord, LocalUser, UserProfile

logger = logging.getLogger(__name__)

DEMO_PREFIX = "demo-"
DEMO_DOMAIN = "demo.invalid"
SESSION_MINUTES = 60
STARTS_PER_HOUR = 5
STACKS_FILE = Path(__file__).resolve().parent.parent / "demo" / "stacks.json"

_starts: dict[str, deque[float]] = defaultdict(deque)
_lock = threading.Lock()


def is_demo_owner(owner_id: str | None) -> bool:
    """Return True for the owner id of a demo visitor."""
    return bool(owner_id) and str(owner_id).startswith(DEMO_PREFIX) and str(owner_id).endswith("@" + DEMO_DOMAIN)


def is_demo_user(user: object) -> bool:
    """Return True when a session user dict belongs to a demo visitor."""
    if not isinstance(user, dict):
        return False
    return any(is_demo_owner(user.get(key)) for key in ("sub", "id", "email"))


@lru_cache(maxsize=1)
def load_stacks() -> dict[str, dict[str, Any]]:
    """Return the prepared sample stacks by key."""
    data = json.loads(STACKS_FILE.read_text(encoding="utf-8"))
    return {stack["key"]: stack for stack in data["stacks"]}


def client_hash(client: str) -> str:
    """Hash a visitor address so it is never stored in clear text."""
    return hashlib.sha256(f"demo:{client}".encode()).hexdigest()


def start_limited(client: str, now: float | None = None) -> bool:
    """Return True when this address already started too many demos in the last hour."""
    now = time.monotonic() if now is None else now
    with _lock:
        hits = _starts[client]
        while hits and hits[0] <= now - 3600:
            hits.popleft()
        if len(hits) >= STARTS_PER_HOUR:
            return True
        hits.append(now)
        if len(_starts) > 10000:
            for key in [k for k, v in _starts.items() if not v][:5000]:
                _starts.pop(key, None)
    return False


def start_demo(db: Session, client: str, now: datetime | None = None) -> LocalUser:
    """Create a throwaway account in its own Tribe and return the user."""
    from app.utils.local_auth import hash_password
    from app.utils.tribe_scope import ensure_personal_scope

    now = now or datetime.now(timezone.utc)
    name = DEMO_PREFIX + secrets.token_hex(6)
    email = f"{name}@{DEMO_DOMAIN}"
    user = LocalUser(
        email=email,
        username=name,
        display_name="Demo",
        # Nobody knows this password: the only way in is the session created by /demo/start.
        hashed_password=hash_password(secrets.token_urlsafe(32)),
        is_active=True,
        is_admin=False,
    )
    db.add(user)
    db.add(UserProfile(user_id=email, display_name="Demo", onboarding_completed=True))
    ensure_personal_scope(db, email)
    db.add(
        DemoAccount(
            owner_id=email,
            client_hash=client_hash(client),
            expires_at=now + timedelta(minutes=SESSION_MINUTES),
        )
    )
    db.commit()
    return user


def _demo_dir(owner_id: str) -> Path:
    return Path(settings.workdir) / "demo" / owner_id.split("@", maxsplit=1)[0]


def replay_stack(db: Session, owner_id: str, key: str) -> list[dict[str, Any]]:
    """Create the finished documents of one sample stack for a demo visitor.

    The pipeline states come from the prepared file, so no AI, OCR or network call happens.  Returns one dict per
    document (id, file name, sender, kind, title) for the demo folder view.
    """
    from app.utils.tax_folder import simple_pdf
    from app.utils.tribe_scope import ensure_document_scope

    if not is_demo_owner(owner_id):
        raise ValueError("not a demo account")
    stack = load_stacks().get(key)
    if stack is None:
        raise KeyError(key)
    tenant_id, tribe_id = ensure_document_scope(db, owner_id)
    folder = _demo_dir(owner_id)
    folder.mkdir(parents=True, exist_ok=True)
    created: list[dict[str, Any]] = []
    for letter in stack["letters"]:
        lines = [str(line) for line in letter["text"]]
        pdf = simple_pdf(lines)
        name = f"{letter['filename']}.pdf"
        path = folder / f"{uuid.uuid4().hex}.pdf"
        path.write_bytes(pdf)
        metadata = {
            "filename": letter["filename"],
            "absender": letter["sender"],
            "empfaenger": letter["empfaenger"],
            "correspondent": letter["sender"],
            "kommunikationsart": letter["kommunikationsart"],
            "title": letter["title"],
            "language": "de",
            "tags": [],
        }
        record = FileRecord(
            owner_id=owner_id,
            tenant_id=tenant_id,
            tribe_id=tribe_id,
            filehash=hashlib.sha256(pdf).hexdigest(),
            original_filename=name,
            local_filename=path.name,
            original_file_path=str(path),
            processed_file_path=str(path),
            file_size=len(pdf),
            mime_type="application/pdf",
            ocr_text="\n".join(lines),
            ai_metadata=json.dumps(metadata, ensure_ascii=False),
            document_title=letter["title"],
        )
        db.add(record)
        db.flush()
        created.append(
            {
                "id": record.id,
                "filename": name,
                "sender": letter["sender"],
                "kind": letter["kommunikationsart"],
                "title": letter["title"],
                "pages": letter["pages"],
            }
        )
    db.commit()
    return created


def folder_view(db: Session, owner_id: str) -> list[dict[str, Any]]:
    """Return the files of the demo folder of one visitor, newest last."""
    rows = db.query(FileRecord).filter(FileRecord.owner_id == owner_id).order_by(FileRecord.id).all()
    result = []
    for row in rows:
        meta = json.loads(str(row.ai_metadata or "{}"))
        result.append(
            {
                "id": row.id,
                "filename": row.original_filename,
                "sender": meta.get("absender", ""),
                "kind": meta.get("kommunikationsart", ""),
                "title": row.document_title or "",
            }
        )
    return result


def _remove_account(db: Session, owner_id: str) -> None:
    from app.services.account_deletion import CONFIRMATION, delete_account

    delete_account(db, owner_id, confirmation=CONFIRMATION)
    db.query(LocalUser).filter(LocalUser.email == owner_id).delete()
    db.query(UserProfile).filter(UserProfile.user_id == owner_id).delete()
    db.query(DemoAccount).filter(DemoAccount.owner_id == owner_id).delete()
    db.commit()
    shutil.rmtree(_demo_dir(owner_id), ignore_errors=True)


def expire_demo_accounts(db: Session, now: datetime | None = None, everything: bool = False) -> int:
    """Delete expired demo accounts with all their data; with ``everything`` delete every demo account."""
    now = now or datetime.now(timezone.utc)
    query = db.query(DemoAccount)
    if not everything:
        query = query.filter(DemoAccount.expires_at <= now)
    removed = 0
    for account in query.all():
        owner = str(account.owner_id)
        try:
            _remove_account(db, owner)
            removed += 1
        except Exception:  # one broken account must not stop the cleanup of the others
            db.rollback()
            logger.exception("Could not delete demo account")
    return removed
