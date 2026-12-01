"""Checked decimal prices, cache accounting and conditions that leave a gap."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from wippen.pricing import price_call


NOW = datetime(2026, 12, 1, 2, tzinfo=timezone.utc)


def session(provider, origin, model):
    return {"provider": provider, "model": model, "configuration": {"endpoint_origin": origin}}


HAIKU = session("anthropic", "https://api.anthropic.com", "claude-haiku-5-5")
SOL = session("openai", "https://api.openai.com", "gpt-6.2-sol")
FLASH = session("chat-completions", "https://api.deepseek.com", "deepseek-flash")
KIMI = session("chat-completions", "https://api.moonshot.ai", "kimi-k3.1-pro")


class PriceTests(unittest.TestCase):
    def test_gemini_charges_cached_input_and_thoughts_at_the_dated_standard_price(self):
        gemini = session("gemini", "https://generativelanguage.googleapis.com", "gemini-3.8-flash")
        usage = {"total_input_tokens": 138, "total_cached_tokens": 8, "total_output_tokens": 20,
                 "total_thought_tokens": 141, "total_tool_use_tokens": 0, "total_tokens": 299}
        stamp = datetime(2026, 12, 1, tzinfo=timezone.utc)
        cost = price_call(gemini, usage, stamp, service_tier="standard")
        self.assertEqual(cost, Decimal("0.00070185"))
        self.assertEqual(price_call(gemini, usage, stamp.replace(year=2027)), cost * 2)
        self.assertIsNone(price_call(gemini, usage, stamp, service_tier="priority"))
        self.assertIsNone(price_call(gemini, {**usage, "total_tokens": 300}, stamp))

    def test_haiku_threshold_includes_all_cache_categories(self):
        usage = {
            "input_tokens": 99_700, "output_tokens": 1_000, "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 200,
            "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 100},
        }
        self.assertEqual(price_call(HAIKU, usage, NOW), Decimal("0.0105035"))
        usage["input_tokens"] += 1
        self.assertEqual(price_call(HAIKU, usage, NOW), Decimal("0.052518"))

    def test_anthropic_iterations_are_priced_once_including_failed_compaction(self):
        usage = {
            "input_tokens": 0, "output_tokens": 0, "inference_geo": "us", "iterations": [
                {"type": "compaction", "input_tokens": 80, "output_tokens": 20},
                {"type": "message", "input_tokens": 120_000, "output_tokens": 2},
            ],
        }
        self.assertEqual(price_call(HAIKU, usage, NOW), Decimal("0.0660253"))
        usage["iterations"][1]["model"] = "different-model"
        self.assertIsNone(price_call(HAIKU, usage, NOW))

    def test_anthropic_compaction_needs_iteration_counts_when_top_level_usage_is_zero(self):
        usage = {"input_tokens": 0, "output_tokens": 0}
        self.assertIsNone(price_call(HAIKU, usage, NOW, compaction=True))
        self.assertEqual(price_call(HAIKU, usage, NOW), Decimal(0))
        usage["iterations"] = [{"type": "compaction", "input_tokens": 100, "output_tokens": 1}]
        self.assertEqual(price_call(HAIKU, usage, NOW, compaction=True), Decimal("0.0000105"))

    def test_responses_counts_each_category_once_at_both_context_lengths(self):
        usage = {
            "input_tokens": 272_000, "output_tokens": 100,
            "input_tokens_details": {
                "cached_tokens": 10_000, "cache_write_tokens": 2_000,
                "cache_write_tokens_details": {"ttl_30m_tokens": 500, "ttl_12h_tokens": 1500},
            },
            "output_tokens_details": {"reasoning_tokens": 99},
        }
        self.assertEqual(price_call(SOL, usage, NOW), Decimal("0.53075"))
        usage["input_tokens"] += 1
        self.assertEqual(price_call(SOL, usage, NOW), Decimal("1.061004"))

    def test_kimi_models_charge_default_writes_as_ordinary_and_discount_hits(self):
        usage = {
            "prompt_tokens": 1000, "completion_tokens": 100,
            "prompt_tokens_details": {"cached_tokens": 500, "cache_write_tokens": 250},
        }
        for model, expected in [
            ("kimi-k3.1-pro", "0.0021"), ("kimi-k3.1-pro-highspeed", "0.0041"), ("kimi-k3", "0.00315"),
        ]:
            with self.subTest(model=model):
                self.assertEqual(price_call({**KIMI, "model": model}, usage, NOW), Decimal(expected))

    def test_deepseek_accounts_for_off_peak_weekends_and_chinese_holidays(self):
        usage = {"prompt_tokens": 2000, "prompt_cache_hit_tokens": 1000,
                 "prompt_cache_miss_tokens": 1000, "completion_tokens": 1000}
        for model, off_peak, peak in [
            ("deepseek-flash", "0.000753", "0.001506"), ("deepseek-v4-pro", "0.002662", "0.005324"),
        ]:
            started = {**FLASH, "model": model}
            at_peak = NOW.astimezone(timezone(timedelta(hours=8)))
            for when, expected in [
                (at_peak, peak), (NOW.replace(hour=4), off_peak), (NOW.replace(day=5), off_peak),
                (NOW.replace(year=2027, month=1, day=1), off_peak),
                (NOW.replace(year=2027, month=2, day=9), off_peak),
                (NOW.replace(year=2027, month=2, day=16), peak),
            ]:
                with self.subTest(model=model, when=when):
                    self.assertEqual(price_call(started, usage, when), Decimal(expected))

    def test_deepseek_crossing_a_tariff_boundary_or_unknown_holiday_is_unpriced(self):
        usage = {"prompt_tokens": 100, "prompt_cache_hit_tokens": 100,
                 "prompt_cache_miss_tokens": 0, "completion_tokens": 10}
        self.assertIsNone(price_call(FLASH, usage, NOW.replace(hour=4), began=NOW))
        self.assertIsNone(price_call(FLASH, usage, NOW.replace(hour=5), began=NOW.replace(hour=0)))
        self.assertIsNone(price_call(FLASH, usage, NOW.replace(year=2028, month=1, day=3)))
        self.assertIsNotNone(price_call(FLASH, usage, NOW.replace(year=2028, month=1, day=3, hour=12)))

    def test_incomplete_and_malformed_billing_evidence_is_unpriced(self):
        for started, usage in [
            (HAIKU, None), (HAIKU, {"total_tokens": 3}), (HAIKU, {"input_tokens": True, "output_tokens": 2}),
            (HAIKU, {"input_tokens": 2, "output_tokens": -1}),
            (SOL, {"input_tokens": 10, "output_tokens": 2}),
            (SOL, {"input_tokens": 10, "output_tokens": 2, "input_tokens_details": {"cached_tokens": 0}}),
            (SOL, {"input_tokens": 10, "output_tokens": 2, "input_tokens_details": {
                "cached_tokens": 20, "cache_write_tokens": 0,
            }}),
            (SOL, {"input_tokens": 10, "output_tokens": 2, "input_tokens_details": {
                "cached_tokens": 0, "cache_write_tokens": 4,
                "cache_write_tokens_details": {"ttl_30m_tokens": 1, "ttl_12h_tokens": 1},
            }}),
            (KIMI, {"prompt_tokens": 5, "completion_tokens": 3, "prompt_tokens_details": {}}),
            (KIMI, {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 12,
                    "prompt_tokens_details": {"cached_tokens": 2}}),
        ]:
            with self.subTest(started=started, usage=usage):
                self.assertIsNone(price_call(started, usage, NOW))

    def test_old_dates_other_models_tiers_and_endpoints_never_get_the_list_price(self):
        usage = {"input_tokens": 1, "output_tokens": 2}
        self.assertEqual(price_call(HAIKU, usage, NOW), Decimal("0.0000011"))
        self.assertIsNone(price_call(HAIKU, usage, NOW.replace(month=11)))
        self.assertIsNone(price_call(HAIKU, usage, NOW, service_tier="priority"))
        self.assertIsNone(price_call(HAIKU, {**usage, "service_tier": "batch"}, NOW))
        self.assertIsNone(price_call(HAIKU, usage, NOW.replace(tzinfo=None)))
        for override in [
            {"provider": "openai"}, {"model": "some-model"}, {"configuration": {}},
            {"configuration": {"endpoint_origin": "https://api.anthropic.com.example"}},
        ]:
            with self.subTest(override=override):
                self.assertIsNone(price_call({**HAIKU, **override}, usage, NOW))
