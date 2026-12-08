"""Exercise the benchmark Messages route through the SDK without network access."""

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import anthropic
import httpx2

from catalog_fixture import cli_main
from test_repl import sse
from wippen import cli


BASE_URL = "https://openrouter.ai/api"
KIMI = "moonshotai/kimi-k3.1-pro"
DEEPSEEK = "deepseek/deepseek-v4.1-flash-1017"
CLIENT = anthropic.Anthropic


class OpenRouterMessagesTests(unittest.TestCase):
    def run_cli(self, model=KIMI, effort="max", *, with_key=True, extra=()):
        requests = []

        def receive(request):
            self.assertEqual(request.url.path, "/api/v1/messages")
            self.assertEqual(request.url.host, "openrouter.ai")
            self.assertEqual(request.headers.get("authorization"), "Bearer fixture-router")
            self.assertNotIn("x-api-key", request.headers)
            requests.append(json.loads(request.content))
            return sse("end_turn", text="Fixture.")

        def client(**kwargs):
            http_client = kwargs["http_client"]
            self.assertFalse(http_client.follow_redirects)
            http_client.close()
            kwargs["http_client"] = httpx2.Client(transport=httpx2.MockTransport(receive))
            return CLIENT(**kwargs)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            env = {"ANTHROPIC_API_KEY": "fixture-anthropic", "XDG_CONFIG_HOME": str(root / "config")}
            if with_key:
                env["OPENROUTER_API_KEY"] = "fixture-router"
            argv = ["--provider", "anthropic", "--base-url", BASE_URL, "--model", model,
                    "--reasoning-effort", effort, "--workdir", directory, "--log-dir", str(root / "logs"),
                    *extra, "Reply with Fixture."]
            out, err = io.StringIO(), io.StringIO()
            with (patch.dict(os.environ, env, clear=True), patch.object(cli, "load_dotenv"),
                  patch.object(anthropic, "Anthropic", side_effect=client) as factory,
                  redirect_stdout(out), redirect_stderr(err)):
                try:
                    code = cli_main(argv)
                except SystemExit as exc:
                    self.assertEqual(exc.code, 2)
                    factory.assert_not_called()
                    return err.getvalue()
            self.assertEqual(code, 0, err.getvalue())
            result = json.loads(out.getvalue())
            self.assertEqual(result["answer"], "Fixture.")
            with Path(result["event_log"]).open(encoding="utf-8") as log:
                started = json.loads(next(log))["data"]
            return requests, started

    def assert_benchmark_request(self, model):
        requests, started = self.run_cli(model)
        self.assertEqual(len(requests), 1)
        body = requests[0]
        self.assertEqual(body["model"], model)
        self.assertIs(body["stream"], True)
        self.assertEqual(body["max_tokens"], 128_000)
        self.assertEqual(body["output_config"], {"effort": "max"})
        self.assertEqual(body["thinking"], {"type": "adaptive", "display": "updates"})
        self.assertEqual(body["context_management"], {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]})
        self.assertEqual(started["provider"], "anthropic")
        self.assertEqual(started["model"], model)
        self.assertEqual(started["configuration"]["endpoint_origin"], "https://openrouter.ai")
        self.assertEqual(started["request_options"], {
            name: body[name] for name in ("max_tokens", "output_config", "thinking", "context_management")
        })

    def test_kimi_row_matches_claude_code_request(self):
        self.assert_benchmark_request(KIMI)

    def test_deepseek_row_matches_claude_code_request(self):
        self.assert_benchmark_request(DEEPSEEK)

    def test_gateway_refuses_unverified_effort_and_model(self):
        for model, effort in ((KIMI, "high"), ("moonshotai/kimi-k3", "max"),
                              (DEEPSEEK, "xhigh"), ("deepseek/deepseek-v4.1-flash", "max")):
            with self.subTest(model=model, effort=effort):
                self.assertIn("does not support reasoning effort", self.run_cli(model, effort))

    def test_gateway_requires_its_own_key(self):
        self.assertIn("requires OPENROUTER_API_KEY", self.run_cli(with_key=False))

    def test_final_turn_keeps_the_system_reminder_and_reasoning(self):
        requests, _ = self.run_cli(extra=("--max-turns", "1"))
        self.assertEqual([message["role"] for message in requests[0]["messages"]], ["user", "system"])
        self.assertEqual(requests[0]["tool_choice"], {"type": "none"})
        self.assertEqual(requests[0]["output_config"], {"effort": "max"})
