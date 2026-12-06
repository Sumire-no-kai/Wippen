import json
import os
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import httpx2
from openai import OpenAI

from bench.compaction.live import LiveRun
from bench.compaction.runner import cases, cuts_from, run_cut
from test_chat_completions import chunk, stream


class LiveBenchmarkWireTests(TestCase):
    def test_deepseek_probe_sends_replayable_history_and_usage_without_network(self):
        requests = []
        usage = {"prompt_tokens": 40, "completion_tokens": 5, "total_tokens": 45,
                 "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 40}

        def handle(request):
            requests.append(json.loads(request.content))
            return stream(chunk({"content": "UNKNOWN"}), chunk(finish="stop"), chunk(usage=usage))

        mock = OpenAI(
            api_key="fixture-key", base_url="https://api.deepseek.com", max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(handle)),
        )
        with TemporaryDirectory() as directory, ExitStack() as resources, patch.dict(
            os.environ, {"DEEPSEEK_API_KEY": "fixture-key"}, clear=True,
        ), patch("openai.OpenAI", return_value=mock):
            root = Path(directory)
            path, manifest = next(cases(None, None, root, "chat-completions"))
            cut = cuts_from(manifest)[0]
            live = LiveRun("deepseek", "deepseek-flash", Decimal("0.50"), resources)
            result = run_cut(path, cut, "uncompacted", root, 90_000, live=live)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(requests), len(cut.probes))
        self.assertGreater(live.spent, Decimal(0))
        wire = requests[0]
        self.assertEqual(wire["reasoning_effort"], "none")
        self.assertEqual(wire["tool_choice"], "none")
        self.assertTrue(wire["tools"])
        tool_calls = [call["id"] for item in wire["messages"] for call in item.get("tool_calls", ())]
        tool_results = [item["tool_call_id"] for item in wire["messages"] if item["role"] == "tool"]
        self.assertEqual(tool_calls, tool_results)
        self.assertTrue(tool_calls)
