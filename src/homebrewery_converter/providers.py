"""LLM provider abstraction.

The converter builds one provider-neutral request per batch (system prompt, text and
image parts, JSON output schema). Each provider turns that into its own SDK call and
returns the JSON text plus token usage. The provider is chosen from the model name, so
the batch cache, resume command and UI only need to remember the model.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from typing import Any, Protocol, Union

import httpx


@dataclass(frozen=True)
class ImagePart:
    data: bytes
    mime_type: str = "image/png"


Part = Union[str, ImagePart]


@dataclass
class GenerationRequest:
    system_prompt: str
    parts: list[Part]
    schema: dict[str, Any]
    timeout_seconds: float


@dataclass
class GenerationResult:
    text: str
    prompt_tokens: int = 0
    # None means the provider did not report cache usage.
    cached_input_tokens: int | None = None
    output_tokens: int = 0
    total_tokens: int = 0
    details: dict[str, Any] = field(default_factory=dict)


class ProviderError(RuntimeError):
    """A provider answered, but not with usable output (refusal, truncation, empty)."""


class LLMProvider(Protocol):
    id: str
    display_name: str
    api_key_env: str
    model_env: str
    fallback_env: str
    default_model: str
    default_fallback_models: tuple[str, ...]
    model_options: tuple[tuple[str, str], ...]
    pricing_url: str

    def handles_model(self, model: str) -> bool: ...
    def api_key(self) -> str | None: ...
    def generate(self, model: str, request: GenerationRequest) -> GenerationResult: ...
    def is_timeout_error(self, error: Exception) -> bool: ...
    def is_transport_error(self, error: Exception) -> bool: ...
    def close(self) -> None: ...


# ---------------------------------------------------------------------------
# Google Gemini
# ---------------------------------------------------------------------------

GEMINI_DEFAULT_MODEL = "gemini-3.5-flash-lite"
GEMINI_DEFAULT_FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemini-2.5-flash-lite",
    "gemini-3.8-flash",
)
GEMINI_MODEL_OPTIONS = (
    ("gemini-3.5-flash-lite", "Gemini 3.5 Flash Lite"),
    ("gemini-3.6-flash", "Gemini 3.6 Flash"),
    ("gemini-3.1-flash-lite", "Gemini 3.1 Flash Lite"),
    ("gemini-3-flash-preview", "Gemini 3 Flash (preview)"),
    ("gemini-2.5-flash-lite", "Gemini 2.5 Flash Lite"),
    ("gemini-3.8-flash", "Gemini 3.8 Flash"),
)


class GeminiProvider:
    id = "gemini"
    display_name = "Google Gemini"
    api_key_env = "GEMINI_API_KEY"
    model_env = "GEMINI_MODEL"
    fallback_env = "GEMINI_FALLBACK_MODELS"
    default_model = GEMINI_DEFAULT_MODEL
    default_fallback_models = GEMINI_DEFAULT_FALLBACK_MODELS
    model_options = GEMINI_MODEL_OPTIONS
    pricing_url = "https://aistudio.google.com/docs/pricing"

    def __init__(self, client: Any = None) -> None:
        self._client = client

    def handles_model(self, model: str) -> bool:
        return not ClaudeProvider.handles_model_name(model)

    def api_key(self) -> str | None:
        return os.getenv(self.api_key_env) or None

    @property
    def client(self) -> Any:
        if self._client is None:
            from google import genai

            key = self.api_key()
            if not key:
                raise ValueError(f"Set {self.api_key_env} in .env to use {self.display_name} models.")
            self._client = genai.Client(api_key=key)
        return self._client

    def generate(self, model: str, request: GenerationRequest) -> GenerationResult:
        from google.genai import types

        contents: list[Any] = []
        for index, part in enumerate(request.parts):
            if isinstance(part, ImagePart):
                contents.append(types.Part.from_bytes(data=part.data, mime_type=part.mime_type))
            elif index == 0:
                # Keep the original single-string prompt layout for Gemini.
                contents.append(f"{request.system_prompt}\n\n{part}")
            else:
                contents.append(part)
        response = self.client.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=request.schema,
                temperature=0.2,
                http_options=types.HttpOptions(
                    timeout=max(1, round(request.timeout_seconds * 1000)),
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            ),
        )
        if not response.text:
            raise ValueError("Gemini returned an empty response.")
        usage_meta = getattr(response, "usage_metadata", None)
        prompt_tokens = int(getattr(usage_meta, "prompt_token_count", 0) or 0)
        output_tokens = int(getattr(usage_meta, "candidates_token_count", 0) or 0)
        total_tokens = int(getattr(usage_meta, "total_token_count", 0) or 0)
        if total_tokens == 0 and (prompt_tokens or output_tokens):
            total_tokens = prompt_tokens + output_tokens
        return GenerationResult(
            text=response.text,
            prompt_tokens=prompt_tokens,
            cached_input_tokens=(
                int(getattr(usage_meta, "cached_content_token_count", 0) or 0) if usage_meta is not None else None
            ),
            output_tokens=output_tokens,
            total_tokens=total_tokens,
        )

    def is_timeout_error(self, error: Exception) -> bool:
        return isinstance(error, (TimeoutError, httpx.TimeoutException))

    def is_transport_error(self, error: Exception) -> bool:
        return isinstance(error, httpx.TransportError)

    def close(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            self._client.close()


# ---------------------------------------------------------------------------
# Anthropic Claude
# ---------------------------------------------------------------------------

CLAUDE_DEFAULT_MODEL = "claude-opus-5-5"
CLAUDE_MODEL_OPTIONS = (
    ("claude-opus-5-5", "Claude Opus 5.5"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
    ("claude-haiku-5-5", "Claude Haiku 5.5"),
)
# Models that accept the server-side refusal fallback (`fallbacks: "default"`).
CLAUDE_SERVER_FALLBACK_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5"}
CLAUDE_SERVER_FALLBACK_BETA = "server-side-fallback-2026-07-01"
CLAUDE_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def to_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Convert the Gemini-style OUTPUT_SCHEMA (uppercase types) to strict JSON Schema."""
    converted: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "type" and isinstance(value, str):
            converted[key] = value.lower()
        elif key == "properties" and isinstance(value, dict):
            converted[key] = {name: to_json_schema(sub) for name, sub in value.items()}
        elif key == "items" and isinstance(value, dict):
            converted[key] = to_json_schema(value)
        else:
            converted[key] = value
    if converted.get("type") == "object":
        converted.setdefault("additionalProperties", False)
    return converted


class ClaudeProvider:
    id = "claude"
    display_name = "Anthropic Claude"
    api_key_env = "ANTHROPIC_API_KEY"
    model_env = "ANTHROPIC_MODEL"
    fallback_env = "ANTHROPIC_FALLBACK_MODELS"
    default_model = CLAUDE_DEFAULT_MODEL
    default_fallback_models: tuple[str, ...] = ()
    model_options = CLAUDE_MODEL_OPTIONS
    pricing_url = "https://platform.claude.com/docs/en/about-claude/pricing"

    def __init__(self, client: Any = None, *, effort: str | None = None, max_tokens: int | None = None) -> None:
        self._client = client
        self.effort = (effort or os.getenv("ANTHROPIC_EFFORT", "medium")).strip().lower()
        if self.effort not in CLAUDE_EFFORT_LEVELS:
            raise ValueError(f"ANTHROPIC_EFFORT must be one of {', '.join(CLAUDE_EFFORT_LEVELS)}.")
        self.max_tokens = max_tokens or int(os.getenv("ANTHROPIC_MAX_TOKENS", "64000"))

    @staticmethod
    def handles_model_name(model: str) -> bool:
        return (model or "").strip().lower().startswith("claude-")

    def handles_model(self, model: str) -> bool:
        return self.handles_model_name(model)

    def api_key(self) -> str | None:
        # The SDK also resolves `ant auth login` profiles, so a missing env var is not fatal.
        return os.getenv(self.api_key_env) or os.getenv("ANTHROPIC_AUTH_TOKEN") or None

    @property
    def client(self) -> Any:
        if self._client is None:
            import anthropic

            # The converter owns retries and cooldowns, like it does for Gemini.
            self._client = anthropic.Anthropic(max_retries=0)
        return self._client

    def _content(self, request: GenerationRequest) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for part in request.parts:
            if isinstance(part, ImagePart):
                blocks.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": part.mime_type,
                        "data": base64.standard_b64encode(part.data).decode("ascii"),
                    },
                })
            elif part:
                blocks.append({"type": "text", "text": part})
        return blocks

    def generate(self, model: str, request: GenerationRequest) -> GenerationResult:
        params: dict[str, Any] = {
            "model": model,
            "max_tokens": self.max_tokens,
            # The system prompt is identical for every batch of a run: cache it.
            "system": [{"type": "text", "text": request.system_prompt, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": self._content(request)}],
            "output_config": {
                "effort": self.effort,
                "format": {"type": "json_schema", "schema": to_json_schema(request.schema)},
            },
            "timeout": request.timeout_seconds,
        }
        if model in CLAUDE_SERVER_FALLBACK_MODELS:
            params["betas"] = [CLAUDE_SERVER_FALLBACK_BETA]
            params["fallbacks"] = "default"
        # Streaming keeps long Markdown outputs clear of HTTP timeouts.
        with self.client.beta.messages.stream(**params) as stream:
            message = stream.get_final_message()

        if message.stop_reason == "refusal":
            details = getattr(message, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            raise ProviderError(f"Claude declined this batch (refusal, category: {category or 'unknown'}).")
        if message.stop_reason == "max_tokens":
            raise ProviderError(
                f"Claude output reached max_tokens ({self.max_tokens}); lower the batch size or raise ANTHROPIC_MAX_TOKENS."
            )
        text = "".join(block.text for block in message.content if getattr(block, "type", None) == "text")
        if not text.strip():
            raise ValueError("Claude returned an empty response.")

        usage = message.usage
        uncached = int(getattr(usage, "input_tokens", 0) or 0)
        cache_read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        cache_write = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        prompt_tokens = uncached + cache_read + cache_write
        return GenerationResult(
            text=text,
            prompt_tokens=prompt_tokens,
            cached_input_tokens=cache_read,
            output_tokens=output_tokens,
            total_tokens=prompt_tokens + output_tokens,
            details={"cache_write_tokens": cache_write, "served_by": getattr(message, "model", model)},
        )

    def is_timeout_error(self, error: Exception) -> bool:
        import anthropic

        return isinstance(error, (TimeoutError, anthropic.APITimeoutError))

    def is_transport_error(self, error: Exception) -> bool:
        import anthropic

        return isinstance(error, anthropic.APIConnectionError)

    def close(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            self._client.close()


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

PROVIDER_CLASSES = {"gemini": GeminiProvider, "claude": ClaudeProvider}
PROVIDER_ALIASES = {"google": "gemini", "anthropic": "claude"}


def normalize_provider_id(value: str | None) -> str:
    cleaned = (value or "").strip().lower()
    cleaned = PROVIDER_ALIASES.get(cleaned, cleaned)
    if cleaned not in PROVIDER_CLASSES:
        raise ValueError(f"Unknown LLM provider: {value!r}. Use one of: {', '.join(PROVIDER_CLASSES)}.")
    return cleaned


def provider_id_for_model(model: str) -> str:
    return "claude" if ClaudeProvider.handles_model_name(model) else "gemini"


def default_provider_id() -> str:
    return normalize_provider_id(os.getenv("LLM_PROVIDER", "gemini"))


def provider_info(provider_id: str) -> dict[str, Any]:
    cls = PROVIDER_CLASSES[normalize_provider_id(provider_id)]
    default_model = os.getenv(cls.model_env, cls.default_model).strip() or cls.default_model
    setup_problem = missing_credentials_message(cls.default_model)
    return {
        "id": cls.id,
        "name": cls.display_name,
        "api_key_env": cls.api_key_env,
        "default_model": default_model,
        "models": [{"id": model, "name": name} for model, name in cls.model_options],
        "pricing_url": cls.pricing_url,
        "ready": setup_problem is None,
        "setup_hint": setup_problem or "",
    }


def list_providers() -> list[dict[str, Any]]:
    return [provider_info(provider_id) for provider_id in PROVIDER_CLASSES]


def default_model_for_provider(provider_id: str | None = None) -> str:
    return provider_info(provider_id or default_provider_id())["default_model"]


def missing_credentials_message(model: str) -> str | None:
    """Return an error message when the provider for `model` has no usable credentials."""
    provider_id = provider_id_for_model(model)
    if provider_id == "gemini":
        if not os.getenv("GEMINI_API_KEY"):
            return "Set GEMINI_API_KEY in .env before converting with Gemini; page content is sent to Google Gemini."
        return None
    if os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN") or os.getenv("ANTHROPIC_PROFILE"):
        return None
    # `ant auth login` stores a profile the SDK reads without any env var
    # (~/.config/anthropic, or %APPDATA%\Anthropic on Windows).
    candidates = [
        os.getenv("ANTHROPIC_CONFIG_DIR"),
        os.path.join(os.getenv("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "anthropic"),
        os.path.join(os.getenv("APPDATA"), "Anthropic") if os.getenv("APPDATA") else None,
    ]
    if any(path and os.path.isfile(os.path.join(path, "credentials", "default.json")) for path in candidates):
        return None
    return (
        "Sign in with `ant auth login` or set ANTHROPIC_API_KEY in .env before converting with Claude; "
        "page content is sent to Anthropic."
    )


class ProviderRouter:
    """Routes each model name to its provider and creates SDK clients lazily."""

    def __init__(self, providers: dict[str, LLMProvider] | None = None) -> None:
        self._providers: dict[str, LLMProvider] = dict(providers or {})

    @classmethod
    def wrap(cls, client: Any) -> "ProviderRouter":
        """Accept a router, a provider, a raw Gemini client (tests, old callers) or None."""
        if isinstance(client, ProviderRouter):
            return client
        if client is None:
            return cls()
        if isinstance(client, tuple(PROVIDER_CLASSES.values())):
            return cls({client.id: client})
        return cls({"gemini": GeminiProvider(client)})

    def for_model(self, model: str) -> LLMProvider:
        provider_id = provider_id_for_model(model)
        provider = self._providers.get(provider_id)
        if provider is None:
            provider = PROVIDER_CLASSES[provider_id]()
            self._providers[provider_id] = provider
        return provider

    def close(self) -> None:
        for provider in self._providers.values():
            try:
                provider.close()
            except Exception:
                pass
