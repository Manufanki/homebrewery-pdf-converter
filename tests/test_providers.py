import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from homebrewery_converter.converter import ModelRetryPolicy, build_model_candidate_chain, translate_batch
from homebrewery_converter.extractor import PageContent
from homebrewery_converter.pricing import estimate_token_cost_usd
from homebrewery_converter.prompts import OUTPUT_SCHEMA
from homebrewery_converter.providers import (
    ClaudeProvider,
    GeminiProvider,
    GenerationRequest,
    ImagePart,
    ProviderError,
    ProviderRouter,
    default_model_for_provider,
    missing_credentials_message,
    provider_id_for_model,
    to_json_schema,
)


class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.message


def claude_message(text, *, stop_reason="end_turn", model="claude-opus-5-5", stop_details=None):
    return SimpleNamespace(
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason,
        stop_details=stop_details,
        model=model,
        usage=SimpleNamespace(input_tokens=100, cache_read_input_tokens=40, cache_creation_input_tokens=10, output_tokens=50),
    )


class FakeAnthropicClient:
    def __init__(self, messages):
        self.calls = []
        self._messages = list(messages)
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **params):
        self.calls.append(params)
        item = self._messages.pop(0)
        if isinstance(item, Exception):
            raise item
        return FakeStream(item)


class StatusError(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


VALID_JSON = json.dumps({"markdown": "# Titel", "glossary_terms": [{"source": "Orc", "translation": "Ork"}]})


class ProviderRoutingTests(unittest.TestCase):
    def test_provider_follows_model_name(self):
        self.assertEqual(provider_id_for_model("claude-opus-5-5"), "claude")
        self.assertEqual(provider_id_for_model("gemini-3.6-flash"), "gemini")
        self.assertEqual(provider_id_for_model("custom-model"), "gemini")

    def test_fallback_chain_stays_with_primary_provider(self):
        self.assertEqual(
            build_model_candidate_chain("claude-opus-5-5", ["gemini-3.6-flash", "claude-sonnet-5-5"]),
            ["claude-opus-5-5", "claude-sonnet-5-5"],
        )
        with patch.dict("os.environ", {"ANTHROPIC_FALLBACK_MODELS": ""}):
            self.assertEqual(build_model_candidate_chain("claude-opus-5-5"), ["claude-opus-5-5"])

    def test_default_model_uses_llm_provider(self):
        with patch.dict("os.environ", {"LLM_PROVIDER": "anthropic", "ANTHROPIC_MODEL": ""}):
            self.assertEqual(default_model_for_provider(), "claude-opus-5-5")
        with patch.dict("os.environ", {"LLM_PROVIDER": "gemini", "GEMINI_MODEL": "gemini-3.6-flash"}):
            self.assertEqual(default_model_for_provider(), "gemini-3.6-flash")

    def test_missing_credentials_are_provider_specific(self):
        with patch.dict("os.environ", {"GEMINI_API_KEY": "", "ANTHROPIC_API_KEY": "key"}, clear=False):
            self.assertIsNone(missing_credentials_message("claude-opus-5-5"))
            self.assertIn("GEMINI_API_KEY", missing_credentials_message("gemini-3.6-flash"))

    def test_ant_sign_in_on_windows_counts_as_credentials(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as appdata:
            env = {"ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_PROFILE": "",
                   "ANTHROPIC_CONFIG_DIR": "", "XDG_CONFIG_HOME": appdata, "APPDATA": appdata}
            with patch.dict("os.environ", env):
                self.assertIn("ant auth login", missing_credentials_message("claude-opus-5-5"))
                os.makedirs(os.path.join(appdata, "Anthropic", "credentials"))
                open(os.path.join(appdata, "Anthropic", "credentials", "default.json"), "w").close()
                self.assertIsNone(missing_credentials_message("claude-opus-5-5"))

    def test_router_wraps_raw_gemini_client(self):
        router = ProviderRouter.wrap(SimpleNamespace(models=None))
        self.assertIsInstance(router.for_model("gemini-3.6-flash"), GeminiProvider)
        self.assertIsInstance(router.for_model("claude-opus-5-5"), ClaudeProvider)


class ClaudeProviderTests(unittest.TestCase):
    def request(self):
        return GenerationRequest(
            system_prompt="SYSTEM",
            parts=["Pages", ImagePart(b"\x89PNG", "image/png"), "Snapshot label"],
            schema=OUTPUT_SCHEMA,
            timeout_seconds=42,
        )

    def test_schema_is_converted_to_strict_json_schema(self):
        schema = to_json_schema(OUTPUT_SCHEMA)
        self.assertEqual(schema["type"], "object")
        self.assertFalse(schema["additionalProperties"])
        item = schema["properties"]["glossary_terms"]["items"]
        self.assertEqual(item["type"], "object")
        self.assertFalse(item["additionalProperties"])
        self.assertEqual(item["properties"]["source"]["type"], "string")

    def test_generate_builds_cached_structured_request_and_maps_usage(self):
        client = FakeAnthropicClient([claude_message(VALID_JSON)])
        result = ClaudeProvider(client, effort="high").generate("claude-opus-5-5", self.request())
        params = client.calls[0]
        self.assertEqual(params["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(params["output_config"]["effort"], "high")
        self.assertEqual(params["output_config"]["format"]["type"], "json_schema")
        self.assertEqual(params["fallbacks"], "default")
        self.assertEqual(params["timeout"], 42)
        content = params["messages"][0]["content"]
        self.assertEqual([block["type"] for block in content], ["text", "image", "text"])
        self.assertEqual(content[1]["source"]["media_type"], "image/png")
        self.assertEqual(result.text, VALID_JSON)
        self.assertEqual(result.prompt_tokens, 150)
        self.assertEqual(result.cached_input_tokens, 40)
        self.assertEqual(result.output_tokens, 50)
        self.assertEqual(result.details["cache_write_tokens"], 10)

    def test_haiku_has_no_server_side_fallback(self):
        client = FakeAnthropicClient([claude_message(VALID_JSON, model="claude-haiku-5-5")])
        ClaudeProvider(client).generate("claude-haiku-5-5", self.request())
        self.assertNotIn("fallbacks", client.calls[0])

    def test_refusal_and_truncation_raise_provider_errors(self):
        refusal = claude_message("", stop_reason="refusal", stop_details=SimpleNamespace(category="bio"))
        with self.assertRaisesRegex(ProviderError, "bio"):
            ClaudeProvider(FakeAnthropicClient([refusal])).generate("claude-opus-5-5", self.request())
        truncated = claude_message("{", stop_reason="max_tokens")
        with self.assertRaisesRegex(ProviderError, "max_tokens"):
            ClaudeProvider(FakeAnthropicClient([truncated])).generate("claude-opus-5-5", self.request())

    def test_invalid_effort_is_rejected(self):
        with self.assertRaises(ValueError):
            ClaudeProvider(FakeAnthropicClient([]), effort="huge")


class TranslateBatchWithClaudeTests(unittest.TestCase):
    def test_translate_batch_routes_claude_models_and_records_usage(self):
        client = FakeAnthropicClient([claude_message(VALID_JSON)])
        router = ProviderRouter({"claude": ClaudeProvider(client)})
        page = PageContent(1, "Title", b"png", ())
        result = translate_batch(router, "claude-opus-5-5", [page], {"Orc": "Ork"}, "", fallback_models=[])
        self.assertEqual(result["markdown"], "# Titel")
        self.assertEqual(result["usage"]["provider"], "claude")
        self.assertEqual(result["usage"]["model_used"], "claude-opus-5-5")
        self.assertEqual(result["usage"]["cached_input_tokens"], 40)
        prompt = client.calls[0]["messages"][0]["content"][0]["text"]
        self.assertNotIn("SYSTEM", prompt)
        self.assertIn("TERMINOLOGY GLOSSARY", prompt)
        self.assertIn("Homebrewery", client.calls[0]["system"][0]["text"])

    def test_overloaded_claude_model_falls_back_within_claude(self):
        client = FakeAnthropicClient([StatusError(529, "overloaded_error"), claude_message(VALID_JSON, model="claude-sonnet-5-5")])
        router = ProviderRouter({"claude": ClaudeProvider(client)})
        policy = ModelRetryPolicy(cooldown_seconds=0)
        result = translate_batch(
            router, "claude-opus-5-5", [PageContent(1, "Title", b"png", ())], {}, "",
            max_attempts=1, fallback_models=["gemini-3.6-flash", "claude-sonnet-5-5"], retry_policy=policy,
        )
        self.assertEqual([call["model"] for call in client.calls], ["claude-opus-5-5", "claude-sonnet-5-5"])
        self.assertEqual(result["usage"]["model_used"], "claude-sonnet-5-5")
        self.assertEqual(policy.last_failures["claude-opus-5-5"], "overload")

    def test_exhausted_credit_balance_blocks_model_for_session(self):
        client = FakeAnthropicClient([StatusError(400, "Your credit balance is too low to access the Anthropic API.")])
        router = ProviderRouter({"claude": ClaudeProvider(client)})
        policy = ModelRetryPolicy(cooldown_seconds=0)
        from homebrewery_converter.converter import TokenLimitReachedError

        with self.assertRaises(TokenLimitReachedError):
            translate_batch(router, "claude-opus-5-5", [PageContent(1, "Title", b"png", ())], {}, "",
                            fallback_models=[], retry_policy=policy)
        self.assertIn("claude-opus-5-5", policy.blocked)
        self.assertEqual(len(client.calls), 1)


class ClaudePricingTests(unittest.TestCase):
    def test_claude_prices(self):
        opus = estimate_token_cost_usd("claude-opus-5-5", 1_000_000, 1_000_000, cached_input_tokens=500_000)
        self.assertAlmostEqual(opus["estimated_cost_usd"], 0.5 * 4.00 + 0.5 * 0.20 + 20.00)
        haiku_small = estimate_token_cost_usd("claude-haiku-5-5", 50_000, 0)
        haiku_large = estimate_token_cost_usd("claude-haiku-5-5", 150_000, 0)
        self.assertEqual(haiku_small["input_rate_usd_per_million"], 0.10)
        self.assertEqual(haiku_large["input_rate_usd_per_million"], 0.50)


if __name__ == "__main__":
    unittest.main()
