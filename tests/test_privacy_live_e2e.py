"""Private documents against a running server with real search services and a real browser (#1147).

``test_privacy_matrix.py`` proves the routes with mocked search. This module proves the parts that need the real
thing: Meilisearch and Qdrant with their own filters, the document chat, and the pages Christian and Julia click.

The search services come from ``PRIVACY_E2E_MEILI_URL`` and ``PRIVACY_E2E_QDRANT_URL`` when set, otherwise from
Docker (testcontainers). Without either the module is skipped, like the other ``e2e`` tests::

    pytest tests/test_privacy_live_e2e.py --no-cov -q
"""

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import requests

pytestmark = [pytest.mark.e2e, pytest.mark.requires_docker]

ROOT = Path(__file__).resolve().parent.parent
MEILI_KEY = "privacy-e2e-master-key"
_AI_PROMPTS: list[str] = []


def _vector(text: str) -> list[float]:
    """Bag of words as a vector: texts that share a word are similar, all others are not."""
    vector = [0.01] * 256
    for word in re.findall(r"\w+", text.lower()):
        vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % 256] += 1.0
    return vector


class _StubAI(BaseHTTPRequestHandler):
    """OpenAI-compatible endpoint. The chat answer repeats the prompt, so a leak shows up in the answer."""

    def do_POST(self) -> None:  # noqa: N802 - name is given by http.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/embeddings"):
            texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
            data = [{"object": "embedding", "index": i, "embedding": _vector(t)} for i, t in enumerate(texts)]
            answer: dict[str, Any] = {"object": "list", "model": body["model"], "data": data}
            answer["usage"] = {"prompt_tokens": 1, "total_tokens": 1}
        else:
            prompt = "\n".join(str(message["content"]) for message in body["messages"])
            _AI_PROMPTS.append(prompt)
            message = {"role": "assistant", "content": f"[1] {prompt}"}
            choice = {"index": 0, "finish_reason": "stop", "message": message}
            answer = {"id": "x", "object": "chat.completion", "created": 1, "model": body["model"], "choices": [choice]}
        raw = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args: Any) -> None:
        """Keep the test output quiet."""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for(url: str, process: subprocess.Popen | None = None, seconds: int = 90) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            break
        try:
            if requests.get(url, timeout=2).status_code < 500:
                return
        except requests.RequestException:
            pass
        time.sleep(0.3)
    pytest.fail(f"{url} did not answer")


@pytest.fixture(scope="module")
def search_services() -> Iterator[tuple[str, str]]:
    """Addresses of a real Meilisearch and a real Qdrant."""
    meili, qdrant = os.environ.get("PRIVACY_E2E_MEILI_URL"), os.environ.get("PRIVACY_E2E_QDRANT_URL")
    if meili and qdrant:
        yield meili, qdrant
        return
    containers = pytest.importorskip("testcontainers.core.container")
    images = re.findall(
        r"image: (getmeili/meilisearch:\S+|qdrant/qdrant:\S+)", (ROOT / "docker-compose.yaml").read_text()
    )
    started: list[Any] = []
    urls: dict[str, str] = {}
    try:
        for image in images:
            name, port = ("meili", 7700) if "meilisearch" in image else ("qdrant", 6333)
            try:
                container = containers.DockerContainer(image).with_exposed_ports(port)
                if name == "meili":
                    container = container.with_env("MEILI_MASTER_KEY", MEILI_KEY)
                container.start()
            except Exception as exc:  # noqa: BLE001 - docker raises many types when it is not there
                pytest.skip(f"Docker is not available: {type(exc).__name__}")
            started.append(container)
            urls[name] = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(port)}"
        _wait_for(f"{urls['meili']}/health")
        _wait_for(f"{urls['qdrant']}/readyz")
        yield urls["meili"], urls["qdrant"]
    finally:
        for container in started:
            container.stop()


@pytest.fixture(scope="module")
def server(search_services: tuple[str, str], tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Base URL of a DocuElevate process with its own database and its own search indexes."""
    workdir = tmp_path_factory.mktemp("privacy-live")
    stub = ThreadingHTTPServer(("127.0.0.1", 0), _StubAI)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    port, run = _free_port(), uuid4().hex[:8]
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{workdir}/app.db",
        "WORKDIR": str(workdir),
        "AUTH_ENABLED": "True",
        "MULTI_USER_ENABLED": "True",
        "ADMIN_USERNAME": "operator",
        "ADMIN_PASSWORD": "operator-password-of-the-test",
        "SESSION_SECRET": "privacy-e2e-session-secret-with-more-than-32-characters",
        "EXTERNAL_HOSTNAME": f"127.0.0.1:{port}",
        "DEFAULT_LANGUAGE": "en",
        "ENABLE_SEARCH": "True",
        "MEILISEARCH_URL": search_services[0],
        "MEILISEARCH_API_KEY": MEILI_KEY,
        "MEILISEARCH_INDEX_NAME": f"privacy-{run}",
        "VECTOR_INDEX_ENABLED": "True",
        "VECTOR_INDEX_URL": search_services[1],
        "VECTOR_INDEX_COLLECTION": f"privacy-{run}",
        "AI_PROVIDER": "openai",
        "OPENAI_API_KEY": "stub",
        "OPENAI_BASE_URL": f"http://127.0.0.1:{stub.server_port}/v1",
        "FEATURE_DOCUMENT_CHAT": "True",
        "FEATURE_SHARING": "True",
        "RATE_LIMIT_AUTH": "100/minute",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    }
    log = workdir / "server.log"
    with log.open("w") as output:
        process = subprocess.Popen(  # noqa: S603 - fixed command
            [sys.executable, "-m", "tests.live_privacy_app", str(port)],
            cwd=ROOT,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        base = f"http://127.0.0.1:{port}"
        try:
            _wait_for(f"{base}/login", process)
        except BaseException:
            process.kill()
            print(log.read_text()[-5000:])
            raise
        yield base
        process.terminate()
        process.wait(timeout=20)
    stub.shutdown()


class Member:
    """A signed-in person who uses the API like the web pages do."""

    def __init__(self, base: str, name: str) -> None:
        from tests.live_privacy_app import PASSWORD

        self.base = base
        self.http = requests.Session()
        self.http.trust_env = False
        answer = self.http.post(
            f"{base}/auth",
            data={"username": name, "password": PASSWORD, "csrf_token": self._token("/login")},
            allow_redirects=False,
            timeout=30,
        )
        assert answer.status_code == 302 and "error" not in answer.headers["location"], answer.headers
        self.token = self._token("/files")

    def _token(self, path: str) -> str:
        page = self.http.get(f"{self.base}{path}", timeout=30)
        found = re.search(r'name="csrf-?_?token" (?:content|value)="([^"]+)"', page.text)
        assert found, f"no CSRF token on {path}: {page.status_code}"
        return found.group(1)

    def call(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        headers = {"X-CSRF-Token": self.token}
        return self.http.request(method, f"{self.base}{path}", headers=headers, timeout=60, **kwargs)

    def file_ids(self) -> dict[str, int]:
        files = self.call("GET", "/api/files?per_page=100").json()["files"]
        return {f["original_filename"].removesuffix(".pdf"): f["id"] for f in files}

    def surfaces(self, word: str) -> dict[str, str]:
        """Everything the search surfaces answer for *word*, per surface."""
        surfaces = {
            "file list": self.call("GET", "/api/files?per_page=100"),
            "files page": self.call("GET", f"/files?search={word}"),
            "vector search": self.call("POST", "/api/knowledge/search", json={"query": word, "limit": 20}),
            "document chat": self.call("POST", "/api/knowledge/chat", json={"message": word}),
        }
        for mode in ("keyword", "semantic", "hybrid"):
            surfaces[f"{mode} search"] = self.call("GET", f"/api/search?q={word}&mode={mode}")
        for name, answer in surfaces.items():
            assert answer.status_code == 200, f"{name}: {answer.status_code} {answer.text[:300]}"
        return {name: answer.text for name, answer in surfaces.items()}

    def finds(self, key: str, word: str) -> set[str]:
        """Names of the surfaces that show the document *key*, by its file name or its title."""
        return {n for n, text in self.surfaces(word).items() if f"{key}.pdf" in text or f"Titel {key}" in text}


@pytest.fixture(scope="module")
def christian(server: str) -> Member:
    return Member(server, "christian")


@pytest.fixture(scope="module")
def julia(server: str) -> Member:
    return Member(server, "julia")


@pytest.fixture(scope="module")
def stranger(server: str) -> Member:
    return Member(server, "stranger")


# "semantic" ranks cached document vectors, which the seed does not write.
SHOWS = {"file list", "files page", "vector search", "document chat", "keyword search", "hybrid search"}


class TestSearchServices:
    def test_visible_in_the_tribe_and_nowhere_else(self, christian: Member, julia: Member, stranger: Member) -> None:
        assert christian.finds("flight", "zebraflug") == SHOWS
        assert julia.finds("flight", "zebraflug") == SHOWS
        assert stranger.finds("flight", "zebraflug") == set()
        assert christian.finds("stranger", "zebrafremd") == set()

    def test_private_leaves_both_indexes_at_once_and_comes_back(self, christian: Member, julia: Member) -> None:
        lab = christian.file_ids()["lab"]
        assert julia.finds("lab", "zebralabor") == SHOWS
        before = christian.call("GET", f"/api/files/{lab}").json()
        assert christian.call("PUT", f"/api/files/{lab}/privacy", json={"is_private": True}).status_code == 200

        # Julia is Tribe admin and instance admin. Neither right shows the document.
        _AI_PROMPTS.clear()
        assert julia.finds("lab", "zebralabor") == set()
        assert not [p for p in _AI_PROMPTS if "Laborbericht" in p]
        assert "lab" not in julia.file_ids()
        assert julia.call("GET", f"/api/files/{lab}").status_code in (403, 404)
        assert julia.call("PUT", f"/api/files/{lab}/privacy", json={"is_private": False}).status_code in (403, 404)
        assert christian.finds("lab", "zebralabor") == SHOWS

        after = christian.call("GET", f"/api/files/{lab}").json()
        for field in ("owner_id", "tribe_id", "local_filename", "original_filename"):
            assert before.get("file", before).get(field) == after.get("file", after).get(field)
        assert christian.call("PUT", f"/api/files/{lab}/privacy", json={"is_private": False}).status_code == 200
        assert julia.finds("lab", "zebralabor") == SHOWS

    def test_vector_filter_alone_hides_the_private_document(
        self, christian: Member, julia: Member, search_services: tuple[str, str]
    ) -> None:
        """The flag is in the Qdrant payload itself, not only in the check against the database afterwards."""
        lab = christian.file_ids()["lab"]
        collections = requests.get(f"{search_services[1]}/collections", timeout=10).json()["result"]["collections"]

        def flags() -> set[bool]:
            found: set[bool] = set()
            for name in (c["name"] for c in collections if c["name"].startswith("privacy-")):
                body = {"filter": {"must": [{"key": "document_id", "match": {"value": lab}}]}, "with_payload": True}
                answer = requests.post(f"{search_services[1]}/collections/{name}/points/scroll", json=body, timeout=10)
                found |= {point["payload"]["is_private"] for point in answer.json()["result"]["points"]}
            return found

        assert False in flags()
        christian.call("PUT", f"/api/files/{lab}/privacy", json={"is_private": True})
        try:
            assert True in flags()
        finally:
            christian.call("PUT", f"/api/files/{lab}/privacy", json={"is_private": False})

    def test_selected_person_and_external_link(self, christian: Member, stranger: Member, server: str) -> None:
        shared = christian.file_ids()["shared"]
        body = {"shared_with_user_id": "stranger@example.com", "role": "viewer"}
        assert christian.call("POST", f"/api/files/{shared}/shares", json=body).status_code == 201
        assert stranger.finds("shared", "zebragarage") == SHOWS
        assert stranger.finds("flight", "zebraflug") == set()

        link = christian.call("POST", "/api/shared-links/", json={"file_id": shared, "expires_in_hours": 1})
        assert link.status_code == 201, link.text
        info = f"{server}/api/share/{link.json()['token']}/info"
        assert requests.get(info, timeout=10).json()["is_valid"] is True
        # Private closes the share and the link.
        assert christian.call("PUT", f"/api/files/{shared}/privacy", json={"is_private": True}).status_code == 200
        assert stranger.finds("shared", "zebragarage") == set()
        closed = requests.get(info, timeout=10)
        assert closed.status_code >= 400 or closed.json()["is_valid"] is False

    def test_without_sign_in(self, server: str) -> None:
        for path in ("/api/files", "/api/search?q=zebraflug", "/files"):
            answer = requests.get(f"{server}{path}", timeout=10)
            assert "flight.pdf" not in answer.text


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    """Chromium of the installed Playwright, or the one ``PRIVACY_E2E_CHROMIUM`` points to."""
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as playwright:
        try:
            chromium = playwright.chromium.launch(executable_path=os.environ.get("PRIVACY_E2E_CHROMIUM"))
        except sync_api.Error as exc:
            pytest.skip(f"No browser for Playwright: {type(exc).__name__}")
        yield chromium
        chromium.close()


class TestBrowser:
    """Christian and Julia, each in an own browser window."""

    @staticmethod
    def _sign_in(browser: Any, server: str, name: str) -> Any:
        from tests.live_privacy_app import PASSWORD

        page = browser.new_context(locale="en-US").new_page()
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto(f"{server}/login")
        page.fill("#username", name)
        page.fill("#password", PASSWORD)
        page.press("#password", "Enter")
        page.wait_for_url(lambda url: "/login" not in url and not url.endswith("/auth"))
        return page

    @staticmethod
    def _sees(page: Any, server: str, word: str, filename: str) -> bool:
        page.goto(f"{server}/files?search={word}")
        return filename in page.content()

    @staticmethod
    def _add_and_apply_rule(page: Any, server: str, name: str, keyword: str) -> None:
        page.goto(f"{server}/account/privacy")
        page.fill("#privacy-rule-name", name)
        page.fill("#privacy-rule-pattern", keyword)
        page.click("form:has(#privacy-rule-name) button[type=submit]")
        card = page.locator("article", has_text=name)
        card.locator("button:has(.fa-eye)").click()
        card.locator("li").first.wait_for()
        with page.expect_response(lambda response: response.url.endswith("/apply")) as applied:
            card.locator("button:has(.fa-user-lock)").click()
        assert applied.value.ok

    def test_christian_and_julia(self, browser: Any, server: str) -> None:
        flight = Member(server, "christian").file_ids()["flight"]
        christian = self._sign_in(browser, server, "christian")
        julia = self._sign_in(browser, server, "julia")

        # Visible to the Tribe by default, both ways.
        assert self._sees(julia, server, "zebraflug", "flight.pdf")
        assert self._sees(christian, server, "zebrakurs", "julia-school.pdf")

        # Christian marks one document private with the button on its page.
        christian.goto(f"{server}/files/{flight}/detail")
        with christian.expect_navigation():
            christian.click("#privacy-toggle")
        assert christian.locator("#privacy-state .fa-lock").count() == 1
        assert not self._sees(julia, server, "zebraflug", "flight.pdf")
        for path in (f"/files/{flight}", f"/files/{flight}/detail"):
            julia.goto(f"{server}{path}")
            assert "flight.pdf" not in julia.content() and "Titel flight" not in julia.content()

        # One rule each: Christian's hides his letter, Julia's hides her invoice, nobody loses their own.
        self._add_and_apply_rule(christian, server, "Everything from Svetlana", "Svetlana")
        self._add_and_apply_rule(julia, server, "Clinic", "Klinik")
        assert not self._sees(julia, server, "zebrabrief", "letter.pdf")
        assert self._sees(christian, server, "zebrabrief", "letter.pdf")
        assert not self._sees(christian, server, "zebraklinik", "julia-clinic.pdf")
        assert self._sees(julia, server, "zebraklinik", "julia-clinic.pdf")

        # Julia, a Tribe admin and instance admin, sees neither Christian's rule nor can she use it.
        julia.goto(f"{server}/account/privacy")
        julia.locator("article", has_text="Clinic").wait_for()
        assert "Svetlana" not in " ".join(julia.locator("article").all_inner_texts())
        assert self._sees(christian, server, "zebrakurs", "julia-school.pdf")
