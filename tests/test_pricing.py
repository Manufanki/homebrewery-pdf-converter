import unittest

from homebrewery_converter.pricing import add_model_usage, estimate_token_cost_usd


class PricingTests(unittest.TestCase):
    def test_estimates_standard_paid_tier_model_cost(self):
        estimate = estimate_token_cost_usd("gemini-3.5-flash-lite", 1_000_000, 2_000_000)

        self.assertEqual(estimate["input_rate_usd_per_million"], 0.30)
        self.assertEqual(estimate["output_rate_usd_per_million"], 2.50)
        self.assertAlmostEqual(estimate["estimated_cost_usd"], 5.30)

    def test_prompt_size_selects_pro_model_pricing_tier(self):
        standard = estimate_token_cost_usd("models/gemini-2.5-pro", 200_000, 10_000)
        high_context = estimate_token_cost_usd("gemini-2.5-pro", 200_001, 10_000)

        self.assertEqual(standard["input_rate_usd_per_million"], 1.25)
        self.assertEqual(high_context["input_rate_usd_per_million"], 2.50)
        self.assertEqual(high_context["output_rate_usd_per_million"], 15.00)

    def test_cached_input_uses_the_google_cached_token_rate(self):
        estimate = estimate_token_cost_usd("gemini-3.8-flash", 1_000_000, 0, cached_input_tokens=200_000)

        self.assertAlmostEqual(estimate["input_cost_usd"], 0.60)
        self.assertAlmostEqual(estimate["cached_input_cost_usd"], 0.015)
        self.assertAlmostEqual(estimate["estimated_cost_usd"], 0.615)

    def test_unknown_model_has_no_price_estimate(self):
        self.assertIsNone(estimate_token_cost_usd("custom-model", 100, 50))

    def test_usage_totals_are_grouped_by_model_and_leave_unknown_cost_unpriced(self):
        usage = {}
        add_model_usage(usage, "gemini-3.5-flash-lite", 1_000_000, 100, 100_000)
        add_model_usage(usage, "gemini-3.5-flash-lite", 200_000, 300, 50_000)
        add_model_usage(usage, "custom-model", 20, 10)

        self.assertEqual(usage["gemini-3.5-flash-lite"]["input_tokens"], 1_200_000)
        self.assertEqual(usage["gemini-3.5-flash-lite"]["cached_input_tokens"], 150_000)
        self.assertEqual(usage["gemini-3.5-flash-lite"]["output_tokens"], 400)
        self.assertAlmostEqual(usage["gemini-3.5-flash-lite"]["estimated_cost_usd"], 0.3205)
        self.assertFalse(usage["custom-model"]["pricing_available"])
        self.assertIsNone(usage["custom-model"]["estimated_cost_usd"])

    def test_legacy_usage_is_marked_as_missing_cached_token_metadata(self):
        usage = {}
        add_model_usage(usage, "gemini-3.8-flash", 1_000_000, 100)

        self.assertFalse(usage["gemini-3.8-flash"]["cache_usage_known"])
        self.assertEqual(usage["gemini-3.8-flash"]["input_cost_usd"], 0.75)


if __name__ == "__main__":
    unittest.main()