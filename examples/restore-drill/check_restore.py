"""Check the restored copy: isolation, credentials, local sign-in and ten documents through the API.

Runs inside the drill API container. It changes the restored database only (a throwaway password
and API token) and prints counts, never names, credentials or contents.
"""

import hashlib
import io
import json
import logging
import re
import secrets
import socket
import sys

sys.path.insert(0, "/app")
logging.disable(logging.CRITICAL)

import httpx  # noqa: E402
from pypdf import PdfReader  # noqa: E402

from app.api.api_tokens import generate_api_token, hash_token  # noqa: E402
from app.config import settings  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models import ApiToken, FileRecord, LocalUser, UserIntegration  # noqa: E402
from app.utils.encryption import decrypt_value  # noqa: E402
from app.utils.local_auth import hash_password  # noqa: E402

BASE = "http://localhost:8000"
failures: list[str] = []


def check(name: str, passed: bool, detail: object = "") -> None:
    """Print one result and remember failures."""
    print("ok  " if passed else "FAIL", name, detail)
    if not passed:
        failures.append(name)


def main(blocked_targets: list[str]) -> None:
    """Run all checks. *blocked_targets* are host:port pairs that must be unreachable."""
    if "@drill-db:" not in settings.database_url:
        sys.exit("This is not the restored copy")
    for target in ["1.1.1.1:443", *blocked_targets]:
        host, port = target.rsplit(":", 1)
        try:
            socket.create_connection((host, int(port)), 4).close()
            check("blocked connection", False, target)
        except OSError:
            check("blocked connection", True)

    db = SessionLocal()
    good = bad = 0
    encrypted = UserIntegration.credentials.like("enc:%")
    for (value,) in db.query(UserIntegration.credentials).filter(encrypted):
        try:
            decoded = json.loads(decrypt_value(value) or "")
            good, bad = (good + 1, bad) if isinstance(decoded, dict) and decoded else (good, bad + 1)
        except Exception:  # noqa: BLE001 - only the count matters, the text could hold secrets
            bad += 1
    check("integration credentials decrypt", good > 0 and bad == 0, f"{good} good, {bad} bad")

    user = db.query(LocalUser).filter(LocalUser.is_active.is_(True)).first()
    if user is None:
        check("local sign-in", False, "no active local account")
    else:
        password = secrets.token_urlsafe(24)
        user.hashed_password = hash_password(password)
        db.commit()
        # The session cookie is only sent over HTTPS, so carry it by hand on this loopback connection.
        cookies: dict[str, str] = {}

        def call(method: str, path: str, **kwargs: object) -> httpx.Response:
            header = {"Cookie": "; ".join(f"{k}={v}" for k, v in cookies.items())}
            response = httpx.request(method, BASE + path, headers=header, timeout=60, **kwargs)
            for item in response.headers.get_list("set-cookie"):
                key, value = item.split(";")[0].split("=", 1)
                cookies[key] = value
            return response

        for candidate, expected in (("wrong", False), (password, True)):
            token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', call("GET", "/login").text)
            form = {"username": user.username, "password": candidate, "csrf_token": token[1] if token else ""}
            call("POST", "/auth", data=form)
            signed_in = call("GET", "/api/auth/whoami").status_code == 200
            check(f"sign-in with {'right' if expected else 'wrong'} password", signed_in is expected)

    # Any owner with originals and processed files will do. The token stays in this copy.
    owned = (FileRecord.original_file_path.isnot(None), FileRecord.processed_file_path.isnot(None))
    owner = db.query(FileRecord.owner_id).filter(FileRecord.owner_id.isnot(None), *owned).first()[0]
    token = generate_api_token()
    db.add(ApiToken(owner_id=owner, name="restore-drill", token_hash=hash_token(token), token_prefix=token[:12]))
    db.commit()
    client = httpx.Client(base_url=BASE, headers={"Authorization": f"Bearer {token}"}, timeout=60)
    listing = client.get("/api/files")
    check("document list", listing.status_code == 200, listing.json()["pagination"]["total"])
    with open("/tmp/sample_ids.txt", encoding="utf-8") as handle:
        sample = [int(line) for line in handle if line.strip()]
    passed = 0
    for file_id in secrets.SystemRandom().sample(sample, min(10, len(sample))):
        expected_hash = db.query(FileRecord.filehash).filter(FileRecord.id == file_id).scalar()
        original = client.get(f"/api/files/{file_id}/download", params={"version": "original"})
        processed = client.get(f"/api/files/{file_id}/download", params={"version": "processed"})
        try:
            PdfReader(io.BytesIO(processed.content)).pages[-1].extract_text()
            passed += original.status_code == 200 and hashlib.sha256(original.content).hexdigest() == expected_hash
        except Exception:  # noqa: BLE001 - counted as not passed
            print("     document", file_id, original.status_code, processed.status_code)
    check("documents opened", passed == min(10, len(sample)), f"{passed} of {min(10, len(sample))}")
    found = client.get("/api/search", params={"q": "rechnung"})
    check("full-text search", found.status_code == 200 and bool(found.json().get("results")))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main(sys.argv[1:])
