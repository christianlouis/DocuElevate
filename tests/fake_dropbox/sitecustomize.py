"""Answer Dropbox requests inside the processes of ``tests/fresh_installation.py``, so that nothing leaves the machine.

Python imports this module by itself when its folder is on ``PYTHONPATH``. Uploaded files land in ``FAKE_DROPBOX``.
"""

import json
import os
from pathlib import Path

import requests

_FOLDER = Path(os.environ["FAKE_DROPBOX"])
_real_send = requests.Session.send


def _answer(body: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(body).encode()
    return response


def _send(self: requests.Session, request: requests.PreparedRequest, **options) -> requests.Response:
    url = str(request.url)
    if url.endswith("/oauth2/token"):
        return _answer({"access_token": "a", "refresh_token": "r", "expires_in": 14400, "token_type": "bearer"})
    if url.endswith("/files/upload"):
        path = json.loads(request.headers["Dropbox-API-Arg"])["path"]
        body = request.body if isinstance(request.body, bytes) else b""
        (_FOLDER / path.rsplit("/", 1)[-1]).write_bytes(body)
        moment = "2026-01-01T00:00:00Z"
        times = {"client_modified": moment, "server_modified": moment}
        return _answer(
            {"name": path, "id": "id:aaaaaaaaaaaa", "rev": "0123456789", "size": len(body), "path_display": path}
            | times
        )
    if "dropbox" in url:
        raise requests.ConnectionError(f"The fake Dropbox does not know {url}")
    return _real_send(self, request, **options)


requests.Session.send = _send
