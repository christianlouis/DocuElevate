"""Tests for the AI key per Tribe (#1431): resolution order, provider building and the API."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException

from app.models import Tenant, Tribe, TribeMembership, TribeSettings, UserProfile
from app.utils.encryption import encrypt_value
from app.utils.tribe_scope import personal_tribe_id
from app.utils.user_ai import effective_ai_config, tribe_ai_config


@pytest.fixture
def cipher():
    """A real Fernet cipher so keys are stored encrypted."""
    with patch("app.utils.encryption._get_cipher_suite", return_value=Fernet(Fernet.generate_key())):
        yield


@pytest.fixture
def tribes(db_session, cipher):
    """The family Tribe (christian admin, julia member), a paying customer Tribe and julia's personal Tribe."""
    db_session.add(Tenant(id="default", name="Default"))
    julia_personal = personal_tribe_id("julia", "default")
    db_session.add_all(
        [
            Tribe(id="fam", tenant_id="default", name="Family"),
            Tribe(id="cust", tenant_id="default", name="Customer"),
            Tribe(id=julia_personal, tenant_id="default", name="Personal space for julia"),
        ]
    )
    db_session.add_all(
        [
            TribeMembership(tenant_id="default", tribe_id="fam", user_id="christian", role="admin"),
            TribeMembership(tenant_id="default", tribe_id="fam", user_id="julia", role="member"),
            TribeMembership(tenant_id="default", tribe_id="cust", user_id="kunde", role="admin"),
            TribeMembership(tenant_id="default", tribe_id=julia_personal, user_id="julia", role="admin"),
        ]
    )
    db_session.commit()
    return {"julia_personal": julia_personal}


def _key(db, tribe_id, provider, model, key):
    row = db.get(TribeSettings, tribe_id) or TribeSettings(tribe_id=tribe_id)
    row.ai_key_provider = provider
    row.ai_key_model = model
    row.ai_key_encrypted = encrypt_value(key)
    db.add(row)
    db.commit()


@pytest.mark.unit
class TestResolution:
    def test_no_key_anywhere_means_instance(self, db_session, tribes):
        assert effective_ai_config("julia", db=db_session) is None

    def test_member_uses_tribe_instance_key(self, db_session, tribes):
        _key(db_session, "fam", "instance", "docuelevate-metadata-shared", "fake-key-family-1234")
        config = effective_ai_config("julia", db=db_session)
        assert config is not None
        assert config["provider"] == "instance"
        assert config["api_key"] == "fake-key-family-1234"
        assert config["model"] == "docuelevate-metadata-shared"
        assert config["source"] == "tribe"
        # Other Tribes are not affected (hard separation).
        assert effective_ai_config("kunde", db=db_session) is None

    def test_own_key_beats_tribe_key(self, db_session, tribes):
        _key(db_session, "fam", "instance", None, "fake-key-family-1234")
        profile = UserProfile(
            user_id="julia",
            ai_byok_provider="openai",
            ai_byok_model="gpt-6-luna",
            ai_byok_api_key=encrypt_value("fake-key-julia-9999"),
        )
        db_session.add(profile)
        db_session.commit()
        config = effective_ai_config("julia", db=db_session)
        assert config["api_key"] == "fake-key-julia-9999"
        assert config.get("source") != "tribe"

    def test_personal_tribe_first_then_join_order(self, db_session, tribes):
        _key(db_session, "fam", "instance", None, "fake-key-family-1234")
        _key(db_session, tribes["julia_personal"], "instance", None, "fake-key-personal-1234")
        assert tribe_ai_config("julia", db=db_session)["tribe_id"] == tribes["julia_personal"]
        # The file's Tribe wins when the account belongs to it.
        assert tribe_ai_config("julia", db=db_session, tribe_id="fam")["tribe_id"] == "fam"

    def test_file_tribe_of_other_customer_is_ignored(self, db_session, tribes):
        _key(db_session, "cust", "instance", None, "fake-key-customer-1234")
        assert tribe_ai_config("julia", db=db_session, tribe_id="cust") is None

    def test_provider_key_needs_offered_provider(self, db_session, tribes):
        _key(db_session, "fam", "openai", "gpt-6-luna", "fake-key-family-1234")
        assert tribe_ai_config("julia", db=db_session)["provider"] == "openai"
        with patch("app.utils.user_ai.model_choices", return_value={"anthropic": ["claude-haiku-5-5"]}):
            assert tribe_ai_config("julia", db=db_session) is None

    def test_undecryptable_key_fails_closed(self, db_session, tribes):
        row = TribeSettings(tribe_id="fam", ai_key_provider="instance", ai_key_encrypted="enc:broken")
        db_session.add(row)
        db_session.commit()
        with patch("app.utils.encryption.decrypt_value", return_value="enc:broken"):
            with pytest.raises(RuntimeError):
                tribe_ai_config("julia", db=db_session)


@pytest.mark.unit
class TestProvider:
    def test_instance_key_uses_instance_endpoint_with_tribe_key_and_model(self):
        from app.utils.ai_consent import ai_owner_scope
        from app.utils.ai_provider import get_ai_provider

        config = {"provider": "instance", "model": "alias-shared", "api_key": "fake-key-family-1234", "source": "tribe"}
        with (
            patch("app.utils.user_ai.effective_ai_config", return_value=config),
            patch("app.utils.ai_provider.settings") as s,
            patch("openai.OpenAI") as client_cls,
        ):
            s.ai_provider = "openai"
            s.openai_api_key = "fake-key-instance-0000"
            s.openai_base_url = "https://litellm.example/v1"
            client = client_cls.return_value
            client.chat.completions.create.return_value.choices = [MagicMock(message=MagicMock(content="hi"))]
            with ai_owner_scope("julia"):
                provider = get_ai_provider()
                provider.chat_completion([{"role": "user", "content": "x"}], model="instance-model")
        assert client_cls.call_args.kwargs["api_key"] == "fake-key-family-1234"
        assert client_cls.call_args.kwargs["base_url"] == "https://litellm.example/v1"
        assert client.chat.completions.create.call_args.kwargs["model"] == "alias-shared"

    def test_instance_key_without_model_keeps_requested_model(self):
        from app.utils.user_ai import build_user_provider

        with patch("app.utils.ai_provider.settings") as s, patch("openai.OpenAI"):
            s.ai_provider = "openai"
            s.openai_api_key = "fake-key-instance-0000"
            s.openai_base_url = "https://litellm.example/v1"
            provider = build_user_provider({"provider": "instance", "model": "", "api_key": "fake-key-family-1234"})
        assert getattr(provider, "_forced_model", None) is None


def _request(user: str) -> MagicMock:
    request = MagicMock()
    request.session = {"user": {"sub": user}}
    request.state = MagicMock(api_token_user=None)
    return request


def _call(fn, user, *args, admin=False):
    with (
        patch("app.api.tribes.get_current_owner_id", side_effect=lambda r: r.session["user"]["sub"]),
        patch("app.api.tribes._is_instance_admin", return_value=admin),
    ):
        return fn(_request(user), *args)


@pytest.mark.unit
class TestApi:
    def test_tribe_admin_sets_provider_key(self, db_session, tribes):
        from app.api.tribes import TribeAIKeyUpdate, get_tribe_ai_key, update_tribe_ai_key

        body = TribeAIKeyUpdate(provider="openai", model="gpt-6-luna", api_key="fake-key-family-1234")
        result = _call(update_tribe_ai_key, "christian", "fam", body, db_session)
        assert result["configured"] is True
        assert result["key_hint"] == "…1234"
        assert "fake-key" not in str(result)
        seen = _call(get_tribe_ai_key, "julia", "fam", db_session)
        assert seen["provider"] == "openai"
        assert seen["can_edit"] is False

    def test_member_and_outsider_cannot_set(self, db_session, tribes):
        from app.api.tribes import TribeAIKeyUpdate, get_tribe_ai_key, update_tribe_ai_key

        body = TribeAIKeyUpdate(provider="openai", model="gpt-6-luna", api_key="fake-key-family-1234")
        with pytest.raises(HTTPException) as exc:
            _call(update_tribe_ai_key, "julia", "fam", body, db_session)
        assert exc.value.status_code == 403
        with pytest.raises(HTTPException) as exc:
            _call(get_tribe_ai_key, "kunde", "fam", db_session)
        assert exc.value.status_code == 404

    def test_instance_key_only_for_instance_admin(self, db_session, tribes):
        from app.api.tribes import TribeAIKeyUpdate, delete_tribe_ai_key, update_tribe_ai_key

        body = TribeAIKeyUpdate(provider="instance", model="docuelevate-metadata-shared", api_key="fake-key-fam-1234")
        with pytest.raises(HTTPException) as exc:
            _call(update_tribe_ai_key, "christian", "fam", body, db_session)
        assert exc.value.status_code == 403
        result = _call(update_tribe_ai_key, "operator", "fam", body, db_session, admin=True)
        assert result["provider"] == "instance"
        # The Tribe admin can neither overwrite nor remove the operator's key.
        own = TribeAIKeyUpdate(provider="openai", model="gpt-6-luna", api_key="fake-key-family-1234")
        with pytest.raises(HTTPException):
            _call(update_tribe_ai_key, "christian", "fam", own, db_session)
        with pytest.raises(HTTPException):
            _call(delete_tribe_ai_key, "christian", "fam", db_session)
        assert _call(delete_tribe_ai_key, "operator", "fam", db_session, admin=True)["configured"] is False

    def test_model_change_without_key_and_offered_list(self, db_session, tribes):
        from app.api.tribes import TribeAIKeyUpdate, update_tribe_ai_key

        with pytest.raises(HTTPException) as exc:
            _call(
                update_tribe_ai_key, "christian", "fam", TribeAIKeyUpdate(provider="openai", model="gpt-x"), db_session
            )
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            _call(
                update_tribe_ai_key,
                "christian",
                "fam",
                TribeAIKeyUpdate(provider="openai", model="gpt-6-luna"),
                db_session,
            )
        assert exc.value.status_code == 400  # no key stored yet
        _call(
            update_tribe_ai_key,
            "christian",
            "fam",
            TribeAIKeyUpdate(provider="openai", model="gpt-6-luna", api_key="fake-key-family-1234"),
            db_session,
        )
        result = _call(
            update_tribe_ai_key,
            "christian",
            "fam",
            TribeAIKeyUpdate(provider="openai", model="gpt-5.6-luna"),
            db_session,
        )
        assert result["model"] == "gpt-5.6-luna"
        assert result["key_hint"] == "…1234"

    def test_personal_tribe_uses_profile_instead(self, db_session, tribes):
        from app.api.tribes import TribeAIKeyUpdate, update_tribe_ai_key

        body = TribeAIKeyUpdate(provider="openai", model="gpt-6-luna", api_key="fake-key-julia-1234")
        with pytest.raises(HTTPException) as exc:
            _call(update_tribe_ai_key, "julia", tribes["julia_personal"], body, db_session)
        assert exc.value.status_code == 403


@pytest.mark.unit
def test_data_processors_show_tribe_key(db_session, tribes):
    from app.utils.data_processors import own_key_entry

    _key(db_session, "fam", "anthropic", "claude-haiku-5-5", "fake-key-family-1234")
    entry = own_key_entry("julia", db=db_session)
    assert entry["note"] == "processors.note_tribe_key"
    assert entry["source"] == "tribe_key"
    # A Tribe key for the instance's own endpoint adds no new processor.
    _key(db_session, "fam", "instance", None, "fake-key-family-1234")
    assert own_key_entry("julia", db=db_session) is None
