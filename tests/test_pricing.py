"""Fixed catalog and provider usage examples. These tests do not contact a server."""

import json
import os
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch

from wippen.providers.catalog import Catalog, open_catalog, trim_catalog
from wippen.providers.pricing import price_call

NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)
DATA = trim_catalog(json.loads(Path(__file__).with_name("fixtures").joinpath("models_catalog.json").read_bytes(),
                               parse_float=Decimal))
FIXTURE = Catalog(DATA)


def started(provider, origin, model):
    return {"provider": provider, "model": model, "configuration": {"endpoint_origin": origin}}


HAIKU = started("anthropic", "https://api.anthropic.com", "claude-haiku-5-5")
SOL = started("openai", "https://api.openai.com", "gpt-6.2-sol")
GEMINI = started("gemini", "https://generativelanguage.googleapis.com", "gemini-3.8-flash")
FLASH = started("chat-completions", "https://api.deepseek.com", "deepseek-flash")
KIMI = started("chat-completions", "https://api.moonshot.ai", "kimi-k3.1-pro")


class PriceTests(unittest.TestCase):
    def price(self, start, usage, **options):
        return price_call(start, usage, NOW, catalog=FIXTURE, **options)

    def test_context_tier_counts_cache_reads_and_writes_at_the_boundary(self):
        usage = {"input_tokens": 99_000, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 500,
                 "output_tokens": 20}
        self.assertEqual(self.price(HAIKU, usage), Decimal("0.0099775"))
        usage["input_tokens"] += 1
        self.assertEqual(self.price(HAIKU, usage), Decimal("0.049888"))
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 400}
        self.assertEqual(self.price(HAIKU, usage), Decimal("0.049888"))

    def test_openai_reasoning_uses_its_own_rate_without_double_counting(self):
        usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
                 "input_tokens_details": {"cached_tokens": 10, "cache_write_tokens": 5},
                 "output_tokens_details": {"reasoning_tokens": 6}}
        self.assertEqual(self.price(SOL, usage), Decimal("0.0004435"))
        self.assertIsNone(self.price(SOL, {key: value for key, value in usage.items() if key != "output_tokens_details"}))

    def test_gemini_prices_thought_tokens_as_output_and_cached_input_once(self):
        usage = {"total_input_tokens": 100, "total_cached_tokens": 20, "total_output_tokens": 10,
                 "total_thought_tokens": 5, "total_tokens": 115}
        self.assertEqual(self.price(GEMINI, usage), Decimal("0.00011775"))
        self.assertIsNone(self.price(GEMINI, {**usage, "total_tool_use_tokens": 5}))

    def test_chat_presets_select_the_official_catalog_entries(self):
        deepseek = {"prompt_tokens": 100, "prompt_cache_hit_tokens": 60, "prompt_cache_miss_tokens": 40,
                    "completion_tokens": 25}
        kimi = {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 10},
                "completion_tokens": 25}
        self.assertEqual(self.price(FLASH, deepseek), Decimal("0.00002118"))
        self.assertEqual(self.price(KIMI, kimi), Decimal("0.000342"))
        self.assertIsNone(self.price(FLASH, {**deepseek, "prompt_cache_miss_tokens": 41}))

    def test_unknown_usage_model_origin_and_service_tier_are_unpriced(self):
        usage = {"input_tokens": 10, "output_tokens": 2}
        self.assertEqual(self.price(HAIKU, usage), Decimal("0.000002"))
        for account, metering in (
            ({**HAIKU, "model": "unlisted"}, usage),
            ({**HAIKU, "configuration": {"endpoint_origin": "https://proxy.invalid"}}, usage),
            (HAIKU, None),
            (HAIKU, {"input_tokens": True, "output_tokens": 2}),
            (HAIKU, {**usage, "service_tier": "batch"}),
        ):
            with self.subTest(account=account, metering=metering):
                self.assertIsNone(self.price(account, metering))

    def test_anthropic_us_inference_and_fast_mode(self):
        usage = {"input_tokens": 1000, "output_tokens": 100}
        standard = self.price(HAIKU, usage)
        self.assertEqual(self.price(HAIKU, usage | {"inference_geo": "us"}), standard * Decimal("1.1"))
        self.assertIsNone(self.price(HAIKU, usage | {"speed": "fast"}))

    def test_compaction_and_multiple_iterations_use_the_reported_model(self):
        usage = {"input_tokens": 0, "output_tokens": 0}
        self.assertIsNone(self.price(HAIKU, usage, compaction=True))
        usage["iterations"] = [{"type": "compaction", "input_tokens": 100, "output_tokens": 1}]
        self.assertEqual(self.price(HAIKU, usage, compaction=True), Decimal("0.0000105"))
        usage["iterations"][0]["model"] = "another-model"
        self.assertIsNone(self.price(HAIKU, usage, compaction=True))

    def test_gemini_has_separate_input_and_output_limits(self):
        limits = FIXTURE.limits("gemini", "https://generativelanguage.googleapis.com", "gemini-3.8-flash")
        self.assertEqual(limits.allowed_input(65_536), 1_048_576)
        self.assertEqual(limits.max_output_tokens, 65_536)


class CatalogTests(unittest.TestCase):
    def test_offline_bundled_snapshot_and_opt_out(self):
        with TemporaryDirectory() as tmp, patch("wippen.providers.catalog._download_catalog") as download:
            catalog = open_catalog(root=Path(tmp), refresh=False)
            self.assertIsNotNone(catalog.snapshot_date)
            self.assertIsNotNone(catalog.lookup("anthropic", "https://api.anthropic.com", "claude-haiku-5-5"))
            download.assert_not_called()

    def test_refresh_sends_a_user_agent_and_reports_a_failure_until_it_succeeds(self):
        from urllib.error import HTTPError

        from wippen.providers import catalog as module

        with TemporaryDirectory() as tmp:
            cache = Path(tmp) / "models-dev.json"
            requests = []

            def refused(request, timeout):
                requests.append(request)
                raise HTTPError(module.SOURCE, 403, "Forbidden", {}, None)

            with patch("wippen.providers.catalog.urlopen", side_effect=refused):
                module._refresh_cache(cache)
            self.assertEqual(requests[0].get_header("User-agent"), module.USER_AGENT)
            self.assertFalse(cache.exists())
            self.assertIn("403", open_catalog(root=Path(tmp), refresh=False).refresh_error)

            with patch("wippen.providers.catalog._download_catalog", return_value=DATA):
                module._refresh_cache(cache)
            self.assertTrue(cache.exists())
            self.assertIsNone(open_catalog(root=Path(tmp), refresh=False).refresh_error)

    def test_stale_refresh_does_not_block_or_replace_the_current_snapshot(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "models-dev.json"
            cache.write_text(json.dumps(DATA, default=str), encoding="utf-8")
            os.utime(cache, (0, 0))
            fetching, release = Event(), Event()
            threads = []

            def slow_download():
                fetching.set()
                release.wait(5)
                return {"anthropic": {"fixture-refresh": {"limit": {"context": 20, "output": 10}}}}

            def spawn(*args, **kwargs):
                worker = Thread(*args, **kwargs)
                threads.append(worker)
                return worker

            with patch("wippen.providers.catalog._download_catalog", side_effect=slow_download), patch(
                "wippen.providers.catalog.Thread", side_effect=spawn,
            ):
                first = open_catalog(root=root)
                try:
                    self.assertTrue(fetching.wait(2))
                    self.assertIsNone(first.snapshot_date)
                    self.assertEqual(first.models, json.loads(json.dumps(DATA, default=str)))
                finally:
                    release.set()
                    for worker in threads:
                        worker.join(5)
            self.assertEqual(len(threads), 1)
            fresh = open_catalog(root=root, refresh=False)
            self.assertIsNotNone(fresh.lookup("anthropic", "https://api.anthropic.com", "fixture-refresh"))
            self.assertIsNone(first.lookup("anthropic", "https://api.anthropic.com", "fixture-refresh"))
