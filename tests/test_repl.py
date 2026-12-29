import asyncio
import io
import json
import os
import sys
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

if sys.platform != "win32":
    import pty
    import termios

import anthropic
import httpx2
from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.input.typeahead import store_typeahead
if sys.platform != "win32":
    from prompt_toolkit.input.vt100 import Vt100Input
from prompt_toolkit.key_binding import KeyPress
from prompt_toolkit.output import ColorDepth, DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput
from prompt_toolkit.output.vt100 import Vt100_Output

from catalog_fixture import cli_main
from wippen import cli
from wippen.providers.anthropic_messages import AnthropicSession
from wippen.core.context import ContextLimits, ContextPolicy, InputCount, PreparedTurn
from wippen.repl.display import ReplyTiming
from wippen.core.events import EventLog
from wippen.repl.interaction import Approval, ApprovalChoice, ApprovalRequest, Command
from wippen.core.loop import ModelSession, run
from wippen.core.messages import (
    FINAL_TURN, AssistantMessage, Conversation, ModelReply, NativeContent, ToolCall, ToolMessage, ToolResult,
    UserMessage,
)
from wippen.core.session_open import CurrentLog
from wippen.repl.session import Repl, ReplSettings, SlashCommands
from wippen.core.tool_batches import RepeatedFailure
from wippen.core.tool_registry import Tool, ToolApproval, ToolDefinition, ToolRegistry
from wippen.tools.file_tools import read_file_tool


def sse(stop_reason, *, text=None, tool=None):
    """One Anthropic Messages stream with a single text or tool_use block."""
    if tool is None:
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": text}
    else:
        block = {"type": "tool_use", "id": tool[0], "name": "read_file", "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(tool[1])}
    events = [
        {"type": "message_start", "message": {
            "id": "msg", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 20, "output_tokens": 0},
        }},
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
         "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=body)


class MockAnthropic:
    """Answers count_tokens and replays queued message streams, keeping each request body."""

    def __init__(self, *responses):
        self.requests = []
        self._queue = iter(responses)
        self.client = anthropic.Anthropic(
            api_key="test-key", base_url="http://tapedeck.test", max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(self._reply)),
        )

    def _reply(self, request):
        if request.url.path == "/v1/messages/count_tokens":
            return httpx2.Response(200, json={"input_tokens": 250})
        self.requests.append(json.loads(request.content))
        return next(self._queue)

    def session(self):
        return AnthropicSession(self.client, "claude-haiku-5-5", "Answer briefly.", 4096)


def settings(mock, root, *, max_turns=4):
    return ReplSettings(
        new_session=mock.session, log_dir=root / "logs", workdir=root / "work",
        started={
            "workdir": str(root / "work"), "provider": "anthropic", "preset": None, "model": "claude-haiku-5-5",
            "system": "Answer briefly.", "tools": [], "final_turn_prompt": FINAL_TURN,
        },
        limits=ContextLimits(1_000_000), max_turns=max_turns, token_budget=100_000, policy=ContextPolicy(),
        model="claude-haiku-5-5", protocol="anthropic", instructions="no AGENTS.md in this directory",
        registry=ToolRegistry((read_file_tool(root / "work"),)),
    )


def workspace():
    directory = TemporaryDirectory()
    root = Path(directory.name).resolve()
    (root / "work").mkdir()
    (root / "work" / "scores.csv").write_text("name,score\na,78.75\n", encoding="utf-8")
    return directory, root


def events_of(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class ReplSessionTests(unittest.TestCase):
    def drive(self, mock, keys, clock=None, **options):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        shown = io.StringIO()
        with create_pipe_input() as keyboard:
            keyboard.send_text(keys)
            repl = Repl(
                settings(mock, root, **options), input=keyboard, output=DummyOutput(),
                display_output=PlainTextOutput(shown),
            )
            if clock is not None:
                repl._clock = clock
            self.assertEqual(repl.run(), 0)
        logs = sorted((root / "logs").glob("*.jsonl"), key=lambda path: events_of(path)[0]["time"])
        return shown.getvalue(), [events_of(path) for path in logs]

    def test_locked_resume_does_not_discover_tools_or_log_events_for_abandoned_session(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        mock = MockAnthropic()
        options = settings(mock, root)
        current_log = CurrentLog()
        attempts = []

        def prepare(restored):
            label = "fresh" if restored is None else "resume"
            attempts.append(label)
            current_log.append("mcp.server", server=label, status="ready", transport="streamable-http")
            return mock.session(), options.registry, options.started

        with EventLog(options.log_dir) as locked, create_pipe_input() as keyboard:
            locked.append("session.started", task="Earlier question.", **options.started)
            repl = Repl(replace(options, current_log=current_log, prepare_session=prepare),
                        input=keyboard, output=DummyOutput())
            # Another writer acquired the log between selecting it and resuming it.
            with patch("wippen.repl.session.find_session", return_value=SimpleNamespace(path=locked.path)):
                repl.resume(locked.session_id)
            try:
                records = events_of(repl.log.path)
                self.assertEqual(attempts, ["fresh"])
                self.assertEqual([item["data"]["server"] for item in records if item["event"] == "mcp.server"],
                                 ["fresh"])
            finally:
                repl._close_session()

    def test_two_messages_continue_one_conversation_and_log(self):
        mock = MockAnthropic(
            sse("tool_use", tool=("call_read", {"path": "scores.csv"})),
            sse("end_turn", text="78.75"),
            sse("end_turn", text="You're welcome."),
        )
        shown, (events,) = self.drive(mock, "Read the score.\rThanks.\r\x04")

        first, second, third = mock.requests
        self.assertEqual(second["messages"][:len(first["messages"]) + 1], [*first["messages"], second["messages"][1]])
        self.assertEqual(third["messages"][:len(second["messages"])], second["messages"])
        self.assertEqual(third["messages"][len(second["messages"])]["role"], "assistant")
        self.assertEqual(third["messages"][-1], {"role": "user", "content": "Thanks."})

        names = [event["event"] for event in events]
        self.assertEqual((names[0], names[-1]), ("session.started", "session.finished"))
        self.assertEqual((events[0]["data"]["task"], events[0]["data"]["interactive"]), (None, True))
        self.assertEqual([e["data"]["text"] for e in events if e["event"] == "user.message"], ["Read the score.", "Thanks."])
        self.assertEqual([e["data"]["turn"] for e in events if e["event"] == "turn.started"], [1, 2, 3])
        finished = [e["data"] for e in events if e["event"] == "reply.finished"]
        self.assertEqual([(data["answer"], data["stop_reason"]) for data in finished],
                         [("78.75", "end_turn"), ("You're welcome.", "end_turn")])
        self.assertEqual(events[-1]["data"]["tokens"], 75)

        self.assertIn("██ ██ ██ ██ ██", shown)
        self.assertIn("claude-haiku-5-5 · anthropic", shown)
        self.assertIn("↺ 1 ● read_file  scores.csv  ✓ 2 lines", shown)
        self.assertIn("    78.75", shown)
        self.assertIn("─ 0.", shown)

    def test_builtin_commands_and_a_new_session(self):
        mock = MockAnthropic(sse("end_turn", text="Hi."))
        shown, logs = self.drive(mock, "Hello.\r/usage\r/todo\r/nope\r/help\r/new\r/exit\rignored\r")
        self.assertIn("session    25 tokens over 1 model turns", shown)
        self.assertIn("cost       unknown", shown)
        self.assertIn("primary      unknown", shown)
        self.assertIn("No todo list yet.", shown)
        self.assertIn("Unknown command /nope.", shown)
        self.assertIn("/usage", shown)
        self.assertIn("new session · log", shown)
        self.assertEqual(len(logs), 2)
        self.assertEqual([event["event"] for event in logs[1]], ["session.started", "session.finished"])

    def test_quit_aliases_end_the_session(self):
        for alias in ("/quit", "/q"):
            with self.subTest(alias=alias):
                shown, (events,) = self.drive(MockAnthropic(), f"/help\r{alias}\rignored\r")
                self.assertIn("/exit        quit Wippen (also /quit, /q)", shown)
                self.assertEqual([event["event"] for event in events], ["session.started", "session.finished"])

    def test_ctrl_c_twice_at_the_prompt_quits(self):
        shown, (events,) = self.drive(MockAnthropic(), "draft\x03\x03ignored\r")
        self.assertEqual(shown.count("press ctrl+c again to quit"), 1)
        self.assertEqual([event["event"] for event in events], ["session.started", "session.finished"])

    def test_a_late_second_ctrl_c_only_clears_the_line(self):
        # Presses at 0.0 and 2.0 are too far apart; the press at 2.5 follows 2.0.
        shown, (events,) = self.drive(MockAnthropic(), "\x03\x03\x03ignored\r", clock=iter([0.0, 2.0, 2.5]).__next__)
        self.assertEqual(shown.count("press ctrl+c again to quit"), 2)
        self.assertNotIn("user.message", [event["event"] for event in events])

    def test_a_message_between_presses_disarms_the_quit(self):
        mock = MockAnthropic(sse("end_turn", text="Hi."))
        shown, (events,) = self.drive(mock, "\x03Hello.\r\x03\x04", clock=iter([0.0, 0.5]).__next__)
        self.assertEqual(shown.count("press ctrl+c again to quit"), 2)
        self.assertEqual([e["data"]["text"] for e in events if e["event"] == "user.message"], ["Hello."])

    def test_added_commands_run_and_complete(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        pipe = create_pipe_input()
        keyboard = pipe.__enter__()
        self.addCleanup(pipe.__exit__, None, None, None)
        repl = Repl(settings(MockAnthropic(), root), input=keyboard, output=DummyOutput(),
                    display_output=PlainTextOutput(io.StringIO()))
        calls = []
        repl.add_command(Command("add-dir", "add a working directory", lambda session, args: calls.append(args)))
        repl.run_command("/add-dir ../Tapedeck")
        self.assertEqual(calls, ["../Tapedeck"])
        with self.assertRaises(ValueError):
            repl.add_command(Command("help", "again", lambda session, args: None))
        with self.assertRaises(ValueError):
            repl.add_command(Command("q", "an alias's name", lambda session, args: None))
        with self.assertRaises(ValueError):
            repl.add_command(Command("leave", "a name as an alias", lambda session, args: None, aliases=("new",)))
        self.assertIs(repl.command("q"), repl.commands["exit"])
        self.assertIsNone(repl.command("leave"))
        # Aliases run the command but are not offered as completions.
        source = SlashCommands(repl.commands)
        self.assertEqual([s.text for s in source.suggest("/")], ["/add-dir", "/compact", "/exit", "/help", "/new", "/rename", "/resume", "/tasks", "/todo", "/usage"])
        self.assertEqual([(s.text, s.replace) for s in source.suggest("/us")], [("/usage", 3)])
        self.assertEqual(list(source.suggest("/usage now")), [])
        self.assertEqual(list(source.suggest("read /us")), [])


@contextmanager
def approval_keys(write, *responses):
    """Send the fixture's response after the approval renderer has opened."""
    pending = iter(responses)

    def application(**kwargs):
        app = Application(**kwargs)

        def respond_after_first_render(current):
            if current.render_counter == 1 and not current.is_done:
                write(next(pending))

        app.after_render += respond_after_first_render
        return app

    with patch("wippen.repl.session.Application", side_effect=application):
        yield


class ApprovalTests(unittest.TestCase):
    REQUEST = ApprovalRequest("call_1", "run_shell", "Run a shell command?", "pytest -q", "can change files")

    def answer(self, keys, *requests):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        shown = io.StringIO()
        with create_pipe_input() as keyboard, approval_keys(keyboard.send_text, keys):
            repl = Repl(settings(MockAnthropic(), root), input=keyboard, output=DummyOutput(),
                        display_output=PlainTextOutput(shown))
            return [repl.approve(request) for request in requests], shown.getvalue()

    def test_choices(self):
        (once,), shown = self.answer("y", self.REQUEST)
        self.assertEqual(once, Approval(ApprovalChoice.ALLOW_ONCE))
        self.assertIn("? Run a shell command?", shown)
        self.assertIn("pytest -q", shown)

        session, again = self.answer("s", self.REQUEST, self.REQUEST)[0]
        self.assertEqual((session.choice, again.choice), (ApprovalChoice.ALLOW_SESSION, ApprovalChoice.ALLOW_SESSION))

        (denied,), _ = self.answer("nNot in this repository.\r", self.REQUEST)
        self.assertEqual(denied, Approval(ApprovalChoice.DENY, "Not in this repository."))

    def test_the_limit_prompt_says_which_calls_were_refused_and_by_what(self):
        call = ToolCall("w3", "write_file", {"path": "notes.txt", "text": "x"})
        cases = (
            (RepeatedFailure(call, ToolResult("w3", "Cannot write here.\nDetails.", True), 3), "c", True,
             "The same call failed 3 times in a row. Continue this message?", "last error: Cannot write here."),
            (RepeatedFailure(call, ToolResult("w3", "A permission rule denies this action.", True), 3,
                             "by a permission rule"), "\r", False,
             "The same call was refused 3 times in a row. Continue this message?",
             "refused by a permission rule: A permission rule denies this action."),
        )
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        for failure, keys, continues, title, detail in cases:
            with self.subTest(keys=keys):
                shown = io.StringIO()
                with create_pipe_input() as keyboard, approval_keys(keyboard.send_text, keys):
                    repl = Repl(settings(MockAnthropic(), root), input=keyboard, output=DummyOutput(),
                                display_output=PlainTextOutput(shown))
                    self.assertEqual(repl._continue_after_failure(failure), continues)
                self.assertIn(f"? {title}", shown.getvalue())
                self.assertIn('write_file {"path": "notes.txt", "text": "x"}', shown.getvalue())
                self.assertIn(detail, shown.getvalue())

    def test_ctrl_c_stops_approval(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        with create_pipe_input() as keyboard, approval_keys(keyboard.send_text, "\x03"):
            repl = Repl(settings(MockAnthropic(), root), input=keyboard, output=DummyOutput())
            with self.assertRaises(KeyboardInterrupt):
                repl.approve(self.REQUEST)
            self.assertFalse(repl._allowed)

    def test_the_default_terminal_input_can_answer(self):
        # A real terminal session passes no input, so prompt_toolkit resolves its own.
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        with create_pipe_input() as keyboard, create_app_session(input=keyboard, output=DummyOutput()), \
                approval_keys(keyboard.send_text, "y"):
            repl = Repl(settings(MockAnthropic(), root), display_output=PlainTextOutput(io.StringIO()))
            self.assertEqual(repl.approve(self.REQUEST), Approval(ApprovalChoice.ALLOW_ONCE))

    def test_a_console_is_recognized_on_every_platform(self):
        # Windows fills in an input object of its own, which must not look like one from a caller.
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        for platform, live in (("win32", False), ("linux", True)):
            for tty in (True, False):
                with self.subTest(platform=platform, tty=tty), create_pipe_input() as keyboard, \
                        create_app_session(input=keyboard, output=DummyOutput()), \
                        patch("wippen.repl.session.sys.platform", platform), patch("sys.stdin") as stdin:
                    stdin.isatty.return_value = tty
                    repl = Repl(settings(MockAnthropic(), root), output=DummyOutput())
                    self.assertEqual((repl.terminal_input, repl.live_input), (tty, tty and live))
                    given = Repl(settings(MockAnthropic(), root), input=keyboard, output=DummyOutput())
                    self.assertFalse(given.terminal_input)
                    qualify = replace(repl.settings, qualify_windows_input=True)
                    self.assertEqual(Repl(qualify, output=DummyOutput()).live_input, tty)
                    self.assertFalse(Repl(qualify, input=keyboard, output=DummyOutput()).live_input)

    def test_prompt_toolkit_typeahead_cannot_approve_or_leak_into_the_next_prompt(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        shown = io.StringIO()
        for key in ("y", "s"):
            with self.subTest(key=key), create_pipe_input() as keyboard:
                repl = Repl(settings(MockAnthropic(), root), input=keyboard, output=PlainTextOutput(shown),
                            display_output=PlainTextOutput(shown))
                store_typeahead(keyboard, [KeyPress(char) for char in key + " from an old draft"])
                with approval_keys(keyboard.send_text, "n\r"):
                    self.assertEqual(repl.approve(self.REQUEST), Approval(ApprovalChoice.DENY))
                keyboard.send_text("new input\r")
                self.assertEqual(repl._prompt.prompt(), "new input")
                self.assertFalse(repl._allowed)
        self.assertIn("Text typed before this prompt was discarded.", shown.getvalue())

    @unittest.skipIf(sys.platform == "win32", "requires a POSIX pseudoterminal")
    def test_tty_typeahead_cannot_approve_or_leak_into_the_next_prompt(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        for key in ("y", "s"):
            with self.subTest(key=key):
                master, slave = pty.openpty()
                try:
                    with os.fdopen(slave) as terminal:
                        keyboard = Vt100Input(terminal)
                        repl = Repl(settings(MockAnthropic(), root), input=keyboard, output=DummyOutput(),
                                    display_output=PlainTextOutput(io.StringIO()))
                        os.write(master, (key + " from an old draft\n").encode())
                        with approval_keys(lambda keys: os.write(master, keys.encode()), "n\r"):
                            self.assertEqual(repl.approve(self.REQUEST), Approval(ApprovalChoice.DENY))

                        def submit_new_input():
                            asyncio.get_running_loop().call_soon(os.write, master, b"new input\r")

                        self.assertEqual(repl._prompt.prompt(pre_run=submit_new_input), "new input")
                        self.assertFalse(repl._allowed)
                finally:
                    os.close(master)

    @unittest.skipIf(sys.platform == "win32", "requires a POSIX pseudoterminal")
    def test_a_failed_tty_flush_stops_the_approval(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        shown = io.StringIO()
        master, slave = pty.openpty()
        try:
            with os.fdopen(slave) as terminal:
                repl = Repl(settings(MockAnthropic(), root), input=Vt100Input(terminal), output=DummyOutput(),
                            display_output=PlainTextOutput(shown))
                os.write(master, b"s\n")
                with patch("termios.tcflush", side_effect=termios.error("test failure")), self.assertRaises(KeyboardInterrupt):
                    repl.approve(self.REQUEST)
                self.assertFalse(repl._allowed)
                self.assertIn("Could not discard pending input. Approval stopped.", shown.getvalue())
        finally:
            os.close(master)

    def test_new_and_resumed_sessions_require_fresh_approval(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        mock = MockAnthropic(sse("end_turn", text="Done."))
        with create_pipe_input() as keyboard:
            repl = Repl(settings(mock, root), input=keyboard, output=DummyOutput(),
                        display_output=PlainTextOutput(io.StringIO()))
            self.addCleanup(repl._close_session)
            repl.new_session()
            first_session = repl.log.session_id
            repl.send("Remember this session.")
            with patch.object(repl, "_choose", side_effect=["s", "s", "y"]) as choose:
                repl.approve(self.REQUEST)
                repl.resume("missing-id")
                repl.approve(self.REQUEST)
                self.assertEqual(choose.call_count, 1)

                repl.new_session()
                self.assertNotEqual(repl.log.session_id, first_session)
                repl.approve(self.REQUEST)
                self.assertEqual(choose.call_count, 2)

                repl.resume(first_session)
                self.assertEqual(repl.log.session_id, first_session)
                self.assertEqual(repl.approve(self.REQUEST).choice, ApprovalChoice.ALLOW_ONCE)
                self.assertEqual(choose.call_count, 3)

    def test_ctrl_c_stops_the_turn(self):
        with self.assertRaises(KeyboardInterrupt):
            self.answer("\x03", self.REQUEST)


class ScriptedSession(ModelSession):
    """Returns one prepared reply per turn without a provider."""

    def __init__(self, *replies):
        self._replies = iter(replies)
        self.seen = []

    def prepare(self, conversation, *, allow_tools):
        self.seen.append(conversation)
        reply = next(self._replies)
        return PreparedTurn(100, lambda: InputCount(10), lambda on_output, on_text: reply)


def calling(*ids):
    calls = tuple(ToolCall(call_id, "read_file", {"path": "scores.csv"}) for call_id in ids)
    return ModelReply(AssistantMessage("", calls, NativeContent("anthropic", ())), "tool_use", "tool_use", {}, 10)


class ContinuationTests(unittest.TestCase):
    def run_loop(self, session, conversation, **options):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        with EventLog(root / "logs") as log:
            result = run(
                session, log, root / "work", conversation=conversation, context_limits=ContextLimits(10_000),
                on_text=lambda _: None,
                **{"max_turns": 3, "token_budget": 1_000, "registry": ToolRegistry((read_file_tool(root / "work"),)), **options},
            )
        return result

    def test_interrupted_batch_leaves_a_result_for_every_call(self):
        outcomes = iter(["name,score\n", KeyboardInterrupt])

        def read(arguments):
            outcome = next(outcomes)
            if outcome is KeyboardInterrupt:
                raise KeyboardInterrupt
            return outcome

        definition = ToolDefinition("read_file", "Read a file.", {"type": "object"})
        # Not parallel-safe, so the calls run one at a time on this thread.
        registry = ToolRegistry((Tool(definition, read, parallel_safe=False),))
        session = ScriptedSession(calling("a", "b", "c"))
        result = self.run_loop(session, Conversation.start("Read."), registry=registry)
        self.assertEqual(result.stop_reason, "cancelled")
        batch = result.conversation.messages[-1]
        self.assertIsInstance(batch, ToolMessage)
        self.assertEqual([(r.call_id, r.is_error) for r in batch.results], [("a", False), ("b", True), ("c", True)])
        self.assertEqual(batch.results[1].text, "Run cancelled during tool execution.")
        self.assertEqual(batch.results[2].text, "Run cancelled before execution.")

    def test_calls_skipped_at_the_budget_still_get_results(self):
        result = self.run_loop(ScriptedSession(calling("a")), Conversation.start("Read."), token_budget=10)
        self.assertEqual(result.stop_reason, "token_budget")
        self.assertEqual(result.conversation.messages[-1], ToolMessage((ToolResult("a", "Tool skipped: token_budget.", True),)))

    def test_turns_continue_and_the_last_turn_note_is_kept(self):
        mock = MockAnthropic(sse("end_turn", text="First."), sse("end_turn", text="Second."))
        first = self.run_loop(mock.session(), Conversation.start("One."), max_turns=1)
        self.assertEqual((first.stop_reason, first.last_turn), ("max_turns", 1))
        self.assertEqual(first.conversation.messages[1], UserMessage(FINAL_TURN, kind="final_turn"))
        second = self.run_loop(
            mock.session(), first.conversation.append(UserMessage("Two.")), first_turn=first.last_turn + 1,
        )
        self.assertEqual((second.answer, second.last_turn), ("Second.", 2))
        before, after = mock.requests
        self.assertEqual(before["messages"][-1], {"role": "system", "content": FINAL_TURN})
        self.assertEqual(after["messages"][:len(before["messages"])], before["messages"])
        self.assertEqual(after["messages"][len(before["messages"])]["role"], "assistant")


class ApprovalWiringTests(unittest.TestCase):
    def test_a_side_effect_tool_asks_through_the_repl(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        definition = ToolDefinition("write_note", "Write a note.", {"type": "object"}, read_only=False)
        ran = []
        registry = ToolRegistry((Tool(definition, lambda arguments: ran.append(arguments) or "written"),))
        mock = MockAnthropic()
        chosen = settings(mock, root)
        chosen = ReplSettings(**{**chosen.__dict__, "registry": registry})
        with create_pipe_input() as keyboard, approval_keys(keyboard.send_text, "n\r"):
            repl = Repl(chosen, input=keyboard, output=DummyOutput(), display_output=PlainTextOutput(io.StringIO()))
            denied = repl._approve_tool(ToolCall("c1", "write_note", {"text": "hi"}))
        self.assertEqual(denied, ToolApproval(False, "user"))
        result = registry.execute(ToolCall("c1", "write_note", {}), approve=lambda call: denied)
        self.assertEqual((result.is_error, ran), (True, []))


class CliTests(unittest.TestCase):
    def test_only_a_session_at_a_terminal_looks_for_updates(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        config = root / "config" / "wippen"
        config.mkdir(parents=True)
        for tty, enabled, expected in ((True, True, "9.9.9"), (False, True, None), (True, False, None)):
            (config / "config.json").write_text(json.dumps({"update_check": enabled}), encoding="utf-8")
            with (
                self.subTest(tty=tty, enabled=enabled),
                # On Windows the SDK needs USERPROFILE to find the home directory.
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key", "USERPROFILE": str(root),
                                        "XDG_CONFIG_HOME": str(root / "config"),
                                        "XDG_STATE_HOME": str(root), "XDG_CACHE_HOME": str(root)}, clear=True),
                patch.object(cli, "load_dotenv"), patch.object(cli, "configure_model_catalog", return_value=None),
                patch("sys.stdin", Mock(isatty=lambda: tty)),
                patch("wippen.update_notice.newer_version", return_value="9.9.9") as check,
                patch("wippen.repl.session.Repl") as repl,
            ):
                repl.return_value.run.return_value = 0
                self.assertEqual(cli.main(["--provider", "anthropic", "--workdir", str(root / "work"),
                                           "--log-dir", str(root / "logs")]), 0)
                self.assertEqual(repl.call_args.args[0].newer_version, expected)
                self.assertEqual(check.called, expected is not None)

    def test_tls_is_set_up_before_anything_connects_in_the_background(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        steps = []
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key", "USERPROFILE": str(root),
                                    "XDG_CONFIG_HOME": str(root / "config"),
                                    "XDG_STATE_HOME": str(root), "XDG_CACHE_HOME": str(root)}, clear=True),
            patch.object(cli, "load_dotenv"), patch("sys.stdin", Mock(isatty=lambda: True)),
            patch.object(cli, "SSLContext", side_effect=lambda _: steps.append("tls")),
            patch.object(cli, "configure_model_catalog", side_effect=lambda **_: steps.append("prices")),
            patch("wippen.update_notice.newer_version", side_effect=lambda: steps.append("updates")),
            patch("wippen.repl.session.Repl") as repl,
        ):
            repl.return_value.run.return_value = 0
            self.assertEqual(cli.main(["--provider", "anthropic", "--workdir", str(root / "work"),
                                       "--log-dir", str(root / "logs")]), 0)
        self.assertEqual(steps, ["tls", "prices", "updates"])

    def test_no_task_starts_the_repl_and_fake_needs_a_task(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}, clear=True),
            patch.object(cli, "load_dotenv"),
            patch("wippen.repl.session.Repl") as repl,
        ):
            repl.return_value.run.return_value = 0
            args = ["--provider", "anthropic", "--workdir", str(root / "work"), "--log-dir", str(root / "logs")]
            self.assertEqual(cli_main([*args, "--qualify-windows-input"]), 0)
            self.assertTrue(repl.call_args.args[0].qualify_windows_input)
            code = cli_main(args)
        self.assertEqual(code, 0)
        chosen = repl.call_args.args[0]
        self.assertFalse(chosen.qualify_windows_input)
        self.assertEqual((chosen.model, chosen.protocol, chosen.max_turns), ("claude-haiku-5-5", "anthropic", None))
        self.assertNotIn("test-key", json.dumps(chosen.started))
        with patch("sys.stderr", io.StringIO()) as stderr, self.assertRaises(SystemExit):
            cli_main(["--fake"])
        self.assertIn("--fake needs a task", stderr.getvalue())


class TranscriptStyleTests(unittest.TestCase):
    def test_submitted_input_is_bold_and_the_timings_are_dimmed(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        shown = io.StringIO()
        output = Vt100_Output(shown, lambda: Size(rows=24, columns=80), default_color_depth=ColorDepth.DEPTH_4_BIT)
        with create_pipe_input() as keyboard:
            keyboard.send_text("Say hello.\r/exit\r")
            repl = Repl(settings(MockAnthropic(sse("end_turn", text="Hello there.")), root), input=keyboard,
                        output=output, display_output=output)
            self.assertEqual(repl.run(), 0)
        text = shown.getvalue()
        self.assertIn("\x1b[0;1mSay hello.", text)
        self.assertIn("\x1b[0m    Hello there.", text)
        self.assertIn(f"\x1b[0;90m    ─ {repl.last_timing.describe()} · 25 tok\x1b[0m", text)


class ReplyTimingTests(unittest.TestCase):
    def turn(self, **extra):
        return {"total_ns": 8_200_000_000, "model_ns": 6_000_000_000, "tool_ns": 2_000_000_000,
                "context_ns": 0, "harness_ns": 200_000_000, **extra}

    def test_the_approval_wait_follows_the_four_parts_on_its_own(self):
        timing = ReplyTiming()
        timing.add(self.turn(approval_ns=30_000_000_000))
        self.assertEqual(
            timing.describe(),
            "8.2 s · model 6.0 · tools 2.0 · context 0.0 · harness 0.2 · waiting for you 30.0 s",
        )

    def test_no_wait_and_older_logs_show_only_the_four_parts(self):
        for turn in (self.turn(approval_ns=0), self.turn()):
            timing = ReplyTiming()
            timing.add(turn)
            self.assertEqual(timing.describe(), "8.2 s · model 6.0 · tools 2.0 · context 0.0 · harness 0.2")


if __name__ == "__main__":
    unittest.main()
