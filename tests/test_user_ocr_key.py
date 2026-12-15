"""Tests for own cloud OCR credentials (bring your own key)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException

from app.models import UserProfile
from app.utils import user_ai
from app.utils.ai_consent import ai_blocked_scope, ai_owner_scope


@pytest.fixture
def cipher():
    with patch("app.utils.encryption._get_cipher_suite", return_value=Fernet(Fernet.generate_key())):
        yield


def _req(user: str):
    req = MagicMock()
    req.session = {"user": {"preferred_username": user, "email": f"{user}@example.com"}}
    return req


AZURE = {"azure_endpoint": "https://my-res.cognitiveservices.azure.com", "azure_ai_key": "azure-secret-key-1234"}


@pytest.mark.unit
class TestValidation:
    def test_azure_endpoint_must_be_azure(self):
        assert (
            user_ai.validate_ocr_config("azure", AZURE)["azure_endpoint"]
            == "https://my-res.cognitiveservices.azure.com/"
        )
        for bad in (
            "http://my-res.cognitiveservices.azure.com",
            "https://evil.example.com",
            "https://cognitiveservices.azure.com.evil.com",
            "https://x.cognitiveservices.azure.com:8443",
        ):
            with pytest.raises(ValueError):
                user_ai.validate_ocr_config("azure", {**AZURE, "azure_endpoint": bad})

    def test_aws_region_and_google_location(self):
        aws = {"aws_region": "eu-central-1", "aws_access_key_id": "AKIA1", "aws_secret_access_key": "s"}
        user_ai.validate_ocr_config("aws_textract", aws)
        with pytest.raises(ValueError):
            user_ai.validate_ocr_config("aws_textract", {**aws, "aws_region": "evil.com/x"})
        google = {
            "google_docai_project_id": "p",
            "google_docai_processor_id": "abc",
            "google_docai_location": "eu",
            "google_docai_credentials_json": "{}",
        }
        user_ai.validate_ocr_config("google_docai", google)
        with pytest.raises(ValueError):
            user_ai.validate_ocr_config("google_docai", {**google, "google_docai_location": "evil.com#"})

    def test_missing_and_unknown(self):
        with pytest.raises(ValueError):
            user_ai.validate_ocr_config("azure", {"azure_endpoint": AZURE["azure_endpoint"]})
        with pytest.raises(ValueError):
            user_ai.validate_ocr_config("tesseract", {})


@pytest.mark.unit
class TestApi:
    @pytest.mark.asyncio
    async def test_store_keep_secret_and_remove(self, db_session, cipher):
        from app.api.user_ai import OCRKeyUpdate, delete_ocr_key, put_ocr_key

        state = await put_ocr_key(OCRKeyUpdate(provider="azure", values=AZURE), _req("olga"), db_session)
        assert state["configured"] and state["values"]["azure_ai_key"] == "…1234"
        assert "azure-secret-key" not in json.dumps(state)
        row = db_session.query(UserProfile).filter_by(user_id="olga").one()
        assert row.ocr_byok_config.startswith("enc:") and "azure-secret" not in row.ocr_byok_config

        # Empty secret keeps the stored one.
        new_endpoint = "https://other.cognitiveservices.azure.com/"
        state = await put_ocr_key(
            OCRKeyUpdate(provider="azure", values={"azure_endpoint": new_endpoint, "azure_ai_key": ""}),
            _req("olga"),
            db_session,
        )
        provider, config = user_ai.user_ocr_config("olga", db=db_session)
        assert config == {"azure_endpoint": new_endpoint, "azure_ai_key": AZURE["azure_ai_key"]}

        state = await delete_ocr_key(_req("olga"), db_session)
        assert not state["configured"]
        assert user_ai.user_ocr_config("olga", db=db_session) is None

    @pytest.mark.asyncio
    async def test_invalid_endpoint_rejected(self, db_session, cipher):
        from app.api.user_ai import OCRKeyUpdate, put_ocr_key

        with pytest.raises(HTTPException) as exc:
            await put_ocr_key(
                OCRKeyUpdate(provider="azure", values={**AZURE, "azure_endpoint": "https://169.254.169.254/"}),
                _req("paul"),
                db_session,
            )
        assert exc.value.status_code == 422


@pytest.mark.unit
class TestProviderSelection:
    def test_own_ocr_used_only_with_own_credentials(self):
        from app.utils.ocr_provider import get_ocr_providers

        with patch("app.utils.user_ai.user_ocr_config", return_value=("azure", dict(AZURE))):
            with ai_owner_scope("quinn"):
                providers = get_ocr_providers()
        assert [p.name for p in providers] == ["azure"]
        assert providers[0]._setting("azure_ai_key") == AZURE["azure_ai_key"]
        # Never falls back to the instance's credentials.
        assert providers[0]._setting("google_drive_credentials_json") is None

    def test_ai_off_wins_over_own_ocr(self):
        from app.utils.ocr_provider import get_ocr_providers

        with patch("app.utils.user_ai.user_ocr_config", return_value=("azure", dict(AZURE))) as lookup:
            with ai_owner_scope("rita"), ai_blocked_scope(), patch("app.utils.ocr_provider.settings") as s:
                s.ocr_providers = "azure,tesseract"
                names = [p.name for p in get_ocr_providers()]
        lookup.assert_not_called()
        assert names == ["tesseract"]

    def test_no_own_credentials_uses_instance_list(self):
        from app.utils.ocr_provider import get_ocr_providers

        with (
            patch("app.utils.user_ai.user_ocr_config", return_value=None),
            patch("app.utils.ocr_provider.settings") as s,
        ):
            s.ocr_providers = "tesseract"
            with ai_owner_scope("sam"):
                assert [p.name for p in get_ocr_providers()] == ["tesseract"]
