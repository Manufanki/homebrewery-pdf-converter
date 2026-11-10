from __future__ import annotations

import json
import os
import time
from typing import Any, Callable
import httpx

from google import genai
from google.genai import types

from .extractor import PageContent
from .postprocess import verify_batch_translation_completeness
from .prompts import OUTPUT_SCHEMA, get_system_prompt


TRANSIENT_CODES = {429, 500, 502, 503, 504}
OVERLOAD_CODES = {500, 502, 503, 504}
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
)
DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemini-2.5-flash-lite",
    "gemini-3.8-flash",
)
MODEL_OPTIONS = (
    ("gemini-3.5-flash-lite", "Gemini 3.5 Flash Lite"),
    ("gemini-3.6-flash", "Gemini 3.6 Flash"),
    ("gemini-3.1-flash-lite", "Gemini 3.1 Flash Lite"),
    ("gemini-3-flash-preview", "Gemini 3 Flash (preview)"),
    ("gemini-2.5-flash-lite", "Gemini 2.5 Flash Lite"),
    ("gemini-3.8-flash", "Gemini 3.8 Flash"),
)
DEPRECATED_MODEL_ALIASES = {
    "gemini-2.5-flash": "gemini-3.8-flash",
    "models/gemini-2.5-flash": "gemini-3.8-flash",
    "gemini-2.0-flash": "gemini-3.8-flash",
    "gemini-1.5-flash": "gemini-3.8-flash",
}


def normalize_model_name(model: str | None) -> str:
    cleaned = (model or "").strip()
    if not cleaned:
        return os.getenv("GEMINI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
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


class ModelRetryPolicy:
    def __init__(self, *, clock_fn: Callable[[], float] = time.monotonic,
                 request_timeout_seconds: float | None = None,
                 cooldown_seconds: float | None = None,
                 batch_retry_seconds: float | None = None) -> None:
        self.clock = clock_fn
        self.request_timeout = request_timeout_seconds if request_timeout_seconds is not None else float(os.getenv("GEMINI_REQUEST_TIMEOUT_SECONDS", "90"))
        self.cooldown = cooldown_seconds if cooldown_seconds is not None else float(os.getenv("GEMINI_MODEL_COOLDOWN_SECONDS", "60"))
        self.batch_retry_seconds = batch_retry_seconds if batch_retry_seconds is not None else float(os.getenv("GEMINI_BATCH_RETRY_SECONDS", "300"))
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
    if fallback_models is None:
        env_fallbacks = os.getenv("GEMINI_FALLBACK_MODELS", "")
        if env_fallbacks.strip():
            fallback_models = [m.strip() for m in env_fallbacks.split(",") if m.strip()]
        else:
            fallback_models = DEFAULT_FALLBACK_MODELS
    chain: list[str] = []
    for candidate in (primary_model, *fallback_models):
        cleaned = (candidate or "").strip().removeprefix("models/")
        if cleaned and cleaned not in chain:
            chain.append(cleaned)
    return chain or [DEFAULT_MODEL]


def _format_page_assets(page: PageContent) -> str:
    if page.assets:
        return "\n  - " + "\n  - ".join(asset.format_for_prompt() for asset in page.assets)
    if page.asset_links:
        return ", ".join(page.asset_links)
    return "none"


def translate_batch(
    client: genai.Client,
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
) -> dict[str, Any]:
    page_material = []
    for page in pages:
        assets_desc = _format_page_assets(page)
        page_material.append(
            f"PAGE {page.page_number} EXTRACTED TEXT:\n{page.text or '[No selectable text; read the page snapshot.]'}\n"
            f"Available extracted image paths & PDF scale metadata: {assets_desc}"
        )

    pages_text = "\n\n".join(page_material)
    system_prompt = get_system_prompt(mode=mode, target_language=target_language)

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
        f"{system_prompt}\n\n"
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
                types.Part.from_bytes(data=page.snapshot, mime_type="image/png"),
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
                    types.Part.from_bytes(data=preview, mime_type="image/png"),
                ])
                previewed_paths.add(asset.path)

    policy = retry_policy or ModelRetryPolicy()
    candidate_models = build_model_candidate_chain(model, fallback_models=fallback_models)
    if policy.preferred_model in candidate_models:
        candidate_models.remove(policy.preferred_model)
        candidate_models.insert(0, policy.preferred_model)
    if max_attempts < 1:
        raise ValueError("Attempts per model must be positive.")
    attempts = dict.fromkeys(candidate_models, 0)
    deadline = policy.clock() + policy.batch_retry_seconds
    last_error: Exception | None = None
    quality_feedback = ""

    while policy.clock() < deadline:
        if cancel_check and cancel_check():
            raise ConversionCancelledError("Conversion paused by user between API requests.")
        remaining = [candidate for candidate in candidate_models if attempts[candidate] < max_attempts and candidate not in policy.blocked]
        if not remaining:
            break
        active_model = next((candidate for candidate in remaining if policy.cooldowns.get(candidate, 0) <= policy.clock()), None)
        if active_model is None:
            earliest = min(remaining, key=lambda candidate: policy.cooldowns.get(candidate, 0))
            wait = max(0, policy.cooldowns[earliest] - policy.clock())
            if wait >= deadline - policy.clock():
                break
            if log_callback:
                log_callback(f"  All eligible models are cooling down; waiting {wait:.1f}s before retrying {earliest}.")
            sleep_fn(wait)
            policy.cooldowns[earliest] = policy.clock()
            continue
        attempts[active_model] += 1
        timeout_seconds = min(policy.request_timeout, deadline - policy.clock())
        if log_callback:
            log_callback(f"  Gemini request: {active_model}, attempt {attempts[active_model]}/{max_attempts}, timeout {timeout_seconds:.0f}s.")
        if event_callback:
            event_callback({"status": "translating", "model": active_model})
        started = time.perf_counter()
        request_contents = [*contents, quality_feedback] if quality_feedback else contents
        try:
            response = client.models.generate_content(
                model=active_model,
                contents=request_contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=OUTPUT_SCHEMA,
                    temperature=0.2,
                    http_options=types.HttpOptions(
                        timeout=max(1, round(timeout_seconds * 1000)),
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                ),
            )
            elapsed = time.perf_counter() - started
            if not response.text:
                raise ValueError("Gemini returned an empty response.")
            result = json.loads(response.text)
            markdown = result.get("markdown")
            terms = result.get("glossary_terms", [])
            if not isinstance(markdown, str) or not isinstance(terms, list):
                raise ValueError("Gemini response did not match the expected output fields.")

            quality_issues = verify_batch_translation_completeness(
                [page.text for page in pages],
                markdown,
                mode=mode,
                target_language=target_language,
            )
            if quality_issues:
                issue_summary = " | ".join(quality_issues)
                quality_feedback = (
                    "CRITICAL QUALITY CORRECTION REQUIRED:\n"
                    f"A previous draft failed automated completeness/translation verification: {issue_summary}\n"
                    f"Ensure 100% of all text, headings, quotes, and roll tables (including every d6/d8/d10/d12/d20 table) "
                    f"are included and translated into {target_language}."
                )
                raise BatchQualityError(issue_summary)

            usage_meta = getattr(response, "usage_metadata", None)
            usage_info = {
                "prompt_tokens": int(getattr(usage_meta, "prompt_token_count", 0) or 0),
                "output_tokens": int(getattr(usage_meta, "candidates_token_count", 0) or 0),
                "total_tokens": int(getattr(usage_meta, "total_token_count", 0) or 0),
                "elapsed_seconds": round(elapsed, 2),
                "model_used": active_model,
            }
            if usage_info["total_tokens"] == 0 and (usage_info["prompt_tokens"] or usage_info["output_tokens"]):
                usage_info["total_tokens"] = usage_info["prompt_tokens"] + usage_info["output_tokens"]

            result["markdown"] = markdown
            result["glossary_terms"] = terms
            result["usage"] = usage_info
            policy.preferred_model = active_model
            return result
        except Exception as error:
            last_error = error
            code, error_text = _extract_error_code_and_text(error)
            is_quality = isinstance(error, BatchQualityError)
            is_quota = is_quota_or_token_limit_error(error)
            is_not_found = is_model_not_found_or_deprecated_error(error)
            is_timeout = isinstance(error, (TimeoutError, httpx.TimeoutException)) or code == 504
            is_overload = is_overload_or_unavailable_error(error) or isinstance(error, httpx.TransportError)
            lowered = error_text.lower()
            hard_quota = is_quota and any(marker in lowered for marker in ("per day", "per_day", "perday", "daily", "rpd", "tpd"))
            if not (is_quality or is_quota or is_not_found or is_timeout or is_overload):
                raise
            reason = (
                "quality"
                if is_quality
                else "quota"
                if is_quota
                else "unavailable"
                if is_not_found
                else "timeout"
                if is_timeout
                else "overload"
            )
            retry_after = 0.0
            headers = getattr(getattr(error, "response", None), "headers", {})
            try:
                retry_after = float(headers.get("Retry-After", 0))
            except (ValueError, TypeError):
                pass
            if is_quality:
                policy.last_failures[active_model] = reason
            else:
                policy.fail(active_model, reason, permanent=hard_quota or is_not_found, retry_after=retry_after)
            candidate_models.remove(active_model)
            candidate_models.append(active_model)
            if log_callback:
                log_callback(
                    f"  [!] {active_model}: {reason} ({code or type(error).__name__}); "
                    f"{'skipping for this session' if active_model in policy.blocked else 'retrying with feedback' if is_quality else 'cooling down'} "
                    "and trying another eligible model."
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
        f"No eligible Gemini model succeeded within the retry budget. Model failures: {policy.last_failures}.",
        original_error=last_error,
    ) from last_error
