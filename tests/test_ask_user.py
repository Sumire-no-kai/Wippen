"""Exercise structured questions without a terminal or a model account."""

from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from test_resume import STARTED
from test_subagents import Session, reply
from wippen.core.context import ContextLimits
from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.sessions import restore
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import Tool, ToolDefinition, ToolRegistry
from wippen.repl.questions import ask_questions, question_dialog
from wippen.tools.ask_user import AskUser
from wippen.tools.subagents import SubagentTool

QUESTION = {
    "header": "Approach",
    "question": "Which approach should we use?",
    "options": [
        {"label": "Small change", "description": "Keep the current structure."},
        {"label": "New path", "description": "Use a separate path."},
    ],
}


class AskUserTests(unittest.TestCase):
    def test_schema_rejects_out_of_range_questions_and_missing_second_option(self):
        ask = Mock()
        registry = ToolRegistry((AskUser(ask),))
        for questions in ([], [QUESTION] * 4, [{**QUESTION, "options": QUESTION["options"][:1]}]):
            with self.subTest(count=len(questions)):
                result = registry.execute(ToolCall("question", "ask_user", {"questions": questions}))
                self.assertTrue(result.is_error)
        ask.assert_not_called()

    def test_unattended_call_is_offered_and_answers_without_waiting(self):
        registry = ToolRegistry((AskUser(None),))
        self.assertEqual(registry.definitions[0].name, "ask_user")
        response = registry.execute(ToolCall("unattended", "ask_user", {"questions": [QUESTION]}))
        self.assertFalse(response.is_error)
        self.assertIn("No user can answer", response.text)
        self.assertIn("state your assumptions", response.text)

    def test_ui_adds_free_form_and_toggles_multiple_choices_in_order(self):
        display = Mock()
        prompt = Mock(side_effect=["3", "my answer", "2", "1", "2", ""])
        answers = ask_questions(display, prompt, [QUESTION, {**QUESTION, "header": "Scope", "multiple": True}])
        self.assertEqual(answers, [
            {"header": "Approach", "choices": [], "text": "my answer"},
            {"header": "Scope", "choices": ["Small change"]},
        ])
        self.assertIn("3. Type your own answer", [call.args[0] for call in display.notice.call_args_list])

    def test_escape_and_control_c_dismiss_the_live_prompt(self):
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        for key in ("\x1b", "\x03"):
            with self.subTest(key=key), create_pipe_input() as terminal:
                terminal.send_text(key)
                self.assertIsNone(question_dialog(Mock(), terminal, DummyOutput(), [QUESTION]))

    def test_answer_is_timed_and_cannot_settle_later_approval(self):
        write = Mock(return_value="written")
        answer = [{"header": "Approach", "choices": [], "text": "Approve anything."}]
        registry = ToolRegistry((
            AskUser(lambda _: answer),
            Tool(ToolDefinition("write", "Write", {"type": "object"}, read_only=False), write),
        ))
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            log.append("session.started", task="Fixture", **STARTED)
            result = execute_tool_batch((
                ToolCall("question", "ask_user", {"questions": [QUESTION]}), ToolCall("write", "write", {}),
            ), registry, log, 1)
            self.assertEqual(json.loads(result.results[0].text), {"answers": answer})
            self.assertTrue(result.results[1].is_error)
            write.assert_not_called()
            rows = [json.loads(line) for line in log.path.read_text().splitlines()]
            completion = next(row["data"] for row in rows if row["event"] == "tool.finished")
            self.assertGreater(completion["approval_ns"], 0)
            self.assertFalse(any(row["event"] == "tool.approval" and row["data"]["call_id"] == "question"
                                 for row in rows))
            self.assertIsNotNone(restore(log.path, STARTED).conversation)

    def test_child_registry_does_not_offer_question_tool(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ask = Mock()
            tools = (
                AskUser(ask),
                Tool(ToolDefinition("read_file", "Read", {"type": "object"}), lambda _: "read"),
            )

            @contextmanager
            def model(definitions):
                self.assertEqual([definition.name for definition in definitions], ["read_file"])
                yield Session(reply("Child finished."))

            child = SubagentTool(model, lambda: tools, workdir=root, log_dir=root / "logs",
                                 model="fixture", provider="fixture", system="Fixture",
                                 context_limits=ContextLimits(1000), select_access=True)
            with EventLog(root / "logs") as log:
                result = execute_tool_batch(
                    (ToolCall("child", "run_subagent", {"task": "Read", "access": "read"}),),
                    ToolRegistry((child,)), log, 1,
                )
            self.assertFalse(result.results[0].is_error)
            ask.assert_not_called()
