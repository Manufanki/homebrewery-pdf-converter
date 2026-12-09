from __future__ import annotations

import json
import os
import time
from typing import Any, Callable
from .extractor import PageContent
from .postprocess import verify_batch_translation_completeness
from .prompts import OUTPUT_SCHEMA, get_system_prompt
from .providers import (
    PROVIDER_CLASSES,
    GEMINI_DEFAULT_FALLBACK_MODELS,
    GEMINI_DEFAULT_MODEL,
    GEMINI_MODEL_OPTIONS,
    CLAUDE_MODEL_OPTIONS,
    GenerationRequest,
    ImagePart,
    ProviderError,
    ProviderRouter,
    default_model_for_provider,
    provider_id_for_model,
)


TRANSIENT_CODES = {429, 500, 502, 503, 504, 529}
OVERLOAD_CODES = {500, 502, 503, 504, 529}
MODEL_NOT_FOUND_CODES = {404}
OVERLOAD_KEYWORDS = (
    "unavailable",
    "high demand",
    "overloaded",
    "temporarily unavailable",
    "internal error",
    "bad gateway",
    "gateway timeout",
)
MODEL_NOT_FOUND_KEYWORDS = (
    "no longer available",
    "not_found",
    "not found",
    "is not supported",
)
QUOTA_KEYWORDS = (
    "resource_exhausted",
    "quota",
    "rate limit",
    "rate_limit",
    "tokens per",
    "requests per",
    "too many requests",
    "billing",
    "limit exceeded",
    "credit balance",
)
# Quota failures that waiting a minute cannot fix: skip the model for the session.
HARD_QUOTA_MARKERS = ("per day", "per_day", "perday", "daily", "rpd", "tpd", "credit balance", "spend limit")
DEFAULT_MODEL = GEMINI_DEFAULT_MODEL
DEFAULT_FALLBACK_MODELS = GEMINI_DEFAULT_FALLBACK_MODELS
MODEL_OPTIONS = GEMINI_MODEL_OPTIONS + CLAUDE_MODEL_OPTIONS
DEPRECATED_MODEL_ALIASES = {
    "gemini-2.5-flash": "gemini-3.8-flash",
    "models/gemini-2.5-flash": "gemini-3.8-flash",
    "gemini-2.0-flash": "gemini-3.8-flash",
    "gemini-1.5-flash": "gemini-3.8-flash",
}


def normalize_model_name(model: str | None) -> str:
    cleaned = (model or "").strip()
    if not cleaned:
        return default_model_for_provider()
    if cleaned in DEPRECATED_MODEL_ALIASES:
        env_default = os.getenv("GEMINI_MODEL", DEFAULT_MODEL).strip()
        if env_default and env_default not in DEPRECATED_MODEL_ALIASES:
            return env_default
        return DEPRECATED_MODEL_ALIASES[cleaned]
    return cleaned


class ConversionPausedError(RuntimeError):
    status = "paused_overload"
    def __init__(self, message: str, original_error: Exception | None = None) -> None:
        super().__init__(message)
        self.original_error = original_error


class TokenLimitReachedError(ConversionPausedError):
    status = "paused_quota"


class ServiceOverloadError(ConversionPausedError):
    status = "paused_overload"


class RequestTimeoutError(ConversionPausedError):
    status = "paused_timeout"


class ConversionCancelledError(ConversionPausedError):
    status = "paused_user"


class ModelUnavailableError(ConversionPausedError):
    status = "paused_model_unavailable"


class BatchQualityError(RuntimeError):
    pass


def _env_seconds(suffix: str, default: str) -> float:
    """Read LLM_<suffix>, falling back to the older GEMINI_<suffix> name."""
    return float(os.getenv(f"LLM_{suffix}") or os.getenv(f"GEMINI_{suffix}") or default)


class ModelRetryPolicy:
    def __init__(self, *, clock_fn: Callable[[], float] = time.monotonic,
                 request_timeout_seconds: float | None = None,
                 cooldown_seconds: float | None = None,
                 batch_retry_seconds: float | None = None) -> None:
        self.clock = clock_fn
        self.request_timeout = request_timeout_seconds if request_timeout_seconds is not None else _env_seconds("REQUEST_TIMEOUT_SECONDS", "300")
        self.cooldown = cooldown_seconds if cooldown_seconds is not None else _env_seconds("MODEL_COOLDOWN_SECONDS", "60")
        self.batch_retry_seconds = batch_retry_seconds if batch_retry_seconds is not None else _env_seconds("BATCH_RETRY_SECONDS", "900")
        if self.request_timeout <= 0 or self.cooldown < 0 or self.batch_retry_seconds <= 0:
            raise ValueError("Retry timeouts must be positive and cooldown must be non-negative.")
        self.cooldowns: dict[str, float] = {}
        self.blocked: dict[str, str] = {}
        self.last_failures: dict[str, str] = {}
        self.preferred_model: str | None = None

    def fail(self, model: str, reason: str, *, permanent: bool = False, retry_after: float = 0) -> None:
        self.last_failures[model] = reason
        if permanent:
            self.blocked[model] = reason
        else:
            self.cooldowns[model] = self.clock() + max(self.cooldown, retry_after)


def _extract_error_code_and_text(error: Exception) -> tuple[int | None, str]:
    code = getattr(error, "code", None)
    if callable(code):
        code = code()
    if code is None:
        code = getattr(error, "status_code", None)
    text = f"{type(error).__name__}: {error}"
    return (int(code) if isinstance(code, int) else None), text


def is_quota_or_token_limit_error(error: Exception) -> bool:
    code, text = _extract_error_code_and_text(error)
    lowered = text.lower()
    if code == 429:
        return True
    return any(keyword in lowered for keyword in QUOTA_KEYWORDS)


def is_overload_or_unavailable_error(error: Exception) -> bool:
    code, text = _extract_error_code_and_text(error)
    lowered = text.lower()
    if code in OVERLOAD_CODES:
        return True
    return any(keyword in lowered for keyword in OVERLOAD_KEYWORDS)


def is_model_not_found_or_deprecated_error(error: Exception) -> bool:
    code, text = _extract_error_code_and_text(error)
    lowered = text.lower()
    if code in MODEL_NOT_FOUND_CODES:
        return True
    return any(keyword in lowered for keyword in MODEL_NOT_FOUND_KEYWORDS)


def build_model_candidate_chain(
    primary_model: str,
    fallback_models: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    provider_id = provider_id_for_model(primary_model)
    provider_cls = PROVIDER_CLASSES[provider_id]
    if fallback_models is None:
        env_fallbacks = os.getenv(provider_cls.fallback_env, "")
        if env_fallbacks.strip():
            fallback_models = [m.strip() for m in env_fallbacks.split(",") if m.strip()]
        else:
            fallback_models = provider_cls.default_fallback_models
    chain: list[str] = []
    for candidate in (primary_model, *fallback_models):
        cleaned = (candidate or "").strip().removeprefix("models/")
        # Fallbacks stay with the primary model's provider (same key, same billing).
        if cleaned and cleaned not in chain and provider_id_for_model(cleaned) == provider_id:
            chain.append(cleaned)
    return chain or [provider_cls.default_model]


def _format_page_assets(page: PageContent) -> str:
    if page.assets:
        return "\n  - " + "\n  - ".join(asset.format_for_prompt() for asset in page.assets)
    if page.asset_links:
        return ", ".join(page.asset_links)
    return "none"


def translate_batch(
    client: Any,
    model: str,
    pages: list[PageContent],
    glossary: dict[str, str],
    previous_context: str,
    max_attempts: int = 2,
    mode: str = "translate",
    target_language: str = "German",
    log_callback: Callable[[str], None] | None = None,
    fallback_models: list[str] | tuple[str, ...] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    retry_policy: ModelRetryPolicy | None = None,
    event_callback: Callable[[dict], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    prompt_profile_id: str | None = None,
) -> dict[str, Any]:
    page_material = []
    for page in pages:
        assets_desc = _format_page_assets(page)
        page_material.append(
            f"PAGE {page.page_number} EXTRACTED TEXT:\n{page.text or '[No selectable text; read the page snapshot.]'}\n"
            f"Available extracted image paths & PDF scale metadata: {assets_desc}"
        )

    pages_text = "\n\n".join(page_material)
    system_prompt = get_system_prompt(
        mode=mode,
        target_language=target_language,
        prompt_profile_id=prompt_profile_id,
    )

    if mode == "convert":
        glossary_section = ""
        task_instruction = (
            "Convert only these current pages into Homebrewery V3 Markdown in their original language "
            "(do NOT translate). Return JSON matching the requested schema."
        )
    else:
        glossary_section = (
            f"TERMINOLOGY GLOSSARY (Source: {target_language}):\n"
            f"{json.dumps(glossary, ensure_ascii=False, indent=2)}\n\n"
        )
        task_instruction = (
            f"Translate into {target_language} and convert only these current pages. "
            "Return JSON matching the requested schema."
        )

    prompt = (
        f"{glossary_section}"
        f"PREVIOUS-BATCH CONTINUITY CONTEXT (do not repeat):\n{previous_context or '[First batch]'}\n\n"
        f"CURRENT PAGES:\n{pages_text}\n\n"
        f"{task_instruction}"
    )
    contents: list[Any] = [prompt]
    for page in pages:
        if page.snapshot:
            contents.extend([
                f"Visual snapshot for PDF page {page.page_number}:",
                ImagePart(page.snapshot, "image/png"),
            ])
        previewed_paths: set[str] = set()
        for asset in page.assets:
            if asset.path in previewed_paths:
                continue
            preview = asset.preview
            if preview:
                contents.extend([
                    f"Exact extracted asset preview for {asset.path} on PDF page {page.page_number}. "
                    "Match this picture to the page snapshot before choosing its placement or caption.",
                    ImagePart(preview, "image/png"),
                ])
                previewed_paths.add(asset.path)

    router = ProviderRouter.wrap(client)
    policy = retry_policy or ModelRetryPolicy()
    candidate_models = build_model_candidate_chain(model, fallback_models=fallback_models)
    if max_attempts < 1:
        raise ValueError("Attempts per model must be positive.")
    attempts = dict.fromkeys(candidate_models, 0)
    deadline = policy.clock() + policy.batch_retry_seconds
    last_error: Exception | None = None

    while policy.clock() < deadline:
        if cancel_check and cancel_check():
            raise ConversionCancelledError("Conversion paused by user between API requests.")
        remaining = [candidate for candidate in candidate_models if attempts[candidate] < max_attempts and candidate not in policy.blocked]
        if not remaining:
            break
        active_model = remaining[0]
        if policy.cooldowns.get(active_model, 0) > policy.clock():
            wait = max(0, policy.cooldowns[active_model] - policy.clock())
            if wait >= deadline - policy.clock():
                break
            if log_callback:
                log_callback(f"  Waiting {wait:.1f}s before retrying {active_model}; lower-priority models remain on standby.")
            sleep_fn(wait)
            policy.cooldowns[active_model] = policy.clock()
            continue
        attempts[active_model] += 1
        provider = router.for_model(active_model)
        timeout_seconds = min(policy.request_timeout, deadline - policy.clock())
        if log_callback:
            log_callback(f"  {provider.display_name} request: {active_model}, attempt {attempts[active_model]}/{max_attempts}, timeout {timeout_seconds:.0f}s.")
        if event_callback:
            event_callback({"status": "translating", "model": active_model})
        started = time.perf_counter()
        try:
            response = provider.generate(
                active_model,
                GenerationRequest(
                    system_prompt=system_prompt,
                    parts=contents,
                    schema=OUTPUT_SCHEMA,
                    timeout_seconds=timeout_seconds,
                ),
            )
            elapsed = time.perf_counter() - started
            result = json.loads(response.text)
            markdown = result.get("markdown")
            terms = result.get("glossary_terms", [])
            if not isinstance(markdown, str) or not isinstance(terms, list):
                raise ValueError(f"{provider.display_name} response did not match the expected output fields.")

            quality_issues = verify_batch_translation_completeness(
                [page.text for page in pages],
                markdown,
                mode=mode,
                target_language=target_language,
            )
            if quality_issues and log_callback:
                log_callback(f"  [!] Validation warnings (output preserved, no retry): {' | '.join(quality_issues)}")

            usage_info = {
                "prompt_tokens": response.prompt_tokens,
                "cached_input_tokens": response.cached_input_tokens,
                "output_tokens": response.output_tokens,
                "total_tokens": response.total_tokens or response.prompt_tokens + response.output_tokens,
                "elapsed_seconds": round(elapsed, 2),
                "model_used": active_model,
                "provider": provider.id,
            }
            if response.details.get("cache_write_tokens"):
                usage_info["cache_write_tokens"] = response.details["cache_write_tokens"]
            served_by = response.details.get("served_by")
            if served_by and served_by != active_model:
                usage_info["served_by"] = served_by
                if log_callback:
                    log_callback(f"  [!] {active_model} declined; {served_by} answered via server-side fallback.")

            result["markdown"] = markdown
            result["original_markdown"] = markdown
            result["raw_response"] = response.text
            result["validation_issues"] = quality_issues
            result["glossary_terms"] = terms
            result["usage"] = usage_info
            policy.preferred_model = active_model
            return result
        except Exception as error:
            last_error = error
            code, error_text = _extract_error_code_and_text(error)
            is_quota = is_quota_or_token_limit_error(error)
            is_not_found = is_model_not_found_or_deprecated_error(error)
            is_timeout = provider.is_timeout_error(error) or code == 504
            is_overload = (is_overload_or_unavailable_error(error) or provider.is_transport_error(error)) and not is_timeout
            lowered = error_text.lower()
            hard_quota = is_quota and any(marker in lowered for marker in HARD_QUOTA_MARKERS)
            if isinstance(error, ProviderError):
                raise
            if not (is_quota or is_not_found or is_timeout or is_overload):
                raise
            reason = (
                "quota"
                if is_quota
                else "unavailable"
                if is_not_found
                else "timeout"
                if is_timeout
                else "overload"
            )
            retry_after = 0.0
            headers = getattr(getattr(error, "response", None), "headers", None) or {}
            try:
                retry_after = float(headers.get("Retry-After", 0) or headers.get("retry-after", 0) or 0)
            except (ValueError, TypeError):
                pass
            policy.fail(active_model, reason, permanent=hard_quota or is_not_found, retry_after=retry_after)
            if log_callback:
                can_retry = active_model not in policy.blocked and attempts[active_model] < max_attempts
                log_callback(
                    f"  [!] {active_model}: {reason} ({code or type(error).__name__}); "
                    f"{'skipping for this session' if active_model in policy.blocked else 'cooling down'} "
                    f"and {'retrying this model before any fallback' if can_retry else 'trying the next eligible fallback if time permits'}."
                )
            if event_callback:
                event_callback({"status": f"retrying_{reason}", "model": active_model, "message": error_text})

    reasons = {policy.last_failures.get(candidate) for candidate in candidate_models} - {None, "unavailable"}
    if not reasons:
        error_class = ModelUnavailableError
    elif reasons == {"quota"}:
        error_class = TokenLimitReachedError
    elif reasons == {"timeout"}:
        error_class = RequestTimeoutError
    else:
        error_class = ServiceOverloadError
    raise error_class(
        f"No eligible {PROVIDER_CLASSES[provider_id_for_model(model)].display_name} model succeeded within the retry budget. Model failures: {policy.last_failures}.",
        original_error=last_error,
    ) from last_error
