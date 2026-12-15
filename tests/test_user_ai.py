"""Tests for bring-your-own AI key (app.utils.user_ai, app.api.user_ai)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException

from app.models import UserProfile
from app.utils import user_ai
from app.utils.ai_consent import ai_owner_scope


@pytest.fixture
def cipher():
    """A real Fernet cipher so keys are stored encrypted."""
    with patch("app.utils.encryption._get_cipher_suite", return_value=Fernet(Fernet.generate_key())):
        yield


def _req(user: str):
    req = MagicMock()
    req.session = {"user": {"preferred_username": user, "email": f"{user}@example.com"}}
    return req


@pytest.mark.unit
class TestChoices:
    def test_defaults_and_override(self):
        assert "openai" in user_ai.model_choices()
        with patch.object(user_ai.settings, "ai_byok_model_choices", json.dumps({"anthropic": ["m1"], "evil": ["x"]})):
            assert user_ai.model_choices() == {"anthropic": ["m1"]}
        with patch.object(user_ai.settings, "ai_byok_model_choices", "{bad"):
            assert user_ai.model_choices() == user_ai.DEFAULT_MODEL_CHOICES

    def test_validate_choice(self):
        user_ai.validate_choice("openai", user_ai.model_choices()["openai"][0])
        with pytest.raises(ValueError):
            user_ai.validate_choice("openai", "not-offered")
        with pytest.raises(ValueError):
            user_ai.validate_choice("ollama", "x")

    def test_key_hint_never_shows_the_key(self):
        assert user_ai.key_hint("sk-abcdefghijkl1234") == "…1234"
        assert user_ai.key_hint("short") == "…"


@pytest.mark.unit
class TestApi:
    @pytest.mark.asyncio
    async def test_store_use_and_remove_key(self, db_session, cipher):
        from app.api.user_ai import AIKeyUpdate, delete_ai_key, get_ai_key, put_ai_key

        model = user_ai.model_choices()["anthropic"][0]
        state = await put_ai_key(
            AIKeyUpdate(provider="anthropic", model=model, api_key="sk-ant-secret-9876"), _req("hans"), db_session
        )
        assert state["configured"] and state["key_hint"] == "…9876"
        assert "sk-ant-secret" not in json.dumps(state)

        stored = db_session.query(UserProfile).filter_by(user_id="hans").one()
        assert stored.ai_byok_api_key.startswith("enc:")
        assert "secret" not in stored.ai_byok_api_key

        config = user_ai.user_ai_config("hans", db=db_session)
        assert config == {"provider": "anthropic", "model": model, "api_key": "sk-ant-secret-9876"}

        # Changing only the model keeps the key.
        other = user_ai.model_choices()["anthropic"][-1]
        state = await put_ai_key(AIKeyUpdate(provider="anthropic", model=other), _req("hans"), db_session)
        assert state["model"] == other and state["key_hint"] == "…9876"

        # A new provider needs a new key.
        with pytest.raises(HTTPException) as exc:
            await put_ai_key(
                AIKeyUpdate(provider="openai", model=user_ai.model_choices()["openai"][0]), _req("hans"), db_session
            )
        assert exc.value.status_code == 422

        state = await delete_ai_key(_req("hans"), db_session)
        assert not state["configured"]
        assert user_ai.user_ai_config("hans", db=db_session) is None
        assert (await get_ai_key(_req("hans"), db_session))["configured"] is False

    @pytest.mark.asyncio
    async def test_refuses_plaintext_storage(self, db_session):
        from app.api.user_ai import AIKeyUpdate, put_ai_key

        with patch("app.utils.encryption._get_cipher_suite", return_value=None):
            with pytest.raises(HTTPException) as exc:
                await put_ai_key(
                    AIKeyUpdate(provider="openai", model=user_ai.model_choices()["openai"][0], api_key="sk-12345678"),
                    _req("ines"),
                    db_session,
                )
        assert exc.value.status_code == 503

    @pytest.mark.asyncio
    async def test_rejects_model_not_offered(self, db_session, cipher):
        from app.api.user_ai import AIKeyUpdate, put_ai_key

        with pytest.raises(HTTPException) as exc:
            await put_ai_key(
                AIKeyUpdate(provider="openai", model="gpt-x", api_key="sk-12345678"), _req("jo"), db_session
            )
        assert exc.value.status_code == 422


@pytest.mark.unit
class TestProviderSelection:
    def test_owner_scope_uses_own_key_and_model(self):
        from app.utils.ai_provider import get_ai_provider

        config = {"provider": "openai", "model": "gpt-own", "api_key": "sk-own-key-1234"}
        with patch("app.utils.user_ai.user_ai_config", return_value=config), patch("openai.OpenAI") as client_cls:
            client = client_cls.return_value
            client.chat.completions.create.return_value.choices = [MagicMock(message=MagicMock(content="hi"))]
            with ai_owner_scope("kim"):
                provider = get_ai_provider()
                provider.chat_completion([{"role": "user", "content": "x"}], model="instance-model")
        assert client_cls.call_args.kwargs["api_key"] == "sk-own-key-1234"
        assert client_cls.call_args.kwargs["base_url"] == "https://api.openai.com/v1"
        assert client.chat.completions.create.call_args.kwargs["model"] == "gpt-own"

    def test_without_own_key_uses_instance_provider(self):
        from app.utils.ai_provider import get_ai_provider

        with patch("app.utils.user_ai.user_ai_config", return_value=None), patch("openai.OpenAI"):
            with ai_owner_scope("lena"):
                provider = get_ai_provider()
        assert not getattr(provider, "_byok", False)

    def test_prerun_always_resets_owner(self):
        from app.utils import ai_consent

        task = MagicMock()
        task.name = "t"
        task.run = lambda file_id=None: None
        with (
            patch.object(ai_consent, "task_owner", return_value=(True, "max")),
            patch.object(ai_consent, "ai_enabled_for_owner", return_value=True),
        ):
            ai_consent._on_task_prerun(task_id="a", task=task, args=(), kwargs={"file_id": 1})
        assert ai_consent.current_ai_owner() == "max"
        ai_consent._on_task_postrun(task_id="a")
        assert ai_consent.current_ai_owner() is None
        with patch.object(ai_consent, "task_owner", return_value=(False, None)):
            ai_consent._on_task_prerun(task_id="b", task=task, args=(), kwargs={})
        assert ai_consent.current_ai_owner() is None
        ai_consent._on_task_postrun(task_id="b")
