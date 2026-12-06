from __future__ import annotations

from typing import Any

PRICING_SOURCE_URL = "https://aistudio.google.com/docs/pricing"
PRICING_AS_OF = "2026-11-11"
CLAUDE_PRICING_SOURCE_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
CLAUDE_PRICING_AS_OF = "2026-12-06"

# (input, cached input / cache hit, output) in USD per million tokens.
# Claude prompt-cache writes (1.25x input) are counted at the input rate.

_STANDARD_PRICES_PER_MILLION_USD = {
    "gemini-3.5-flash-lite": (0.30, 0.03, 2.50),
    "gemini-3.6-flash": (0.75, 0.075, 3.75),
    "gemini-3.1-flash-lite": (0.25, 0.025, 1.50),
    "gemini-3-flash-preview": (0.50, 0.05, 3.00),
    "gemini-2.5-flash-lite": (0.10, 0.01, 0.40),
    "gemini-3.8-flash": (0.75, 0.075, 3.75),
    "claude-opus-5-5": (4.00, 0.20, 20.00),
    "claude-sonnet-5-5": (2.00, 0.10, 10.00),
}
_PROMPT_TIER_PRICES_PER_MILLION_USD = {
    "gemini-2.5-pro": (200_000, (1.25, 0.125, 10.00), (2.50, 0.25, 15.00)),
    "claude-haiku-5-5": (100_000, (0.10, 0.01, 0.50), (0.50, 0.05, 2.50)),
}


def estimate_token_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
) -> dict[str, float] | None:
    normalized_model = model.removeprefix("models/").strip().lower()
    prices = _STANDARD_PRICES_PER_MILLION_USD.get(normalized_model)
    prompt_tier = _PROMPT_TIER_PRICES_PER_MILLION_USD.get(normalized_model)
    if prompt_tier:
        threshold, standard_prices, high_context_prices = prompt_tier
        prices = high_context_prices if input_tokens > threshold else standard_prices
    if prices is None:
        return None

    input_rate, cached_input_rate, output_rate = prices
    total_input = max(0, input_tokens)
    cached_input = min(total_input, max(0, cached_input_tokens))
    uncached_input = total_input - cached_input
    input_cost = uncached_input * input_rate / 1_000_000
    cached_input_cost = cached_input * cached_input_rate / 1_000_000
    output_cost = max(0, output_tokens) * output_rate / 1_000_000
    return {
        "input_rate_usd_per_million": input_rate,
        "cached_input_rate_usd_per_million": cached_input_rate,
        "output_rate_usd_per_million": output_rate,
        "uncached_input_tokens": uncached_input,
        "input_cost_usd": input_cost,
        "cached_input_cost_usd": cached_input_cost,
        "output_cost_usd": output_cost,
        "estimated_cost_usd": input_cost + cached_input_cost + output_cost,
    }


def add_model_usage(
    model_usage: dict[str, dict[str, Any]],
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int | None = None,
) -> None:
    model_name = model.removeprefix("models/").strip() or "unknown-model"
    cache_usage_known = cached_input_tokens is not None
    cached_tokens = max(0, cached_input_tokens or 0)
    estimate = estimate_token_cost_usd(model_name, input_tokens, output_tokens, cached_tokens)
    entry = model_usage.setdefault(
        model_name,
        {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "cache_usage_known": cache_usage_known,
            "pricing_available": estimate is not None,
            "input_cost_usd": 0.0 if estimate is not None else None,
            "cached_input_cost_usd": 0.0 if estimate is not None else None,
            "output_cost_usd": 0.0 if estimate is not None else None,
            "estimated_cost_usd": 0.0 if estimate is not None else None,
        },
    )
    entry["input_tokens"] += max(0, input_tokens)
    entry["cached_input_tokens"] += min(max(0, input_tokens), cached_tokens)
    entry["output_tokens"] += max(0, output_tokens)
    entry["cache_usage_known"] = entry["cache_usage_known"] and cache_usage_known
    if estimate is not None and entry["pricing_available"]:
        for key in ("input_cost_usd", "cached_input_cost_usd", "output_cost_usd", "estimated_cost_usd"):
            entry[key] += estimate[key]