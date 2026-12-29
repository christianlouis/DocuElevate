"""Serve the app of a ``TestClient`` on a local port, so that a browser can use it with service workers and uploads.

The browser talks to the same app, database and signed-in user as the test. WebSockets are not passed on.
"""

import itertools
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

logger = logging.getLogger(__name__)

# The test client has read the answer completely and unpacked it.
_OWN_HEADERS = {"content-length", "content-encoding", "transfer-encoding", "connection", "set-cookie"}


@contextmanager
def live_app(client: TestClient) -> Iterator[str]:
    """Yield the address of a server that hands every request to *client*, one at a time.

    A page may still be loading when the test ends. No request reaches *client* after this block: one that is
    running while the client shuts down can block it for good.

    The log says when a connection opens, when its request arrives and when it is answered. Together with the
    requests that ``tests/browser.py`` reports as unanswered, it shows on which side a request got lost.
    """
    numbers = itertools.count(1)
    lock = threading.Lock()
    over = threading.Event()

    class Bridge(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.number, self.opened = next(numbers), time.monotonic()
            self.note("connected")

        def note(self, what: str) -> None:
            """Log what happens on this connection and how many milliseconds after it was opened."""
            logger.info("Connection %d +%d ms: %s", self.number, (time.monotonic() - self.opened) * 1000, what)

        def _pass_on(self) -> None:
            self.note(f"{self.command} {self.path.partition('?')[0]} arrived")
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "connection", "cookie")}
            if headers.get("Upgrade"):
                self.send_error(501)
                return
            with lock:
                if over.is_set():
                    self.close_connection = True
                    return
                answer = client.request(self.command, self.path, content=body, headers=headers, follow_redirects=False)
            self.send_response(answer.status_code)
            for name, value in answer.headers.items():
                if name.lower() not in _OWN_HEADERS:
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(answer.content)))
            self.end_headers()
            self.wfile.write(answer.content)
            self.note(f"answered with {answer.status_code}")

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _pass_on  # noqa: N815 - names given by the base class

        def log_message(self, *args) -> None:
            """Keep the test output quiet."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Bridge)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        with lock:  # waits for the request that is running
            over.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
