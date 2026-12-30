"""Open pages of the new interface in tests: signed in, with sample people, and in a real browser."""

import base64
import json
import mimetypes
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import itsdangerous
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, Tribe, TribeMembership, UserProfile
from app.utils.tribe_scope import DEFAULT_TENANT_ID, ensure_document_scope

STATIC = Path(__file__).resolve().parent.parent / "frontend" / "static"


def make_tribe(db: Session, tribe_id: str, people: dict[str, str], admin: str = "") -> None:
    """Create a shared Tribe with *people* (user id to name)."""
    ensure_document_scope(db, next(iter(people)))  # creates the default tenant
    db.add(Tribe(id=tribe_id, tenant_id=DEFAULT_TENANT_ID, name=tribe_id.title()))
    db.flush()
    for user_id, name in people.items():
        role = "admin" if user_id == admin else "member"
        db.add(TribeMembership(tenant_id=DEFAULT_TENANT_ID, tribe_id=tribe_id, user_id=user_id, role=role))
        db.flush()
        if db.query(UserProfile).filter_by(user_id=user_id).first() is None:
            db.add(UserProfile(user_id=user_id, display_name=name))
    db.commit()


def make_letter(db: Session, owner: str | None, title: str, tribe_id: str | None = None, **fields) -> int:
    """Create a letter that every member of *tribe_id* may see, unless ``is_private`` is set."""
    tenant, personal = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=f"hash-{title}",
        original_filename=f"{title}.pdf",
        document_title=title,
        local_filename="letter.pdf",
        file_size=10,
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe_id or personal,
        **fields,
    )
    db.add(record)
    db.commit()
    return int(record.id)


@contextmanager
def signed_in(
    client: TestClient, user_id: str, language: str = "en", interface: str = "next", tour_done: bool = True, **user
):
    """Sign *user_id* in with the new interface chosen; the setting must allow it."""
    session = {
        "user": {"sub": user_id, **user},
        "ui_interface": interface,
        "preferred_language": language,
        "ui_design": "",
        "ui_color_scheme": user.pop("scheme", ""),
        "ui_upload_diagnostics": False,
        "ui_tour_done": tour_done,
    }
    data = base64.b64encode(json.dumps(session).encode())
    client.cookies.clear()  # the app may have answered with a session of its own since the last sign-in
    client.cookies.set("session", itsdangerous.TimestampSigner(settings.session_secret).sign(data).decode())
    with patch("app.auth.get_current_user", return_value=session["user"]):
        yield client


def open_page(browser, html: str, answer: Callable | None = None, path: str = "/", **options):
    """Show *html* in a browser with the real static files.

    *answer* gets every other request as a Playwright route and returns ``True`` when it has handled it;
    everything else gets status 404.
    """
    page = browser.new_context(**options).new_page()
    problems: list[str] = []
    page.on("pageerror", lambda error: problems.append(str(error)))
    page.problems = problems

    def serve(route):
        target = route.request.url.split("app.test", 1)[-1]
        name = target.split("?", 1)[0]
        if target == path:
            route.fulfill(body=html, content_type="text/html; charset=utf-8")
        elif name.startswith("/static/"):
            file = STATIC / name.removeprefix("/static/")
            route.fulfill(body=file.read_bytes(), content_type=mimetypes.guess_type(name)[0] or "text/plain")
        elif not (answer and answer(route)):
            route.fulfill(status=404, body="{}", content_type="application/json")

    page.route("**/*", serve)
    page.goto(f"https://app.test{path}")
    return page
