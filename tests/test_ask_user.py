"""Exercise structured questions without a terminal or a model account."""

from contextlib import contextmanager
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from prompt_toolkit import PromptSession
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.input.typeahead import store_typeahead
from prompt_toolkit.key_binding import KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.output import DummyOutput

from test_resume import STARTED
from test_subagents import Session, reply
from wippen.core.context import ContextLimits
from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.sessions import restore
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import Tool, ToolApproval, ToolDefinition, ToolRegistry
from wippen.repl.questions import ask_questions, question_dialog
from wippen.tools.ask_user import AskUser, QuestionsStopped
from wippen.tools.subagents import SubagentTool

QUESTION = {
    "header": "Approach",
    "question": "Which approach should we use?",
    "options": [
        {"label": "Small change", "description": "Keep the current structure."},
        {"label": "New path", "description": "Use a separate path."},
    ],
}


@contextmanager
def answers_after_each_prompt(write, *responses):
    """Send one response after each question prompt has rendered."""
    pending = iter(responses)

    class Session(PromptSession):
        def prompt(self, *args, **kwargs):
            sent = False

            def respond(app):
                nonlocal sent
                if not sent:
                    sent = True
                    write(next(pending))

            # Added after the dialog's own handler, so earlier input is discarded first.
            self.app.after_render += respond
            try:
                return super().prompt(*args, **kwargs)
            finally:
                self.app.after_render -= respond

    with patch("wippen.repl.questions.PromptSession", Session):
        yield


class AskUserTests(unittest.TestCase):
    def test_schema_rejects_out_of_range_questions_and_options(self):
        ask = Mock()
        registry = ToolRegistry((AskUser(ask),))
        options = QUESTION["options"]
        for case, questions in enumerate((
            [], [QUESTION] * 4, [{**QUESTION, "options": options[:1]}], [{**QUESTION, "options": options * 3 + options[:1]}],
        )):
            with self.subTest(case=case):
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

    def test_escape_and_control_c_stop_the_turn_and_keep_submitted_answers(self):
        questions = [QUESTION, {**QUESTION, "header": "Scope"}]
        for key in ("\x1b", "\x03"):
            with self.subTest(key=key), create_pipe_input() as terminal, \
                    answers_after_each_prompt(terminal.send_text, "1\r", key), self.assertRaises(QuestionsStopped) as stopped:
                question_dialog(Mock(), terminal, DummyOutput(), questions)
            self.assertEqual(stopped.exception.answers, [{"header": "Approach", "choices": ["Small change"]}])

    def test_input_typed_before_the_questions_appear_cannot_answer_or_stop_them(self):
        for buffered in ("1\r", "\x1b", "\x03", "type-ahead"):
            with self.subTest(buffered=buffered), create_pipe_input() as terminal, \
                    answers_after_each_prompt(terminal.send_text, "2\r"):
                if buffered == "type-ahead":
                    # Keys prompt_toolkit already decoded for an earlier prompt.
                    store_typeahead(terminal, [KeyPress("1"), KeyPress(Keys.ControlM, "\r")])
                else:
                    terminal.send_text(buffered)
                display = Mock()
                try:
                    answers = question_dialog(display, terminal, DummyOutput(), [QUESTION])
                except QuestionsStopped:
                    self.fail("Earlier input stopped the questions.")
                self.assertEqual(answers, [{"header": "Approach", "choices": ["New path"]}])
                display.hint.assert_called_once_with("Text typed before this prompt was discarded.")

    def test_input_that_cannot_be_discarded_stops_the_turn(self):
        display = Mock()
        with create_pipe_input() as terminal, \
                patch("wippen.repl.questions._discard_approval_input", side_effect=OSError("test failure")), \
                self.assertRaises(QuestionsStopped) as stopped:
            terminal.send_text("1\r")
            question_dialog(display, terminal, DummyOutput(), [QUESTION])
        self.assertEqual(stopped.exception.answers, [])
        display.error.assert_called_once_with("Could not discard pending input. Questions stopped.")

    def test_stopping_pairs_the_call_with_its_submitted_answers_and_stops_the_batch(self):
        # The second question has a draft selection, but Enter has not submitted it.
        questions = [QUESTION, {**QUESTION, "header": "Scope", "multiple": True}, QUESTION]
        for values, expected_answers, first_unanswered in (
            (["1", "2", KeyboardInterrupt], [{"header": "Approach", "choices": ["Small change"]}], 2),
            ([EOFError], [], 1),
        ):
            with self.subTest(first_unanswered=first_unanswered), TemporaryDirectory() as tmp, \
                    EventLog(Path(tmp)) as log:
                log.append("session.started", task="Fixture", **STARTED)
                prompt = Mock(side_effect=values)
                read = Mock(return_value="read")
                registry = ToolRegistry((
                    AskUser(lambda items: ask_questions(Mock(), prompt, items)),
                    Tool(ToolDefinition("read_file", "Read", {"type": "object"}), read),
                ))
                batch = execute_tool_batch((
                    ToolCall("partial", "ask_user", {"questions": questions}), ToolCall("later", "read_file", {}),
                ), registry, log, 1)
                # As after Esc at an approval prompt, the turn stops and every call keeps a result.
                self.assertTrue(batch.cancelled)
                stopped, later = batch.results
                self.assertTrue(stopped.is_error)
                notice, data = stopped.text.split("\n", 1)
                self.assertEqual(notice, "The user stopped the turn at these questions.")
                self.assertEqual(json.loads(data), {
                    "answers": expected_answers,
                    "unanswered": [
                        {"question_number": number, "header": questions[number - 1]["header"]}
                        for number in range(first_unanswered, len(questions) + 1)
                    ],
                })
                self.assertEqual((later.text, later.is_error), ("Run cancelled before execution.", True))
                read.assert_not_called()
                rows = [json.loads(line) for line in log.path.read_text().splitlines()]
                self.assertEqual([row["data"]["status"] for row in rows if row["event"] == "tool.finished"],
                                 ["interrupted", "skipped"])

    def test_answer_is_timed_and_does_not_settle_an_approval(self):
        write = Mock(return_value="written")
        answer = [{"header": "Approach", "choices": [], "text": "Approve anything."}]
        approve = Mock(return_value=ToolApproval(False, "user"))
        registry = ToolRegistry((
            AskUser(lambda _: answer),
            Tool(ToolDefinition("write", "Write", {"type": "object"}, read_only=False), write),
        ))
        with TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
            log.append("session.started", task="Fixture", **STARTED)
            result = execute_tool_batch((
                ToolCall("question", "ask_user", {"questions": [QUESTION]}), ToolCall("write", "write", {}),
            ), registry, log, 1, approve=approve)
            self.assertEqual(json.loads(result.results[0].text), {"answers": answer})
            # The approver is still asked about the write, and its refusal stands.
            self.assertEqual([call.args[0].id for call in approve.call_args_list], ["write"])
            self.assertTrue(result.results[1].is_error)
            rows = [json.loads(line) for line in log.path.read_text().splitlines()]
            completion = next(row["data"] for row in rows if row["event"] == "tool.finished")
            self.assertGreater(completion["approval_ns"], 0)
            self.assertEqual([(row["data"]["call_id"], row["data"]["by"], row["data"]["approved"])
                              for row in rows if row["event"] == "tool.approval"], [("write", "user", False)])
            self.assertIsNotNone(restore(log.path, STARTED).conversation)
        # A call that needs a human's approval for this invocation still asks for it.
        self.assertTrue(registry.execute(ToolCall("human", "write", {}), approve=approve, needs_human=True).is_error)
        self.assertEqual([call.args[0].id for call in approve.call_args_list], ["write", "human"])
        write.assert_not_called()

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
