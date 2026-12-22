#!/usr/bin/env python3
"""Smoke test for the DocuElevate lite (one-container) image.

Starts nothing by itself: run the container first, for example

    docker run -d --name delite -p 8000:8000 -v delite:/data docuelevate:lite
    python scripts/lite_smoke_test.py --password "$(docker exec delite cat /data/secrets/admin_password)"

The script waits for readiness, signs in as the bootstrap admin, uploads a
one-page PDF and waits until processing is completed and the text was extracted.
It needs only ``requests`` and ``reportlab`` (``pip install requests reportlab``).
"""

from __future__ import annotations

import argparse
import io
import re
import sys
import time
from typing import Any

import requests
from reportlab.pdfgen import canvas

_CSRF_PATTERNS = (
    re.compile(r'name="csrf-token" content="([^"]+)"'),
    re.compile(r'name="csrf_token" value="([^"]+)"'),
)


def _csrf(html: str) -> str:
    """Return the CSRF token rendered into a page."""
    for pattern in _CSRF_PATTERNS:
        match = pattern.search(html)
        if match:
            return match.group(1)
    raise RuntimeError("no CSRF token found in page")


def _sample_pdf(number: str) -> bytes:
    """Build a small text PDF with a number of its own, so a second run is not taken for a duplicate."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer)
    pdf.drawString(72, 750, f"Stadtwerke Musterstadt - Rechnung Nr. {number} vom 20.12.2026")
    pdf.drawString(72, 730, "Betrag: 42,00 EUR")
    pdf.save()
    return buffer.getvalue()


def _files(session: requests.Session, base: str) -> list[dict[str, Any]]:
    """Return the newest files of the signed-in user."""
    listing = session.get(f"{base}/api/files", params={"per_page": 10}, timeout=10).json()
    return listing.get("files") or listing.get("items") or []


def main() -> int:
    """Run the smoke test and return a process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--username", default="admin")
    parser.add_argument("--password", required=True)
    parser.add_argument("--timeout", type=int, default=300, help="seconds to wait in total")
    parser.add_argument(
        "--expect-files", type=int, default=0, help="files that must already be there, to check that data survived"
    )
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    deadline = time.monotonic() + args.timeout
    session = requests.Session()
    session.trust_env = False  # never send local traffic through a proxy

    while True:
        try:
            if session.get(f"{base}/api/diagnostic/healthz/ready", timeout=5).ok:
                break
        except requests.RequestException:
            pass
        if time.monotonic() > deadline:
            print("FAIL: container never became ready")
            return 1
        time.sleep(3)
    print("ok: ready")

    login_page = session.get(f"{base}/login", timeout=10)
    response = session.post(
        f"{base}/auth",
        data={"username": args.username, "password": args.password, "csrf_token": _csrf(login_page.text)},
        allow_redirects=False,
        timeout=10,
    )
    if response.status_code not in (302, 303) or "/login" in response.headers.get("location", ""):
        print(f"FAIL: sign-in returned {response.status_code} {response.headers.get('location')}")
        return 1
    print("ok: signed in")

    known = {item["id"] for item in _files(session, base)}
    if len(known) < args.expect_files:
        print(f"FAIL: expected at least {args.expect_files} files from an earlier run, found {len(known)}")
        return 1
    print(f"ok: {len(known)} files from earlier runs")

    number = str(time.time_ns())
    token = _csrf(session.get(f"{base}/upload", timeout=10).text)
    response = session.post(
        f"{base}/api/ui-upload",
        files={"file": ("smoke-test.pdf", _sample_pdf(number), "application/pdf")},
        headers={"X-CSRF-Token": token},
        timeout=60,
    )
    if not response.ok:
        print(f"FAIL: upload returned {response.status_code}: {response.text[:300]}")
        return 1
    print(f"ok: uploaded ({response.status_code})")

    while time.monotonic() < deadline:
        for item in _files(session, base):
            if item["id"] in known:
                continue
            detail = session.get(f"{base}/api/files/{item['id']}", timeout=10).json()
            status = detail.get("processing_status") or {}
            if status.get("has_errors"):
                print(f"FAIL: processing reported errors: {status}")
                return 1
            if status.get("status") == "completed" and number in (detail.get("text_excerpt") or ""):
                print(f"ok: file {item['id']} processed, text extracted")
                return 0
        # Shorter than the 5 seconds after which uvicorn closes an idle connection, so no request meets a closing one.
        time.sleep(2)
    print("FAIL: document was not processed in time")
    return 1


if __name__ == "__main__":
    sys.exit(main())
