import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import anthropic
import httpx2
from openai import OpenAI

from test_anthropic_run import stream as anthropic_stream
from test_chat_completions import USAGE as CHAT_USAGE, chunk as chat_chunk, stream as chat_stream
from test_openai_responses import ANSWER, CALL, REASONING, USAGE, sse, terminal
from catalog_fixture import cli_main
from wippen import cli
from wippen.providers.anthropic_messages import COMPACTION_BETA, INLINE_TOOLS_BETA, AnthropicSession
from wippen.providers.chat_completions import ChatCompletionsSession
from wippen.core.context import ContextLimits, ContextMeter, ContextPolicy, PreparedTurn
from wippen.core.events import EventLog
from wippen.core.loop import run
from wippen.core.messages import (
    AssistantMessage, Conversation, ModelError, ModelReply, NativeContent, ToolCall, UserMessage,
)
from wippen.providers.openai_responses import ResponsesSession
from wippen.tools.tool_loading import LOAD_TOOL, ToolLoading
from wippen.core.tool_registry import Tool, ToolApproval, ToolDefinition, ToolRegistry
from wippen.tools.file_tools import read_file_tool

MCP_NAME = "mcp_fixture_query"
MCP_TOOL = ToolDefinition(
    MCP_NAME, "Find a record by query.\nFull server instructions.",
    {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    source="mcp", read_only=False,
)


def chat_call(index, id, name, arguments):
    """Build a complete tool call fragment for the offline chat endpoint."""
    return {"index": index, "id": id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments),
    }}


def response_call(id, name, arguments):
    """Build a complete stateless Responses function item."""
    return {**CALL, "id": f"{id}-item", "call_id": id, "name": name, "arguments": json.dumps(arguments)}


def messages_call(id, name, arguments):
    """Build an Anthropic streamed block whose arguments arrive as a delta."""
    return anthropic_stream(
        {"type": "tool_use", "id": id, "name": name, "input": {}}, "tool_use",
        partial_json=json.dumps(arguments),
    )


class DeferredLoadingTests(unittest.TestCase):
    def run_fixture(self, build_session, responses, *, context_policy=ContextPolicy(), compact=None, denied=None):
        """Run the production loop and SDK adapters with an offline MCP handler and HTTP transport."""
        requests, counts, compactions = [], [], []
        queue = iter(responses)

        def handle(request):
            payload = json.loads(request.content)
            if request.url.path.endswith(("/count_tokens", "/input_tokens")):
                counts.append(payload)
                return httpx2.Response(200, json={"object": "response.input_tokens", "input_tokens": 120})
            if request.url.path.endswith("/compact") or "compaction" in payload:
                compactions.append((payload, request.headers.get("anthropic-beta")))
                return httpx2.Response(200, json=compact)
            requests.append((payload, request.headers.get("anthropic-beta")))
            return next(queue)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            handler = Mock(return_value="MCP record found.")
            approval = Mock(side_effect=lambda call: ToolApproval(call.name != denied, "user"))
            tools = [read_file_tool(root), Tool(MCP_TOOL, handler)]
            if denied:
                tools.append(Tool(ToolDefinition(denied, "Update", MCP_TOOL.parameters, source="mcp",
                                                 read_only=False), handler))
            registry = ToolRegistry(tools)
            transport = httpx2.MockTransport(handle)
            client, session = build_session(httpx2.Client(transport=transport), registry.definitions)
            with client, EventLog(root / "logs") as log:
                result = run(
                    session, log, root, conversation=Conversation.start("Find the record."), first_turn=1,
                    context_limits=ContextLimits(18_000),
                    max_turns=4, token_budget=10_000, on_text=lambda _: None,
                    registry=registry, approve_tool=approval, context_policy=context_policy,
                )
            events = [json.loads(line) for line in log.path.read_text().splitlines()]
        handler.assert_called_once_with({"query": "the record"})
        self.assertEqual(approval.call_count, 2 if denied else 1)
        self.assertEqual(result.stop_reason, "end_turn")
        self.assertEqual(len(requests), 3)
        if isinstance(session, ChatCompletionsSession):
            self.assertEqual(counts, [])
        elif compactions:
            self.assertGreaterEqual(len(counts), len(compactions))
        else:
            self.assertEqual(counts, [])
        return requests, events, compactions

    def assert_prefix(self, requests, field):
        """Verify the complete stable request parts and exact ordered array prefix."""
        for (before, before_beta), (after, after_beta) in zip(requests, requests[1:]):
            self.assertEqual({k: v for k, v in before.items() if k != field},
                             {k: v for k, v in after.items() if k != field})
            self.assertEqual(before[field], after[field][:len(before[field])])
            self.assertEqual(before_beta, after_beta)
        self.assertIn(MCP_NAME, json.dumps(requests[0][0]["tools"]))
        self.assertNotIn("Full server instructions", json.dumps(requests[0][0]["tools"]))
        self.assertNotIn('"query"', json.dumps(requests[0][0]["tools"]))

    @staticmethod
    def messages_session(http_client, definitions):
        client = anthropic.Anthropic(
            base_url="https://api.anthropic.com", api_key="fixture", max_retries=0, http_client=http_client,
        )
        return client, AnthropicSession(client, "claude-haiku-5-5", "Stable instructions", tools=definitions)

    @staticmethod
    def responses_session(http_client, definitions):
        client = OpenAI(
            base_url="https://api.openai.com/v1", api_key="fixture", max_retries=0, http_client=http_client,
        )
        return client, ResponsesSession(client, "gpt-6.2-sol", "Stable instructions", tools=definitions)

    @staticmethod
    def kimi_session(http_client, definitions):
        client = OpenAI(
            base_url="https://api.moonshot.ai/v1", api_key="fixture", max_retries=0, http_client=http_client,
        )
        return client, ChatCompletionsSession(client, "kimi-k3.1-pro", "Stable instructions", tools=definitions)

    def test_the_estimate_follows_the_declarations_that_each_adapter_sends(self):
        schema = {"type": "object", "properties": {f"option_{i}": {"type": "string"} for i in range(200)}}
        tool = replace(MCP_TOOL, parameters=schema)
        definition = {"name": tool.name, "description": tool.description, "input_schema": schema}
        summary = {"type": "compaction", "content": "Summary", "signature": "fixture", "tool_changes": [
            {"type": "tool_addition", "tool": {"type": "tool_definition", "definition": definition}}]}
        opaque = {"type": "compaction", "encrypted_content": "opaque"}
        kept = {"type": "additional_tools", "role": "developer", "tools": [
            {"type": "function", "name": tool.name, "parameters": schema}]}
        size = len(json.dumps(schema)) // 3
        for name, build, checkpoint, sent in (
            ("chat handoff", self.kimi_session, None, True),
            ("signed summary", self.messages_session, NativeContent("anthropic", (summary,)), False),
            ("opaque window", self.responses_session, NativeContent("openai", (opaque,)), True),
            ("window that kept a declaration", self.responses_session, NativeContent("openai", (kept, opaque)), True),
        ):
            bodies = []

            def handle(request):
                bodies.append(request.content)
                return httpx2.Response(400, json={"error": {"message": "fixture"}})

            client, session = build(httpx2.Client(transport=httpx2.MockTransport(handle)), (tool,))
            window = Conversation("Start", (UserMessage("Resume", kind="compaction_resume"),), checkpoint)
            estimates = []
            with self.subTest(name), client:
                for current in (window, replace(window, restored_tools=(tool,))):
                    estimates.append(ContextMeter().estimate(current, session.sent_tools(current), ""))
                    with self.assertRaises(ModelError):
                        session.prepare(current, allow_tools=True).send(lambda: None, lambda _: None)
                expected = size if sent else 0
                self.assertAlmostEqual((len(bodies[1]) - len(bodies[0])) / 3, expected, delta=size / 5)
                self.assertAlmostEqual(estimates[1] - estimates[0], expected, delta=size / 5)

    def test_messages_append_native_definition_after_results(self):
        requests, events, _ = self.run_fixture(self.messages_session, [
            messages_call("load", LOAD_TOOL, {"name": MCP_NAME}),
            messages_call("use", MCP_NAME, {"query": "the record"}),
            anthropic_stream({"type": "text", "text": ""}, "end_turn"),
        ])
        self.assert_prefix(requests, "messages")
        added = requests[1][0]["messages"][-1]
        self.assertEqual(requests[0][1], INLINE_TOOLS_BETA)
        self.assertEqual(requests[1][0]["messages"][-2]["content"][0]["tool_use_id"], "load")
        self.assertEqual(added, {"role": "system", "content": [{"type": "tool_addition", "tool": {
            "type": "tool_definition", "definition": {
                "name": MCP_NAME, "description": MCP_TOOL.description, "input_schema": MCP_TOOL.parameters,
            },
        }}]})
        self.assertEqual([event["data"]["definitions"][0]["name"] for event in events
                          if event["event"] == "tool.loaded"], [MCP_NAME])

    def test_repeated_load_points_to_the_call_without_running_or_redeclaring_it(self):
        requests, events, _ = self.run_fixture(self.responses_session, [
            sse(terminal([response_call("load", LOAD_TOOL, {"name": MCP_NAME})])),
            sse(terminal([response_call("again", LOAD_TOOL, {"name": MCP_NAME}),
                          response_call("use", MCP_NAME, {"query": "the record"})])),
            sse(terminal([ANSWER])),
        ])
        self.assert_prefix(requests, "input")
        self.assertEqual(sum(e["event"] == "tool.loaded" for e in events), 1)
        outputs = {item["call_id"]: item["output"] for item in requests[-1][0]["input"]
                   if item.get("type") == "function_call_output"}
        for call in ("load", "again"):
            self.assertIn(f"Call {MCP_NAME} directly", outputs[call])
            self.assertIn('Required keys: ["query"]', outputs[call])
        self.assertIn("already available", outputs["again"])
        self.assertIn("MCP record found.", outputs["use"])

    def test_repeated_loads_do_not_count_as_identical_failures(self):
        again = [sse(terminal([response_call(f"load-{n}", LOAD_TOOL, {"name": MCP_NAME})])) for n in range(4)]
        queue = iter([*again, sse(terminal([ANSWER]))])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            registry = ToolRegistry([read_file_tool(root), Tool(MCP_TOOL, Mock())])
            client, session = self.responses_session(
                httpx2.Client(transport=httpx2.MockTransport(lambda _: next(queue))), registry.definitions)
            with client, EventLog(root / "logs") as log:
                result = run(session, log, root, conversation=Conversation.start("Find it."), max_turns=6,
                             token_budget=None, context_limits=ContextLimits(18_000), on_text=lambda _: None,
                             registry=registry)
        self.assertEqual(result.stop_reason, "end_turn")

    def test_multi_load_then_separate_invocations_still_require_approval(self):
        other = "mcp_fixture_update"
        requests, events, _ = self.run_fixture(self.responses_session, [
            sse(terminal([response_call("one", LOAD_TOOL, {"name": MCP_NAME}),
                          response_call("two", LOAD_TOOL, {"name": other})])),
            sse(terminal([response_call("use", MCP_NAME, {"query": "the record"}),
                          response_call("deny", other, {"query": "changed"})])),
            sse(terminal([ANSWER])),
        ], denied=other)
        self.assert_prefix(requests, "input")
        handoff, declarations = requests[1][0]["input"][-2:]
        self.assertIn("No operations ran", handoff["output"])
        self.assertEqual([d["name"] for d in declarations["tools"]], [MCP_NAME, other])
        results = {row["data"]["call_id"]: row["data"] for row in events if row["event"] == "tool.finished"}
        self.assertFalse(results["use"]["is_error"])
        self.assertTrue(results["deny"]["is_error"])
        self.assertIn("MCP record found.", str(requests[2][0]["input"][-2:]))

    def test_responses_append_native_definition_after_results(self):
        requests, _, _ = self.run_fixture(self.responses_session, [
            sse(terminal([REASONING, response_call("load", LOAD_TOOL, {"name": MCP_NAME})])),
            sse(terminal([response_call("use", MCP_NAME, {"query": "the record"})])),
            sse(terminal([ANSWER])),
        ])
        self.assert_prefix(requests, "input")
        self.assertEqual(requests[0][0]["input"][0], {"role": "developer", "content": "Stable instructions"})
        self.assertEqual(requests[1][0]["input"][-2]["call_id"], "load")
        self.assertEqual(requests[1][0]["input"][-1], {"type": "additional_tools", "role": "developer", "tools": [{
            "type": "function", "name": MCP_NAME, "description": MCP_TOOL.description,
            "parameters": MCP_TOOL.parameters, "strict": False,
        }]})

    def test_kimi_redeclares_restored_tools_in_a_handoff_window(self):
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return chat_stream(chat_chunk({"content": "Done"}, finish="stop"), chat_chunk(usage=CHAT_USAGE))

        client, session = self.kimi_session(httpx2.Client(transport=httpx2.MockTransport(handle)), (MCP_TOOL,))
        with client:
            window = Conversation("Original", (UserMessage("Handoff", kind="compaction_resume"),),
                                  restored_tools=(MCP_TOOL,))
            session.prepare(window, allow_tools=True).send(lambda: None, lambda _: None)
        declaration = requests[0]["messages"][1]
        self.assertEqual(declaration["role"], "system")
        self.assertEqual(declaration["tools"][0]["function"]["name"], MCP_NAME)

    def test_kimi_keeps_same_batch_calls_ineligible_and_deduplicates_loading(self):
        requests, events, _ = self.run_fixture(self.kimi_session, [
            chat_stream(chat_chunk({"tool_calls": [
                chat_call(0, "load", LOAD_TOOL, {"name": MCP_NAME}),
                chat_call(1, "early", MCP_NAME, {"query": "the record"}),
                chat_call(2, "duplicate", LOAD_TOOL, {"name": MCP_NAME}),
                chat_call(3, "unknown", LOAD_TOOL, {"name": "missing"}),
            ]}), chat_chunk(finish="tool_calls"), chat_chunk(usage=CHAT_USAGE)),
            chat_stream(chat_chunk({"tool_calls": [chat_call(0, "use", MCP_NAME, {"query": "the record"})]}),
                        chat_chunk(finish="tool_calls"), chat_chunk(usage=CHAT_USAGE)),
            chat_stream(chat_chunk({"content": "MCP record found."}), chat_chunk(finish="stop"),
                        chat_chunk(usage=CHAT_USAGE)),
        ])
        self.assert_prefix(requests, "messages")
        self.assertEqual(requests[1][0]["messages"][-1], {"role": "system", "tools": [{
            "type": "function", "function": {
                "name": MCP_NAME, "description": MCP_TOOL.description, "parameters": MCP_TOOL.parameters,
            },
        }]})
        finished = {event["data"]["call_id"]: event for event in events if event["event"] == "tool.finished"}
        self.assertTrue(finished["early"]["data"]["is_error"])
        self.assertTrue(finished["unknown"]["data"]["is_error"])
        loaded = next(event for event in events if event["event"] == "tool.loaded")
        self.assertEqual(len(loaded["data"]["definitions"]), 1)
        self.assertLess(finished["unknown"]["sequence"], loaded["sequence"])

    def test_unknown_endpoints_and_models_use_complete_startup_schemas(self):
        for endpoint, model in (
            ("https://api.deepseek.com", "deepseek-flash"),
            ("https://api.moonshot.ai/v1", "kimi-k3.1-pro-highspeed"),
            ("https://unverified.test/v1", "kimi-k3"),
        ):
            with self.subTest(endpoint=endpoint, model=model), OpenAI(base_url=endpoint, api_key="fixture") as client:
                session = ChatCompletionsSession(client, model, "Stable instructions", tools=(MCP_TOOL,))
                self.assertFalse(session.tool_loading.active)
                self.assertEqual(session.tools[0]["function"]["parameters"], MCP_TOOL.parameters)
                self.assertEqual(session.tool_loading.resolve_call(ToolCall("call", MCP_NAME, {}), set()), (None, None))

    def test_unexpected_loader_arguments_and_reserved_name_remain_safe(self):
        catalog = ToolLoading((MCP_TOOL,), enabled=True)
        result, definition = catalog.resolve_call(ToolCall("load", LOAD_TOOL, {"name": []}), set())
        self.assertTrue(result.is_error)
        self.assertIsNone(definition)
        collision = ToolDefinition(LOAD_TOOL, "Local tool", {"type": "object"})
        self.assertEqual(ToolLoading((MCP_TOOL, collision), enabled=True).startup_tools, (MCP_TOOL, collision))

    def test_cancelled_batch_pairs_every_call_and_resumes_loaded_tool_in_a_later_run(self):
        def interrupted(_):
            raise KeyboardInterrupt

        def prepared(message, stop_reason):
            reply = ModelReply(message, stop_reason, stop_reason, {"total_tokens": 1}, 1)
            return PreparedTurn(10, None, lambda *_: reply)

        calls = (
            ToolCall("load", LOAD_TOOL, {"name": MCP_NAME}),
            ToolCall("interrupted", "interrupt", {}),
            ToolCall("skipped", MCP_NAME, {"query": "too late"}),
        )
        handler = Mock(return_value="MCP answer")
        registry = ToolRegistry((
            Tool(MCP_TOOL, handler),
            Tool(ToolDefinition("interrupt", "Simulate cancellation", {"type": "object"}), interrupted),
        ))
        session = Mock()
        session.tools = ()
        session.sent_tools.return_value = ()
        session.compact_window = None
        session.tool_loading = ToolLoading(registry.definitions, enabled=True)
        session.prepare.side_effect = [
            prepared(AssistantMessage("", calls), "tool_use"),
            prepared(AssistantMessage("", (ToolCall("use", MCP_NAME, {"query": "continue"}),)), "tool_use"),
            prepared(AssistantMessage("done"), "end_turn"),
        ]
        options = dict(
            context_limits=ContextLimits(1000), max_turns=2, token_budget=10, on_text=lambda _: None,
            registry=registry, approve_tool=lambda _: ToolApproval(True, "--yes"),
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with EventLog(root) as log:
                first = run(session, log, root, conversation=Conversation.start("Load it."), first_turn=4, **options)
                self.assertEqual((first.stop_reason, first.last_turn), ("cancelled", 4))
                batch = first.conversation.messages[-1]
                self.assertEqual([(item.call_id, item.is_error) for item in batch.results], [
                    ("load", False), ("interrupted", True), ("skipped", True),
                ])
                self.assertEqual(batch.loaded_tools, (MCP_TOOL,))
                handler.assert_not_called()
                resumed = first.conversation.append(UserMessage("Use it."))
                second = run(session, log, root, conversation=resumed, first_turn=5, **options)
                self.assertEqual(second.last_turn, 6)
                handler.assert_called_once_with({"query": "continue"})
            events = [json.loads(line) for line in log.path.read_text().splitlines()]
        self.assertEqual(
            [event["event"] for event in events if event["event"] in ("tool.loaded", "session.finished")],
            ["tool.loaded"],
        )

    def test_noninteractive_cli_loads_a_discovered_stdio_tool(self):
        name = "mcp__fixture__echo"
        requests = []
        responses = iter([
            messages_call("load", LOAD_TOOL, {"name": name}),
            messages_call("use", name, {"text": "loaded through the CLI"}),
            anthropic_stream({"type": "text", "text": ""}, "end_turn"),
        ])

        def handle(request):
            if request.url.path.endswith("/count_tokens"):
                return httpx2.Response(200, json={"input_tokens": 120})
            requests.append(json.loads(request.content))
            return next(responses)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            # This test targets deferred loading and runs on workers without
            # a native sandbox. Native discovery has its own qualification.
            settings = root / "wippen"
            settings.mkdir()
            (settings / "config.json").write_text('{"shell_sandbox":false}', encoding="utf-8")
            fixture = Path(__file__).parent / "fixtures" / "mcp_server.py"
            server = json.dumps({"transport": "stdio", "command": sys.executable, "args": [str(fixture)]})
            client = anthropic.Anthropic(
                base_url="https://api.anthropic.com", api_key="fixture", max_retries=0,
                http_client=httpx2.Client(transport=httpx2.MockTransport(handle)),
            )
            output = io.StringIO()
            with (
                patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root), "ANTHROPIC_API_KEY": "fixture"}, clear=True),
                patch.object(cli, "load_dotenv"), patch("anthropic.Anthropic", return_value=client),
                redirect_stdout(output), redirect_stderr(io.StringIO()),
            ):
                code = cli_main([
                    "--provider", "anthropic", "--workdir", directory, "--log-dir", str(root / "logs"),
                    "--max-turns", "4", "--mcp-server", f"fixture={server}", "--yes", "Echo the message",
                ])
            events = [json.loads(line) for line in Path(json.loads(output.getvalue())["event_log"]).read_text().splitlines()]
        self.assertEqual(code, 0)
        self.assertEqual(events[0]["data"]["tool_loading"], "inline")
        startup_names = [tool["name"] for tool in requests[0]["tools"]]
        self.assertIn("read_file", startup_names)
        self.assertNotIn(name, startup_names)
        self.assertEqual(startup_names[-1], LOAD_TOOL)
        self.assertEqual(requests[1]["messages"][-1]["content"][0]["tool"]["definition"]["name"], name)
        self.assertEqual(requests[-1]["messages"][-1]["content"][0]["content"], "loaded through the CLI")

    def test_responses_redeclares_tools_after_standalone_compaction(self):
        checkpoint = {"type": "compaction", "id": "cmp_fixture", "encrypted_content": "opaque"}
        requests, events, compactions = self.run_fixture(self.responses_session, [
            sse(terminal([response_call("load", LOAD_TOOL, {"name": MCP_NAME})])),
            sse(terminal([response_call("use", MCP_NAME, {"query": "the record"})])),
            sse(terminal([ANSWER])),
        ], context_policy=ContextPolicy(compact_at=100), compact={"output": [checkpoint], "usage": USAGE})
        # The second turn grew by less than the 10% cooldown.
        self.assertEqual(len(compactions), 1)
        self.assertEqual(compactions[0][0]["input"][-1]["type"], "additional_tools")
        self.assertEqual(requests[1][0]["input"][1], checkpoint)
        self.assertEqual(requests[1][0]["input"][2], compactions[0][0]["input"][-1])
        self.assertEqual(requests[0][0]["tools"], requests[1][0]["tools"])
        self.assertEqual(requests[2][0]["input"][2], requests[1][0]["input"][2])
        for event in (event for event in events if event["event"] == "context.compacted"):
            self.assertEqual(event["data"]["window"]["restored_tools"][0]["name"], MCP_NAME)

    def test_messages_compaction_keeps_latest_tool_results_with_inline_addition(self):
        pinned = {"type": "compaction", "content": "Earlier user request.", "signature": "signed"}
        requests, _, compactions = self.run_fixture(self.messages_session, [
            messages_call("load", LOAD_TOOL, {"name": MCP_NAME}),
            messages_call("use", MCP_NAME, {"query": "the record"}),
            anthropic_stream({"type": "text", "text": ""}, "end_turn"),
        ], context_policy=ContextPolicy(compact_after_turn=1), compact={
            "id": "msg-summary", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
            "content": [pinned], "stop_reason": "compaction", "usage": {"input_tokens": 10, "output_tokens": 0},
        })
        self.assertEqual(compactions[0][0]["messages"], requests[0][0]["messages"])
        self.assertEqual(set(compactions[0][1].split(",")), {COMPACTION_BETA, INLINE_TOOLS_BETA})
        replacement = requests[1][0]["messages"]
        self.assertEqual(replacement[0]["content"][0], pinned)
        self.assertEqual(replacement[2]["content"][0]["tool_use_id"], "load")
        self.assertIn("Find the record.", replacement[2]["content"][1]["text"])
        self.assertEqual(replacement[3]["content"][0]["type"], "tool_addition")

    def test_messages_replays_tool_changes_from_a_compacted_range(self):
        definition = {"type": "custom", "name": MCP_NAME, "description": MCP_TOOL.description,
                      "input_schema": MCP_TOOL.parameters}
        pinned = {
            "type": "compaction", "content": "Earlier user request.", "signature": "signed",
            "tool_changes": [{"type": "tool_addition", "tool": {"type": "tool_definition", "definition": definition}}],
        }
        requests, events, compactions = self.run_fixture(self.messages_session, [
            messages_call("load", LOAD_TOOL, {"name": MCP_NAME}),
            messages_call("use", MCP_NAME, {"query": "the record"}),
            anthropic_stream({"type": "text", "text": ""}, "end_turn"),
        ], context_policy=ContextPolicy(compact_after_turn=2), compact={
            "id": "msg-summary", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
            "content": [pinned], "stop_reason": "compaction", "usage": {"input_tokens": 10, "output_tokens": 0},
        })
        self.assertEqual(compactions[0][0]["messages"], requests[1][0]["messages"])
        self.assertEqual(requests[2][0]["messages"][0]["content"][0], pinned)
        event = next(event for event in events if event["event"] == "context.compacted")
        self.assertEqual(event["data"]["window"]["checkpoint"]["items"], [pinned])
