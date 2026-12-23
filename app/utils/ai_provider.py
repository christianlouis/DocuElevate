#!/usr/bin/env python3
"""AI provider abstraction layer for DocuElevate.

This module provides a pluggable abstraction for various AI model providers,
allowing the platform to work with OpenAI, Azure OpenAI, Anthropic Claude,
Google Gemini, Ollama (local LLMs), OpenRouter, Portkey, and any
LiteLLM-compatible provider without being locked to a single vendor.

Provider selection is controlled by the ``AI_PROVIDER`` environment variable.
See the Configuration Guide for full details on each provider's settings.
"""

import logging
import os
import re
from abc import ABC, abstractmethod
from functools import wraps
from typing import Any, Dict, List, Optional

from app.config import settings
from app.utils.provider_limits import (
    ProviderRateLimited,
    acquire,
    record_cooldown,
    release,
    retry_after_from_exception,
)

logger = logging.getLogger(__name__)

# LiteLLM otherwise downloads its price list from GitHub on import. The package brings its own copy.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")


def _sdk_retry_options() -> dict[str, int]:
    """Disable SDK-internal retries when the shared limiter is active."""
    return {"max_retries": 0} if getattr(settings, "provider_limits_enabled", False) else {}


def _resolve_temperature(model: str, requested: float) -> Optional[float]:
    """Return a temperature value compatible with the given model, or ``None`` to omit it.

    Certain model families have restrictions on the ``temperature`` parameter:

    * **o-series reasoning models** (``o1``, ``o3``, ``o4``, …) – do not accept
      a ``temperature`` argument at all.  Return ``None`` so callers can skip the
      parameter entirely.
    * **gpt-5 family** (``gpt-5``, ``gpt-5-nano``, ``gpt-5-codex``, …) – only
      ``temperature=1`` is accepted; passing ``0`` raises a 400 error.  Return
      ``1`` and emit a debug log so the caller is aware of the coercion.
    * All other models – return the requested value unchanged.

    The model string may include a provider prefix (e.g. ``openai/gpt-4o``);
    only the part after the last ``/`` is examined.

    Args:
        model: Model identifier (may include a provider prefix).
        requested: The temperature the caller wants to use.

    Returns:
        A compatible temperature float, or ``None`` if temperature should be
        omitted from the API call.
    """
    bare = model.lower().split("/")[-1]

    # o-series reasoning models (o1, o3, o4 …) do not support temperature
    if re.match(r"^o\d+(-|$)", bare):
        logger.debug("Dropping temperature parameter for reasoning model '%s' (not supported)", model)
        return None

    # gpt-5 family only supports temperature=1
    if bare.startswith("gpt-5"):
        if requested != 1.0:
            logger.debug(
                "Coercing temperature from %s to 1 for model '%s' (only temperature=1 is supported)",
                requested,
                model,
            )
        return 1.0

    return requested


# Rough token cost of one image part for the rate limiter (OpenAI low/auto detail is 85-1100 tokens).
IMAGE_TOKEN_ESTIMATE = 1000


def estimate_message_tokens(messages: List[Dict[str, Any]]) -> int:
    """Estimate request tokens for the rate limiter.

    Image parts (``{"type": "image_url"}``) count as a fixed amount instead of the length of their base64 data.
    """
    chars = 0
    images = 0
    for message in messages:
        content = message.get("content", "")
        if not isinstance(content, list):
            chars += len(str(content))
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                images += 1
            elif isinstance(part, dict):
                chars += len(str(part.get("text", "")))
            else:
                chars += len(str(part))
    return max(1, chars // 3 + images * IMAGE_TOKEN_ESTIMATE)


def _require_text_content(content: Optional[str]) -> str:
    """Raise a clear error if the AI response contains no text content.

    This can happen when the model returns a tool/function call instead of
    a plain text message.  All DocuElevate prompts expect a plain-text or
    JSON response, so ``None`` content is always an unexpected condition.

    Args:
        content: The ``message.content`` value from the completion response.

    Returns:
        The original string, guaranteed non-None.

    Raises:
        ValueError: If *content* is ``None``.
    """
    if content is None:
        raise ValueError(
            "AI provider returned a response with no text content (content=None). "
            "This may occur when the model generates a tool call instead of a plain text reply. "
            "Ensure the model and prompt are configured for text/JSON output."
        )
    return content


class AIProvider(ABC):
    """Abstract base class for AI chat completion providers.

    All concrete providers must implement :meth:`chat_completion`, which
    accepts a list of chat messages and returns the model's response as a
    plain string.  The interface intentionally mirrors the OpenAI Chat
    Completions API so that callers need no provider-specific knowledge.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Wrap every concrete call with the optional distributed limiter."""
        super().__init_subclass__(**kwargs)
        method = cls.__dict__.get("chat_completion")
        if method is None or getattr(method, "_provider_limited", False):
            return

        @wraps(method)
        def limited(
            self: "AIProvider", messages: List[Dict[str, str]], model: str, *args: Any, **call_kwargs: Any
        ) -> str:
            from app.utils.ai_consent import ensure_ai_allowed

            ensure_ai_allowed("AI chat completion")
            # An account's own key: every call uses the model the account chose.
            model = getattr(self, "_forced_model", None) or model
            estimated_tokens = estimate_message_tokens(messages)
            provider_name = (
                "azure" if cls.__name__ == "AzureOpenAIProvider" else cls.__name__.removesuffix("Provider").lower()
            )
            credential = getattr(self, "_api_key", None) or settings.openai_api_key
            lease = acquire(provider_name, model, credential=credential, tokens=estimated_tokens)
            try:
                return method(self, messages, model, *args, **call_kwargs)
            except Exception as exc:
                status = getattr(exc, "status_code", None) or getattr(
                    getattr(exc, "response", None), "status_code", None
                )
                if status == 429:
                    retry_after = retry_after_from_exception(exc)
                    record_cooldown(
                        provider_name,
                        model,
                        credential=credential,
                        retry_after=retry_after,
                    )
                    raise ProviderRateLimited(f"Upstream rate limit for {cls.__name__}", retry_after) from exc
                raise
            finally:
                release(lease)

        limited._provider_limited = True
        cls.chat_completion = limited  # type: ignore[assignment]

    #: The model runs on the operator's own hardware, so a call has no price.
    _runs_locally = False
    #: Set when an account's or a Tribe's own provider account pays (see app.utils.user_ai).
    _own_account = False

    def _book_usage(self, model: str, usage: Any) -> None:
        """Count the call for the Tribe it was made for (#1506). Never raises."""
        from app.utils.tribe_usage import book_ai_call

        book_ai_call(model, usage, own_key=self._own_account, local=self._runs_locally)

    @abstractmethod
    def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 0,
        **kwargs: Any,
    ) -> str:
        """Get a chat completion from the AI provider.

        Args:
            messages: List of message dicts with ``role`` and ``content`` keys.
            model: Model name/identifier to use (provider-specific format).
            temperature: Sampling temperature (0–1). Default: 0 (deterministic).
            **kwargs: Additional provider-specific arguments passed through.

        Returns:
            The model's response as a plain string.

        Raises:
            Exception: If the underlying API call fails.
        """


class OpenAIProvider(AIProvider):
    """OpenAI provider using the ``openai`` Python SDK.

    Also works as a drop-in for any OpenAI-compatible API endpoint, including
    LocalAI and LM Studio.  Ollama and OpenRouter have dedicated providers with
    sensible defaults, but this provider works for them too when a custom
    ``base_url`` is supplied.
    """

    def __init__(self, api_key: str, base_url: Optional[str] = None) -> None:
        import openai

        self._api_key = api_key
        self._client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url or "https://api.openai.com/v1",
            **_sdk_retry_options(),
        )

    def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 0,
        **kwargs: Any,
    ) -> str:
        call_kwargs: Dict[str, Any] = {"model": model, "messages": messages}
        safe_temp = _resolve_temperature(model, temperature)
        if safe_temp is not None:
            call_kwargs["temperature"] = safe_temp
        call_kwargs.update(kwargs)
        completion = self._client.chat.completions.create(**call_kwargs)
        self._book_usage(model, completion.usage)
        _content = completion.choices[0].message.content
        return _require_text_content(_content)


class AzureOpenAIProvider(AIProvider):
    """Azure OpenAI provider using the ``openai`` Python SDK's Azure client."""

    def __init__(self, api_key: str, azure_endpoint: str, api_version: str = "2024-02-01") -> None:
        import openai

        self._api_key = api_key
        self._client = openai.AzureOpenAI(
            api_key=api_key,
            azure_endpoint=azure_endpoint,
            api_version=api_version,
            **_sdk_retry_options(),
        )

    def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 0,
        **kwargs: Any,
    ) -> str:
        call_kwargs: Dict[str, Any] = {"model": model, "messages": messages}
        safe_temp = _resolve_temperature(model, temperature)
        if safe_temp is not None:
            call_kwargs["temperature"] = safe_temp
        call_kwargs.update(kwargs)
        completion = self._client.chat.completions.create(**call_kwargs)
        self._book_usage(model, completion.usage)
        _content = completion.choices[0].message.content
        return _require_text_content(_content)


class AnthropicProvider(AIProvider):
    """Anthropic Claude provider routed via LiteLLM.

    Requires ``litellm`` to be installed.  Model names should be in Anthropic
    format (e.g. ``claude-3-5-sonnet-20241022``); the ``anthropic/`` prefix is
    added automatically when absent.
    """

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 0,
        **kwargs: Any,
    ) -> str:
        import litellm

        model_name = model if model.startswith("anthropic/") else f"anthropic/{model}"
        call_kwargs: Dict[str, Any] = {"model": model_name, "messages": messages, "api_key": self._api_key}
        safe_temp = _resolve_temperature(model, temperature)
        if safe_temp is not None:
            call_kwargs["temperature"] = safe_temp
        call_kwargs.update(kwargs)
        response = litellm.completion(**call_kwargs)
        self._book_usage(model, getattr(response, "usage", None))
        _content = response.choices[0].message.content
        return _require_text_content(_content)


class GeminiProvider(AIProvider):
    """Google Gemini provider routed via LiteLLM.

    Requires ``litellm`` to be installed.  Model names should be in Gemini
    format (e.g. ``gemini-1.5-pro``); the ``gemini/`` prefix is added
    automatically when absent.
    """

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 0,
        **kwargs: Any,
    ) -> str:
        import litellm

        model_name = model if model.startswith("gemini/") else f"gemini/{model}"
        call_kwargs: Dict[str, Any] = {"model": model_name, "messages": messages, "api_key": self._api_key}
        safe_temp = _resolve_temperature(model, temperature)
        if safe_temp is not None:
            call_kwargs["temperature"] = safe_temp
        call_kwargs.update(kwargs)
        response = litellm.completion(**call_kwargs)
        self._book_usage(model, getattr(response, "usage", None))
        _content = response.choices[0].message.content
        return _require_text_content(_content)


def _ollama_message(message: dict[str, Any]) -> dict[str, Any]:
    """Convert one OpenAI-style message to Ollama's own format (text plus a list of base64 images)."""
    content = message.get("content")
    if not isinstance(content, list):
        return {"role": message["role"], "content": content or ""}
    texts: list[str] = []
    images: list[str] = []
    for part in content:
        if part.get("type") == "text":
            texts.append(str(part.get("text") or ""))
        elif part.get("type") == "image_url":
            url = str(part["image_url"]["url"])
            header, _, data = url.partition(",")
            if not header.startswith("data:") or not data:
                raise ValueError("Ollama accepts only embedded images (data: URLs)")
            images.append(data)
    return {"role": message["role"], "content": "\n".join(texts), "images": images}


class OllamaProvider(AIProvider):
    """Local models through Ollama's own chat API (``/api/chat``).

    The OpenAI-compatible endpoint (``/v1``) cannot set the context window. Ollama then uses its
    default, often 4096 tokens, and silently cuts longer documents. It also lets models "think" by
    default, which can take minutes on a home server and never reach an answer. This provider sizes
    the window for each request, switches thinking off and limits the length of the answer.

    See docs/howto/LocalAI.md for models and hardware.
    """

    # Few fixed sizes: Ollama reloads the model whenever the window changes.
    _CONTEXT_SIZES = (8192, 16384, 32768, 65536, 131072)
    _MIN_ANSWER_TOKENS = 4096
    _TOKENS_PER_IMAGE = 2048
    _TIMEOUT_SECONDS = 600.0

    _runs_locally = True

    def __init__(self, base_url: str = "http://localhost:11434") -> None:
        self._api_key = "ollama"  # Ollama has no key; the shared limiter needs a label.
        self._url = f"{base_url.strip().rstrip('/').removesuffix('/v1')}/api/chat"

    def sees_images(self, model: str) -> bool:
        """Return whether the model accepts pictures. True when Ollama does not say (older versions)."""
        import httpx

        response = httpx.post(self._url.removesuffix("chat") + "show", json={"model": model}, timeout=10.0)
        response.raise_for_status()
        capabilities = response.json().get("capabilities")
        return "vision" in capabilities if isinstance(capabilities, list) else True

    def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 0,
        **kwargs: Any,
    ) -> str:
        import httpx
        import openai

        converted = [_ollama_message(message) for message in messages]
        # Three characters per token is on the safe side for German text and JSON.
        prompt_tokens = sum(
            len(message["content"]) // 3 + self._TOKENS_PER_IMAGE * len(message.get("images", []))
            for message in converted
        )
        limit = kwargs.get("max_tokens") or kwargs.get("max_completion_tokens")
        answer_tokens = int(limit) if limit else max(self._MIN_ANSWER_TOKENS, prompt_tokens * 3 // 2)
        needed = prompt_tokens + answer_tokens
        context = next((size for size in self._CONTEXT_SIZES if size >= needed), self._CONTEXT_SIZES[-1])
        payload: dict[str, Any] = {
            "model": model,
            "messages": converted,
            "stream": False,
            "think": False,
            "options": {"temperature": temperature, "num_ctx": context, "num_predict": answer_tokens},
        }
        if (kwargs.get("response_format") or {}).get("type") == "json_object":
            payload["format"] = "json"
        timeout = httpx.Timeout(kwargs.get("timeout") or self._TIMEOUT_SECONDS, connect=10.0)
        # Callers already handle the SDK's error types, so local failures use the same ones.
        try:
            response = httpx.post(self._url, json=payload, timeout=timeout)
        except httpx.TimeoutException as exc:
            raise openai.APITimeoutError(request=httpx.Request("POST", self._url)) from exc
        except httpx.TransportError as exc:
            raise openai.APIConnectionError(request=httpx.Request("POST", self._url)) from exc
        if response.is_error:
            raise openai.APIStatusError(
                f"Ollama answered with HTTP {response.status_code}", response=response, body=None
            )
        answer = response.json()
        self._book_usage(model, answer)
        if answer.get("done_reason") == "length":
            logger.warning("Ollama model %s stopped at the answer limit of %d tokens", model, answer_tokens)
        return _require_text_content((answer.get("message") or {}).get("content"))


class OpenRouterProvider(AIProvider):
    """OpenRouter AI aggregator (https://openrouter.ai).

    OpenRouter provides access to 100+ models from OpenAI, Anthropic, Google,
    Meta, Mistral, and many others through a single OpenAI-compatible endpoint.
    Model names use the ``provider/model`` format (e.g.
    ``anthropic/claude-3.5-sonnet``, ``google/gemini-pro``).
    """

    def __init__(self, api_key: str, base_url: str = "https://openrouter.ai/api/v1") -> None:
        import openai

        self._api_key = api_key
        self._client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url,
            **_sdk_retry_options(),
        )

    def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 0,
        **kwargs: Any,
    ) -> str:
        call_kwargs: Dict[str, Any] = {"model": model, "messages": messages}
        safe_temp = _resolve_temperature(model, temperature)
        if safe_temp is not None:
            call_kwargs["temperature"] = safe_temp
        call_kwargs.update(kwargs)
        completion = self._client.chat.completions.create(**call_kwargs)
        self._book_usage(model, completion.usage)
        _content = completion.choices[0].message.content
        return _require_text_content(_content)


class PortkeyProvider(AIProvider):
    """Portkey AI gateway (https://portkey.ai).

    Portkey is an AI gateway that provides observability, caching, automatic
    retries, fallbacks, and load balancing across 200+ LLMs via a single
    OpenAI-compatible endpoint.

    Required settings:
        ``PORTKEY_API_KEY`` – your Portkey account API key.

    Optional settings:
        ``PORTKEY_VIRTUAL_KEY`` – a Portkey *Virtual Key* that maps to the
        credentials of a specific provider stored in your Portkey vault.
        When set, you do not need to expose the underlying provider's API key
        in your environment.

        ``PORTKEY_CONFIG`` – a saved Portkey *Config* ID (e.g.
        ``pc-my-config-abc123``) that applies advanced routing rules such as
        fallbacks and load balancing.

        ``PORTKEY_BASE_URL`` – override the gateway endpoint.
        Default: ``https://api.portkey.ai/v1``.

    The model name should match what the underlying provider expects (e.g.
    ``gpt-4o`` for OpenAI, ``claude-3-5-sonnet-20241022`` for Anthropic via a
    virtual key).
    """

    def __init__(
        self,
        api_key: str,
        virtual_key: Optional[str] = None,
        config: Optional[str] = None,
        base_url: str = "https://api.portkey.ai/v1",
    ) -> None:
        import openai

        self._api_key = api_key
        portkey_headers: Dict[str, str] = {"x-portkey-api-key": api_key}
        if virtual_key:
            portkey_headers["x-portkey-virtual-key"] = virtual_key
        if config:
            portkey_headers["x-portkey-config"] = config

        self._client = openai.OpenAI(
            api_key=api_key,
            base_url=base_url,
            default_headers=portkey_headers,
            **_sdk_retry_options(),
        )

    def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 0,
        **kwargs: Any,
    ) -> str:
        call_kwargs: Dict[str, Any] = {"model": model, "messages": messages}
        safe_temp = _resolve_temperature(model, temperature)
        if safe_temp is not None:
            call_kwargs["temperature"] = safe_temp
        call_kwargs.update(kwargs)
        completion = self._client.chat.completions.create(**call_kwargs)
        self._book_usage(model, completion.usage)
        _content = completion.choices[0].message.content
        return _require_text_content(_content)


class LiteLLMProvider(AIProvider):
    """LiteLLM provider – unified interface for 100+ LLMs.

    LiteLLM (https://litellm.ai) translates calls to a single interface that
    supports OpenAI, Azure, Anthropic, Gemini, Cohere, Ollama, and many more.
    Use the LiteLLM model-string format ``provider/model`` (e.g.
    ``openai/gpt-4o``, ``anthropic/claude-3-5-sonnet-20241022``,
    ``ollama/llama3.2``).

    This provider is useful when you want LiteLLM to handle all routing and
    need features like automatic retries, fallbacks, or cost tracking.
    """

    def __init__(self, api_key: Optional[str] = None, api_base: Optional[str] = None) -> None:
        self._api_key = api_key
        self._api_base = api_base

    def chat_completion(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 0,
        **kwargs: Any,
    ) -> str:
        import litellm

        completion_kwargs: Dict[str, Any] = {"model": model, "messages": messages}
        safe_temp = _resolve_temperature(model, temperature)
        if safe_temp is not None:
            completion_kwargs["temperature"] = safe_temp
        if self._api_key:
            completion_kwargs["api_key"] = self._api_key
        if self._api_base:
            completion_kwargs["api_base"] = self._api_base
        completion_kwargs.update(kwargs)
        response = litellm.completion(**completion_kwargs)
        self._book_usage(model, getattr(response, "usage", None))
        _content = response.choices[0].message.content
        return _require_text_content(_content)


def is_ai_provider_configured() -> bool:
    """Return whether the active AI provider has its required connection settings."""
    provider = (settings.ai_provider or "openai").lower()
    if provider in {"openai", "azure"}:
        return bool(settings.openai_api_key)
    if provider == "litellm":
        return bool(settings.openai_api_key) or bool(
            settings.openai_base_url and settings.openai_base_url != "https://api.openai.com/v1"
        )
    if provider == "anthropic":
        return bool(settings.anthropic_api_key)
    if provider == "gemini":
        return bool(settings.gemini_api_key)
    if provider == "ollama":
        return bool(settings.ollama_base_url)
    if provider == "openrouter":
        return bool(settings.openrouter_api_key)
    if provider == "portkey":
        return bool(settings.portkey_api_key)
    return False


def get_ai_provider() -> AIProvider:
    """Factory function that creates and returns the configured AI provider.

    Reads ``settings.ai_provider`` (set via the ``AI_PROVIDER`` environment
    variable) to select the provider implementation.  Provider-specific
    credentials and URLs are read from their corresponding settings fields.

    Returns:
        An :class:`AIProvider` instance ready to serve chat completions.

    Raises:
        ValueError: If the configured provider name is not recognised.
        ValueError: If required credentials for the selected provider are absent.
    """
    from app.utils.ai_consent import current_ai_owner
    from app.utils.user_ai import build_user_provider, effective_ai_config

    own = effective_ai_config(current_ai_owner())
    if own is not None:
        logger.debug("Using an %s AI key (%s)", own.get("source", "own"), own["provider"])
        return build_user_provider(own)
    return instance_provider()


def instance_provider(api_key: str | None = None) -> AIProvider:
    """Create the instance's configured AI provider, optionally with another key (a Tribe's key).

    Args:
        api_key: Replaces the instance's API key for the provider, e.g. a separate
            LiteLLM key for one Tribe. ``None`` keeps the configured key.
    """
    from app.utils.ai_training import required_no_training_key

    provider = settings.ai_provider.lower()
    logger.debug(f"Creating AI provider: {provider}")

    if provider == "openai":
        return OpenAIProvider(
            api_key=api_key or required_no_training_key() or settings.openai_api_key,
            base_url=settings.openai_base_url,
        )
    elif provider == "azure":
        return AzureOpenAIProvider(
            api_key=api_key or required_no_training_key() or settings.openai_api_key,
            azure_endpoint=settings.openai_base_url,
            api_version=settings.azure_openai_api_version,
        )
    elif provider == "anthropic":
        if not (api_key or settings.anthropic_api_key):
            raise ValueError("ANTHROPIC_API_KEY must be set when AI_PROVIDER='anthropic'")
        return AnthropicProvider(api_key=api_key or settings.anthropic_api_key)
    elif provider == "gemini":
        if not (api_key or settings.gemini_api_key):
            raise ValueError("GEMINI_API_KEY must be set when AI_PROVIDER='gemini'")
        return GeminiProvider(api_key=api_key or settings.gemini_api_key)
    elif provider == "ollama":
        return OllamaProvider(base_url=settings.ollama_base_url)
    elif provider == "openrouter":
        if not (api_key or settings.openrouter_api_key):
            raise ValueError("OPENROUTER_API_KEY must be set when AI_PROVIDER='openrouter'")
        return OpenRouterProvider(
            api_key=api_key or settings.openrouter_api_key,
            base_url=settings.openrouter_base_url,
        )
    elif provider == "portkey":
        if not (api_key or settings.portkey_api_key):
            raise ValueError("PORTKEY_API_KEY must be set when AI_PROVIDER='portkey'")
        return PortkeyProvider(
            api_key=api_key or settings.portkey_api_key,
            virtual_key=settings.portkey_virtual_key,
            config=settings.portkey_config,
            base_url=settings.portkey_base_url,
        )
    elif provider == "litellm":
        return LiteLLMProvider(
            api_key=api_key or required_no_training_key() or settings.openai_api_key or None,
            api_base=settings.openai_base_url if settings.openai_base_url != "https://api.openai.com/v1" else None,
        )
    else:
        raise ValueError(
            f"Unknown AI provider: '{provider}'. "
            "Supported providers: openai, azure, anthropic, gemini, ollama, openrouter, portkey, litellm"
        )
