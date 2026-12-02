import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.core.context import ContextLimits, InputCount, PreparedTurn
from wippen.core.events import EventLog
from wippen.core.loop import ModelSession, run
from wippen.core.messages import AssistantMessage, Conversation, ModelReply, NativeContent, ToolCall
from wippen.core.tool_registry import Tool, ToolDefinition, ToolRegistry


class UnlimitedRunTests(unittest.TestCase):
    def test_without_limits_the_loop_runs_until_the_model_stops(self):
        rounds = 12
        allowed = []

        class Session(ModelSession):
            tools = ()

            def prepare(self, conversation, *, allow_tools):
                allowed.append(allow_tools)
                calls = (ToolCall(f"c{len(allowed)}", "look", {}),) if len(allowed) <= rounds else ()
                message = AssistantMessage("" if calls else "Done.", calls, NativeContent("anthropic", ()))
                stop = "tool_use" if calls else "end_turn"
                reply = ModelReply(message, stop, stop, {}, 50_000)
                return PreparedTurn(100, lambda: InputCount(10), lambda on_output, on_text: reply)

        registry = ToolRegistry((Tool(ToolDefinition("look", "A fixture", {"type": "object"}), lambda arguments: "ok"),))
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            result = run(
                Session(), log, Path(tmp), conversation=Conversation.start("Look around."),
                context_limits=ContextLimits(10_000_000), max_turns=None, token_budget=None,
                on_text=lambda _: None, registry=registry,
            )
            started = [json.loads(line)["data"] for line in log.path.read_text().splitlines()
                       if json.loads(line)["event"] == "turn.started"]
        # Past the old defaults of 10 turns and 100,000 tokens, tools stay available.
        self.assertEqual((result.stop_reason, result.answer, result.last_turn), ("end_turn", "Done.", rounds + 1))
        self.assertEqual(result.tokens, (rounds + 1) * 50_000)
        self.assertTrue(all(allowed))
        self.assertTrue(all(turn["allow_tools"] for turn in started))


if __name__ == "__main__":
    unittest.main()
