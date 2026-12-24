"""Tests for the data processors list (app.utils.data_processors) and its page/API."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.utils import data_processors as dp


def _settings(**overrides):
    base = {
        "ai_provider": "openai",
        "openai_base_url": "https://api.openai.com/v1",
        "ai_model": None,
        "openai_model": "gpt-4o-mini",
        "split_ai_model": None,
        "rag_chat_model": "gpt-5-nano",
        "embedding_model": "text-embedding-3-small",
        "ocr_providers": "tesseract",
        "sentry_dsn": None,
        "stripe_secret_key": None,
        "data_processors_extra": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _names(**overrides):
    with patch.object(dp, "settings", _settings(**overrides)):
        return [p["name"] for p in dp.list_data_processors()]


@pytest.mark.unit
class TestDetection:
    def test_openai_direct(self):
        assert _names() == ["OpenAI"]

    def test_local_only(self):
        assert _names(ai_provider="ollama") == []

    def test_gateway_reveals_vendors_from_model_names(self):
        names = _names(
            openai_base_url="https://litellm.example.com/v1",
            ai_model="docuelevate-metadata",
            split_ai_model="claude-haiku-4-5",
        )
        assert names[0] == "AI gateway (litellm.example.com)"
        assert "Anthropic" in names and "OpenAI" in names

    def test_cloud_ocr_sentry_stripe(self):
        names = _names(
            ocr_providers="azure,tesseract,aws_textract", sentry_dsn="https://x@sentry.io/1", stripe_secret_key="sk"
        )
        assert "Microsoft Azure Document Intelligence" in names
        assert "Amazon Web Services (Textract)" in names
        assert "Sentry (Functional Software)" in names
        assert "Stripe" in names

    @pytest.mark.parametrize("dsn", [None, "https://example@sentry.invalid/1"])
    def test_mobile_disclosure_is_independent_of_server_sentry(self, dsn):
        with patch.object(dp, "settings", _settings(sentry_dsn=dsn)):
            rows = dp.processors_for_display(lambda key: f"T:{key}", owner_ai_enabled=None)
        assert sum(row["key"] == "sentry" for row in rows) == int(bool(dsn))
        (mobile,) = [row for row in rows if row["key"] == "sentry_mobile"]
        assert mobile["url"] == "https://sentry.io/privacy/"
        assert mobile["source"] == "mobile"
        assert mobile["note"] == "T:processors.note_mobile_sentry"

    def test_extras_add_and_replace(self):
        extra = json.dumps(
            [
                {"name": "Hetzner Online", "purpose": "Hosting", "location": "EU", "url": "https://hetzner.com"},
                {"name": "OpenAI", "purpose": "Metadata", "location": "USA", "ai": True, "url": "http://insecure"},
                {"purpose": "no name"},
            ]
        )
        with patch.object(dp, "settings", _settings(data_processors_extra=extra)):
            rows = dp.list_data_processors()
        assert [r["name"] for r in rows] == ["Hetzner Online", "OpenAI"]
        openai = rows[1]
        assert openai["source"] == "operator" and openai["location"] == "USA" and openai["url"] == ""

    def test_cloudflare_only_while_it_sends_copies(self):
        with patch("app.services.mail_copies.available", return_value=True):
            assert _names() == ["OpenAI", "Cloudflare"]

    def test_invalid_extras_are_ignored(self):
        assert _names(data_processors_extra="{not json") == ["OpenAI"]
        assert _names(data_processors_extra='{"name": "x"}') == ["OpenAI"]

    def test_ai_services_marked_unused_when_ai_off(self):
        extra = json.dumps([{"name": "Hetzner Online", "purpose": "Hosting"}])
        with patch.object(dp, "settings", _settings(data_processors_extra=extra)):
            rows = dp.processors_for_display(lambda key: f"T:{key}", owner_ai_enabled=False)
        by_name = {r["name"]: r for r in rows}
        assert by_name["OpenAI"]["used_for_you"] is False
        assert by_name["OpenAI"]["purpose"] == "T:processors.purpose_ai"
        assert by_name["Hetzner Online"]["used_for_you"] is True


@pytest.mark.integration
class TestPageAndApi:
    def test_page_renders(self, client):
        response = client.get("/data-processors")
        assert response.status_code == 200
        assert "data-processors" in response.text or "processors" in response.text
        assert "Sentry (DocuElevate Mobile)" in response.text

    def test_api(self, client):
        response = client.get("/api/data-processors")
        assert response.status_code == 200
        body = response.json()
        assert "processors" in body
        assert any(row["key"] == "sentry_mobile" and row["data"] for row in body["processors"])
        assert all("purpose_key" not in row for row in body["processors"])
