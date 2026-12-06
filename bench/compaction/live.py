"""Explicit opt-in to using official provider endpoints for the benchmark."""

import os
from datetime import datetime, timezone
from decimal import Decimal

from wippen.core.context import DEFAULT_OUTPUT_TOKENS
from wippen.core.tool_registry import ToolDefinition
from wippen.providers.presets import CHAT_PRESETS
from wippen.providers.pricing import price_call, price_is_known

PROVIDERS = ("anthropic", "openai", *CHAT_PRESETS)
FIXTURE_TOOLS = tuple(
    ToolDefinition(name, "A tool represented in the synthetic coding history.", {"type": "object"})
    for name in ("run_command", "edit_file", "mcp__catalog__lookup", "subagent")
)
# A probe asks for one short exact value. Compaction requests keep Wippen's
# shipped output limit, so a summary is not cut short or rejected for length.
PROBE_OUTPUT_TOKENS = 512


class LiveRun:
    """Stop before the next operation when measured spend reaches the limit."""

    def __init__(self, provider: str, model: str, max_cost: Decimal, resources):
        self.provider, self.model, self.max_cost = provider, model, max_cost
        self.spent = Decimal(0)
        self.protocol = "chat-completions" if provider in CHAT_PRESETS else provider
        if provider == "anthropic":
            from anthropic import Anthropic as Client
            from wippen.providers.anthropic_messages import AnthropicSession as Session
            origin, base_url, env = "https://api.anthropic.com", "https://api.anthropic.com", "ANTHROPIC_API_KEY"
        elif provider == "openai":
            from openai import OpenAI as Client
            from wippen.providers.openai_responses import ResponsesSession as Session
            origin, base_url, env = "https://api.openai.com", "https://api.openai.com/v1", "OPENAI_API_KEY"
        else:
            from urllib.parse import urlsplit
            from openai import OpenAI as Client
            from wippen.providers.chat_completions import ChatCompletionsSession as Session
            preset = CHAT_PRESETS[provider]
            endpoint = urlsplit(preset.base_url)
            origin, base_url, env = f"{endpoint.scheme}://{endpoint.netloc}", preset.base_url, preset.key_env
        self.identity = {"provider": self.protocol, "model": model, "configuration": {"endpoint_origin": origin}}
        if not price_is_known(self.protocol, origin, model):
            raise ValueError("There is no benchmark price for this exact model and endpoint.")
        if not (key := os.environ.get(env)):
            raise ValueError(f"Set {env} to use this benchmark provider.")
        self.client = resources.enter_context(Client(api_key=key, base_url=base_url, max_retries=0))
        self.session_type = Session

    def session(self, state, *, native: bool, probe: bool = False):
        started = state.started
        options = {}
        if self.provider == "deepseek" and started.get("model") == "synthetic":
            # DeepSeek thinks by default, and with tools present it requires
            # every earlier `reasoning_content` back (checked 2026-12-06,
            # https://api-docs.deepseek.com/guides/thinking_mode/). Fixture
            # histories have none, so use the documented switch to turn it off.
            # Test reasoning compatibility separately with captured native outputs.
            options["request_options"] = {"extra_body": {"thinking": {"type": "disabled"}}}
        output_tokens = PROBE_OUTPUT_TOKENS if probe else DEFAULT_OUTPUT_TOKENS
        session = self.session_type(
            self.client, self.model, started.get("system", ""), output_tokens=output_tokens, tools=FIXTURE_TOOLS,
            **options,
        )
        if started.get("tools") and started.get("provider") == self.protocol:
            session.tools = tuple(started["tools"])
            session.tool_loading.restore_catalog(state.deferred_tools or (), inline=started.get("tool_loading") == "inline")
        if not native:
            session.compact_window = None
        return session

    def admit(self) -> None:
        if self.spent >= self.max_cost:
            raise ValueError(f"Benchmark reached its USD spending limit after USD {self.spent:f} in measured charges.")

    def charge(self, usage, *, service_tier=None, compaction=False) -> None:
        amount = price_call(self.identity, usage, datetime.now(timezone.utc),
                            service_tier=service_tier, compaction=compaction)
        if amount is None:
            raise ValueError("Benchmark stopped because an operation has an unknown charge.")
        self.spent += amount

    def charge_compaction(self, records: list[dict], *, native: bool) -> None:
        for row in records:
            if row.get("billing") == "http_rejected":
                continue
            self.charge(row.get("usage"), service_tier=row.get("service_tier"), compaction=native)
