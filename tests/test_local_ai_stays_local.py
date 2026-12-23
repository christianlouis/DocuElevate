"""With AI_PROVIDER=ollama no document text may leave the local network (#1541)."""

import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from app.config import settings
from app.utils.ai_provider import OllamaProvider, get_ai_provider
from app.utils.metadata_pilot import count_tokens
from app.utils.similarity import _truncate_text_for_embedding, generate_embedding, generate_embeddings
from app.utils.vector_index import chunk_text

LETTER = "Stadtwerke Musterstadt, Rechnung vom 3. März 2026, Summe 84,20 EUR"


@pytest.fixture()
def ollama(monkeypatch):
    """A tiny Ollama on 127.0.0.1. Any connection to another host fails the test."""
    import socket

    requests: list[tuple[str, dict]] = []
    contacted: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            answer = json.dumps({"message": {"content": '{"ok": true}'}, "done_reason": "stop"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *_args):
            """Keep the test output quiet."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    real_lookup = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        contacted.append(str(host))
        if host != "127.0.0.1":
            raise OSError(f"blocked: {host}")
        return real_lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings, "ai_provider", "ollama")
    monkeypatch.setattr(settings, "ollama_base_url", f"http://127.0.0.1:{server.server_port}")
    # A cloud key left over from an earlier setup is the dangerous case.
    monkeypatch.setattr(settings, "openai_api_key", "left-over-key")
    monkeypatch.setattr(settings, "openai_base_url", "https://api.openai.com/v1")
    monkeypatch.setattr(settings, "embedding_provider", "api")
    yield requests, contacted
    server.shutdown()
    server.server_close()


@pytest.mark.unit
class TestLocalAiStaysLocal:
    def test_chat_contacts_only_the_ollama_server(self, ollama):
        requests, contacted = ollama
        provider = get_ai_provider()
        assert isinstance(provider, OllamaProvider)
        assert provider.chat_completion([{"role": "user", "content": LETTER}], "qwen3.5:4b") == '{"ok": true}'
        assert [path for path, _body in requests] == ["/api/chat"]
        assert set(contacted) == {"127.0.0.1"}

    @pytest.mark.parametrize("call", [lambda: generate_embedding(LETTER), lambda: generate_embeddings([LETTER])])
    def test_embeddings_do_not_fall_back_to_openai(self, ollama, call):
        _requests, contacted = ollama
        with pytest.raises(RuntimeError, match="EMBEDDING_PROVIDER=local"):
            call()
        assert set(contacted) <= {"127.0.0.1"}

    def test_a_document_without_embeddings_is_skipped_not_failed(self, ollama, db_session, monkeypatch):
        """Leaving out similar documents must not mark the whole document as failed."""
        from unittest.mock import patch

        from app.models import FileProcessingStep, FileRecord
        from app.tasks import compute_embedding as task

        _requests, contacted = ollama
        record = FileRecord(
            filehash="local-ai", original_filename="a.pdf", local_filename="/tmp/a.pdf", file_size=1, ocr_text=LETTER
        )
        db_session.add(record)
        db_session.commit()
        file_id = record.id
        with (
            patch.object(task, "SessionLocal") as session_local,
            patch.object(task, "log_task_progress"),
            patch.object(task.compute_document_embedding, "delay") as delay,
        ):
            session_local.return_value.__enter__ = lambda _self: db_session
            session_local.return_value.__exit__ = lambda _self, *_args: None
            assert task.compute_document_embedding(file_id)["status"] == "skipped"
            assert task.backfill_missing_embeddings()["queued"] == 0
        delay.assert_not_called()
        step = db_session.query(FileProcessingStep).filter_by(file_id=file_id, step_name="compute_embedding").one()
        assert step.status == "skipped"
        assert set(contacted) <= {"127.0.0.1"}

    def test_long_documents_are_cut_without_a_download(self, ollama):
        """The tokenizer would fetch its word list from the internet. Cuts are at line ends."""
        from app.tasks.extract_metadata_with_gpt import _sample_text_for_metadata

        _requests, contacted = ollama
        lines = [f"Zeile {number}: Die Leistungen werden vereinbart erbracht." for number in range(500)]
        sampled, before, after = _sample_text_for_metadata("\n".join(lines), "qwen3.5:4b", 1000)
        head, tail = sampled.split("\n\n[Document ending]\n")
        assert after <= 1000 < before
        assert head.splitlines() == lines[: len(head.splitlines())]
        assert tail.splitlines() == lines[-len(tail.splitlines()) :]
        assert contacted == []

    def test_counting_and_cutting_text_downloads_no_word_list(self, ollama, monkeypatch):
        """The tokenizer would fetch its word list from the internet, so it is not loaded at all."""
        monkeypatch.setitem(sys.modules, "tiktoken", None)
        chunks = chunk_text(LETTER * 100, model="nomic-embed-text", size=100, overlap=10)
        assert len(chunks) > 1
        assert "".join(c.text for c in chunks).count("Stadtwerke") >= 90
        assert len(_truncate_text_for_embedding(LETTER * 500, "nomic-embed-text", 2048).encode()) <= 2048
        assert count_tokens(LETTER, "granite4.2:3b") >= len(LETTER) // 2
        assert ollama[1] == []

    def test_embeddings_on_an_own_server_are_allowed(self, ollama, monkeypatch):
        from app.utils.similarity import _get_embedding_client

        monkeypatch.setattr(settings, "openai_base_url", "http://127.0.0.1:9/v1")
        assert str(_get_embedding_client().base_url) == "http://127.0.0.1:9/v1/"

    def test_all_text_calls_go_through_the_provider(self):
        """Only these modules may create an AI client of their own; the rest uses get_ai_provider()."""
        from pathlib import Path

        app_dir = Path(__file__).parents[1] / "app"
        pattern = re.compile(r"openai\.(Azure)?OpenAI\(|^\s*(import litellm|from litellm import)", re.MULTILINE)
        users = {str(p.relative_to(app_dir)) for p in app_dir.rglob("*.py") if pattern.search(p.read_text("utf-8"))}
        assert users == {
            "utils/ai_provider.py",  # the providers themselves
            "utils/similarity.py",  # embeddings, refused above for OpenAI
            "api/openai.py",  # the admin's test button for the OpenAI key; sends no document
            "utils/extraction_evaluation.py",  # developer tool with synthetic cases
        }
