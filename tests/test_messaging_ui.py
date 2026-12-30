"""Drive the production composer and request encoders without a real terminal."""

import _thread
import io
import json
import re
import sys
from contextlib import nullcontext
from dataclasses import replace
from threading import Event, current_thread, enumerate as threads
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.utils import get_cwidth

from test_repl import ScriptedSession, calling, events_of, settings, workspace
from wippen.core.attachments import ImageBlock
from wippen.core.context import InputCount, PreparedTurn
from wippen.core.events import EventLog
from wippen.core.inbox import MAX_WAKES, Inbox, InboxError
from wippen.core.input_draft import InputDraft
from wippen.core.messages import AssistantMessage, Conversation, ModelReply, NativeContent, ToolMessage, ToolResult, UserMessage
from wippen.providers import anthropic_messages, chat_completions, openai_responses
from wippen.providers.gemini_interactions import GeminiSession
from wippen.core.sessions import restore
from wippen.core.stopping import stop_requested
from wippen.providers.media import WireMedia
from wippen.repl import session as session_module
from wippen.repl.composer import Composer
from wippen.repl.display import TerminalDisplay
from wippen.repl.interaction import ApprovalRequest
from wippen.repl.session import Repl


def live_repl(config, keyboard, *, display_output=None):
    if sys.platform == "win32":
        # Supply the keyboard as the console's own input. Passing it to Repl
        # explicitly would exercise the redirected-input guard instead.
        with create_app_session(input=keyboard, output=DummyOutput()), patch("sys.stdin") as stdin:
            stdin.isatty.return_value = True
            return Repl(replace(config, qualify_windows_input=True), output=DummyOutput(),
                        display_output=display_output)
    repl = Repl(config, input=keyboard, output=DummyOutput(), display_output=display_output)
    repl.live_input = True
    return repl


class Screen(io.StringIO):
    """What a terminal shows, for the few control codes the editor and the display send."""

    def __init__(self, columns: int):
        super().__init__()
        self.columns, self.cells, self.row, self.column = columns, {}, 0, 0

    def write(self, data: str) -> int:
        for code, count, action, char in re.findall(r"(\x1b\[\??(\d*)[\d;]*([A-Za-z]))|([^\x1b])", data):
            steps = int(count or 1)
            if action == "A":
                self.row = max(0, self.row - steps)
            elif action == "C":
                self.column = min(self.columns - 1, self.column + steps)
            elif action == "D":
                self.column = max(0, self.column - steps)
            elif action in ("J", "K"):
                self.cells = {at: cell for at, cell in self.cells.items() if at < (self.row, self.column)}
            elif char == "\r":
                self.column = 0
            elif char == "\n":
                self.row += 1
            elif char:
                if self.column + get_cwidth(char) > self.columns:
                    self.row, self.column = self.row + 1, 0
                self.cells[self.row, self.column] = char
                self.column += get_cwidth(char)
        return len(data)

    def text(self) -> str:
        rows = []
        for row in range(max(at[0] for at in self.cells) + 1):
            line, column = "", 0
            while column < self.columns:
                char = self.cells.get((row, column), " ")
                line, column = line + char, column + get_cwidth(char)
            rows.append(line.rstrip())
        return "\n".join(rows)


class LiveInputTests(TestCase):
    def setUp(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        self.keyboard = self.enterContext(create_pipe_input())
        self.model = ScriptedSession(calling("c"), *[
            ModelReply(AssistantMessage("done"), "end_turn", "end_turn", {}, 1) for _ in range(3)
        ])
        self.repl = live_repl(settings(SimpleNamespace(session=lambda: self.model), root), self.keyboard)
        self.assertTrue(self.repl.live_input)
        self.repl._open_session()
        self.addCleanup(self.repl._close_session)

    def test_steer_queue_then_restore_unsubmitted_text(self):
        received = Event()
        original = self.repl.log.inbox.enqueue

        def enqueue(kind, text):
            n = original(kind, text)
            if n == 2:
                received.set()
            return n

        self.repl.log.inbox.enqueue = enqueue
        prepare = self.model.prepare

        def blocked(conversation, *, allow_tools):
            if not self.model.seen:
                self.keyboard.send_text("revise\rnext\tstill editing")
                self.assertTrue(received.wait(3))
            return prepare(conversation, allow_tools=allow_tools)

        self.model.prepare = blocked
        self.repl.send("start")
        self.assertEqual(self.model.seen[1].messages[-1].text, "revise")
        self.assertEqual(self.repl._draft.text, "still editing")
        self.assertEqual([(x.kind, x.text) for x in self.repl.log.inbox.pending()], [("queue", "next")])
        self.repl._draft = None
        self.assertTrue(self.repl._deliver_waiting())
        self.assertEqual(self.model.seen[-1].messages[-1].text, "next")
        self.assertFalse(self.repl._deliver_waiting())

    def test_ctrl_c_reaches_a_model_that_sends_nothing(self):
        def silent(*_args):
            self.keyboard.send_text("\x03")
            end = monotonic() + 3
            while monotonic() < end:
                # A provider's network wait asks this between its short reads.
                if stop_requested.get()():
                    raise KeyboardInterrupt
                sleep(0.01)
            self.fail("The stop never reached the waiting request.")

        self.model.prepare = lambda *_args, **_options: PreparedTurn(10, lambda: InputCount(5), silent)
        self.repl.send("start")
        finished = [row["data"] for row in events_of(self.repl.log.path) if row["event"] == "reply.finished"]
        self.assertEqual([row["stop_reason"] for row in finished], ["cancelled"])

    def test_status_keeps_revision_and_stop_pauses_automatic_work(self):
        self.repl.log.append("user.message", text="Check file A.", turn=1)
        before = self.repl.log.inbox.receipts.revision
        self.repl.run_command("/tasks")
        self.assertEqual(self.repl.log.inbox.receipts.revision, before)
        self.repl.log.inbox.enqueue("queue", "Another task")
        self.repl.log.append("inbox.paused")
        self.assertFalse(self.repl._deliver_waiting())
        self.repl.run_command("/tasks resume")
        self.assertFalse(self.repl.log.inbox.receipts.paused)
        self.assertEqual(len(self.repl.log.inbox.pending()), 1)

    def test_modal_runs_on_terminal_thread_and_preserves_editor(self):
        terminal = current_thread()
        composer = Composer(self.repl)
        typed = Event()
        composer.prompt.default_buffer.on_text_changed += lambda buf: typed.set() if buf.text == "draft" else None

        def work():
            self.keyboard.send_text("draft")
            self.assertTrue(typed.wait(3))
            self.assertIs(composer.call(current_thread, modal=True), terminal)
            return "ok"

        self.assertEqual(composer.run(work), "ok")
        self.assertEqual(composer.draft, "draft")

    def test_real_approval_through_the_editor_keeps_keys_after_the_answer(self):
        composer = Composer(self.repl)
        typed = Event()
        composer.prompt.default_buffer.on_text_changed += (
            lambda buf: typed.set() if buf.text == "unsent draft" else None)
        discard = session_module._discard_approval_input

        def discard_then_answer(terminal):
            discard(terminal)
            self.keyboard.send_text("y\r")  # The answer and a habitual Enter arrive in one read.

        def work():
            self.keyboard.send_text("unsent draft")
            self.assertTrue(typed.wait(3))
            choice = composer.call(self.repl._choose, modal=True)
            composer.call(lambda: None)  # The editor is back and has read its type-ahead.
            return choice

        with patch.object(session_module, "_discard_approval_input", discard_then_answer):
            self.assertEqual(composer.run(work), "y")
        self.assertEqual(composer.draft, "unsent draft")
        self.assertFalse(self.repl.log.inbox.pending())

    def test_tab_in_an_unfinished_reference_does_not_queue_it(self):
        composer = Composer(self.repl)
        hinted, queued = Event(), Event()
        self.repl.display.hint = lambda text: hinted.set()
        self.repl.display.notice = lambda text: queued.set()

        def work():
            self.keyboard.send_text("review @src/ap\t")
            self.assertTrue(hinted.wait(3))
            self.assertFalse(self.repl.log.inbox.pending())
            self.keyboard.send_text(" \t")
            self.assertTrue(queued.wait(3))

        composer.run(work)
        self.assertEqual([(row.kind, row.text) for row in self.repl.log.inbox.pending()], [("queue", "review @src/ap")])

    def test_a_reply_that_arrives_in_pieces_is_printed_whole(self):
        # Each redraw of the editor clears its rows. Text on the same row was lost with them.
        screen = Screen(60)
        output = Vt100_Output(screen, lambda: Size(rows=20, columns=60), enable_cpr=False)
        self.repl._prompt.app.output, self.repl.display.output = output, output
        composer, display = Composer(self.repl), self.repl.display
        rendered = Event()
        composer.prompt.app.after_render += lambda _app: rendered.set()
        long = "0123456789 " * 9
        seen = []

        def show(operation):
            # Cleared on the terminal thread, so only a later redraw counts.
            composer.call(lambda: (operation(), rendered.clear()))
            self.assertTrue(rendered.wait(3))
            seen.append(screen.text())

        def work():
            for chunk in ("Fir", "st **li", "ne**.\nSec", "ond 重", "点 line"):
                show(lambda: display.text(chunk))
            show(lambda: display.event("tool.started", {"call_id": "a", "name": "read", "arguments": {"path": "a.py"}}))
            show(lambda: display.event("tool.finished", {"call_id": "a", "name": "read", "text": "x", "elapsed_ns": 1}))
            for word in long.split(" "):
                show(lambda: display.text(word + " "))
            composer.call(lambda: display.approval(
                ApprovalRequest("b", "run_shell", "Run a command", "ls", "Runs once.")), modal=True)
            show(lambda: display.text("After the question."))

        composer.run(work)
        display.line()
        # The line being written is visible at once, above the input.
        self.assertIn("    Fir\n  running >", seen[0])
        self.assertIn("    First line.\n    Sec\n  running >", seen[2])
        self.assertIn("read  a.py\n  running >", seen[5])
        printed = screen.text()
        self.assertNotIn("running >", printed)
        self.assertIn("    First line.\n    Second 重点 line\n\n", printed)
        self.assertRegex(printed, r"read  a\.py  ✓ .*\n")
        self.assertIn(("    " + long).rstrip(), printed.replace("\n0", "0").replace("\n1", "1"))
        self.assertTrue(printed.endswith("\n    After the question."), printed)

    def test_a_notice_from_the_keyboard_does_not_cut_the_line_being_written(self):
        screen = Screen(60)
        output = Vt100_Output(screen, lambda: Size(rows=20, columns=60), enable_cpr=False)
        self.repl._prompt.app.output, self.repl.display.output = output, output
        composer, display = Composer(self.repl), self.repl.display
        shown = Event()
        notice = display.notice
        display.notice = lambda text: (notice(text), shown.set())

        def press(keys):
            shown.clear()
            self.keyboard.send_text(keys)
            self.assertTrue(shown.wait(3))

        def work():
            composer.call(lambda: display.text("First line.\nNext ste"))
            press("one\t")
            composer.call(lambda: display.text("ps\n"))
            # The line has ended, so the next notice belongs below it.
            press("two\t")
            composer.call(lambda: display.text("Last line."))
            composer.call(lambda: display.event(
                "tool.started", {"call_id": "a", "name": "read", "arguments": {"path": "a.py"}}))
            press("three\t")
            composer.call(lambda: display.event(
                "tool.finished", {"call_id": "a", "name": "read", "text": "x", "elapsed_ns": 1}))

        composer.run(work)
        display.line()
        rows = [line.strip() for line in screen.text().splitlines() if line.strip()]
        self.assertEqual(rows[:6], [
            "First line.", "#1 queued after this answer", "Next steps", "#2 queued after this answer", "Last line.",
            "#3 queued after this answer",
        ])
        self.assertRegex(rows[6], r"read  a\.py  ✓ 1 line")

    def test_shell_notice_preserves_the_current_step(self):
        display = self.repl.display
        with display.above_editor(nullcontext):
            display.event("tool.started", {"call_id": "a", "name": "read", "arguments": {"path": "a.py"}})
            step = display.open_line(80, 3)
            self.assertTrue(step)
            display.step_notice("Shell is still working.")
            self.assertEqual(display.open_line(80, 3), step)

    def test_other_notices_stay_below_the_text_before_them(self):
        # The last line of a finished message stays open until something follows it.
        printed = io.StringIO()
        display = TerminalDisplay(PlainTextOutput(printed))
        with display.above_editor(nullcontext):
            display.text("First message.")
            display.event("model.finished", {"normalized_stop_reason": "end_turn", "message": {}})
            display.notice("Between them.")
            display.text("Second message.")
        self.assertEqual([line.strip() for line in printed.getvalue().splitlines()],
                         ["First message.", "Between them.", "Second message."])

    def test_failed_print_preserves_an_ended_line_until_it_can_be_shown(self):
        display = self.repl.display
        with display.above_editor(nullcontext):
            display.text("first\n")
            with patch("wippen.repl.display.print_now", side_effect=OSError), self.assertRaises(OSError):
                with display.above_open_line():
                    display.notice("message")
            self.assertIn("first", "".join(text for _, text in display.open_line(80, 3)))

    def test_last_rows_start_on_cell_boundaries(self):
        display = self.repl.display
        with display.above_editor(nullcontext):
            display.text("重" + "1234567890123")
            rows = "".join(text for _, text in display.open_line(4, 2))
            self.assertEqual(rows, "7890\n123\n")

    def test_a_long_open_line_shows_its_last_rows(self):
        display = self.repl.display
        with display.above_editor(nullcontext):
            for _ in range(500):
                display.text("0123456789")
            rows = "".join(text for _, text in display.open_line(40, 6)).split("\n")
            self.assertEqual([len(row) for row in rows], [40] * 5 + [4, 0])
            self.assertTrue("".join(rows).endswith("0123456789"))
            display.text("\n重点重点")
            self.assertEqual("".join(text for _, text in display.open_line(8, 6)), "    重点\n重点\n")

    def test_stop_reaches_worker(self):
        composer = Composer(self.repl)

        def work():
            self.keyboard.send_text("\x03")
            return composer.cancelled.wait(3)

        self.assertTrue(composer.run(work))

    def block_first_request(self, before_reply):
        """Hold the first request until `before_reply` returns, then answer."""
        prepare = self.model.prepare

        def blocked(conversation, *, allow_tools):
            if self.model.seen:
                return prepare(conversation, allow_tools=allow_tools)
            self.model.seen.append(conversation)

            def send(on_output, on_text):
                before_reply()
                return ModelReply(AssistantMessage("late"), "end_turn", "end_turn", {}, 5)

            return PreparedTurn(100, lambda: InputCount(10), send)

        self.model.prepare = blocked

    def test_eof_while_running_stops_the_reply_and_says_so(self):
        notices = []
        self.repl.display.notice = notices.append

        def eof():
            self.keyboard.send_text("\x04")  # Ctrl+D on the empty running editor
            self.assertTrue(self.repl._composer.cancelled.wait(3))

        self.block_first_request(eof)
        self.repl.send("start")
        self.assertIn("Stopping after the current operation.", notices)
        self.assertEqual(len(self.model.seen), 1)
        finished = [row["data"] for row in events_of(self.repl.log.path) if row["event"] == "reply.finished"]
        self.assertEqual([data["stop_reason"] for data in finished], ["cancelled"])
        self.assertIsNone(self.repl._exit_status)

    def test_ctrl_c_while_draining_after_eof_waits_for_the_worker(self):
        release = Event()
        self.addCleanup(release.set)
        polls = []

        class InterruptedDrain(Composer):
            """Ctrl+C arrives while the closed editor waits for the worker."""

            def __init__(self, repl):
                super().__init__(repl)
                queue = self._requests

                def get(block=True, timeout=None):
                    if timeout is not None:  # Only the drain polls.
                        polls.append(timeout)
                        if len(polls) == 1:
                            _thread.interrupt_main()
                        else:
                            release.set()
                    return queue.get(block, timeout)

                self._requests = SimpleNamespace(put=queue.put, empty=queue.empty, get=get)

        def eof_then_wait():
            self.keyboard.send_text("\x04")
            self.assertTrue(release.wait(3))

        notices = []
        self.repl.display.notice = notices.append
        self.block_first_request(eof_then_wait)
        with patch("wippen.repl.session.Composer", InterruptedDrain):
            self.repl.send("start")
        self.assertIn("Still stopping: waiting for the current operation to return.", notices)
        self.assertFalse([thread for thread in threads() if thread.name == "wippen-session"])
        self.assertGreaterEqual(len(polls), 2)
        self.assertEqual(events_of(self.repl.log.path)[-1]["event"], "reply.finished")
        restored = restore(self.repl.log.path, self.repl.settings.started)
        self.assertEqual([message.text for message in restored.conversation.messages], ["start", "late"])

    def test_draft_survives_ctrl_c_while_running(self):
        typed = Event()

        class Editor(Composer):
            def __init__(self, repl):
                super().__init__(repl)
                self.prompt.default_buffer.on_text_changed += (
                    lambda buf: typed.set() if buf.text == "keep me" else None)

        def type_then_stop():
            self.keyboard.send_text("keep me")
            self.assertTrue(typed.wait(3))
            self.keyboard.send_text("\x03")
            self.assertTrue(self.repl._composer.cancelled.wait(3))

        self.block_first_request(type_then_stop)
        with patch("wippen.repl.session.Composer", Editor):
            self.repl.send("start")
        self.assertEqual(self.repl._draft.text, "keep me")
        self.assertFalse(self.repl.log.inbox.pending())

    def test_queue_failure_keeps_draft(self):
        composer = Composer(self.repl)
        failed = Event()
        self.repl.display.error = lambda text: failed.set()

        def work():
            self.keyboard.send_text("\x1b[200~" + "x" * 8193 + "\x1b[201~\r")
            return failed.wait(3)

        self.assertTrue(composer.run(work))
        self.assertEqual(len(composer.draft), 8193)
        self.assertFalse(self.repl.log.inbox.pending())

    def reopen(self):
        path = self.repl.log.path
        self.repl._close_session()
        self.repl._open_session(self.repl._restore(path))

    def test_inbox_failure_while_settling_background_work_still_opens_the_session(self):
        repl = self.repl
        key = "e" * 32
        with EventLog(repl.log.path.parent) as child:
            child.append("session.started", **repl.settings.started, task="Child", background_run_id=key,
                         parent_session_id=repl.log.session_id)
            repl.log.append("subagent.background_started", background_run_id=key, child_session_id=child.session_id,
                            turn=1, call_id="a", revision=0)
            child.append("session.finished", answer="Recovered", tokens=12, stop_reason="end_turn",
                         background_run_id=key)
        path = repl.log.path
        errors = []
        repl.display.error = errors.append
        with patch.object(Inbox, "enqueue", side_effect=InboxError("Inbox unavailable.")):
            self.reopen()
        repl._session_notices()
        self.assertEqual(len(errors), 1)
        self.assertIn("Inbox unavailable.", errors[0])
        # The linked charge counts now, as it does on replay.
        self.assertEqual(repl.tokens, restore(path, repl.settings.started).tokens)
        self.assertEqual(repl.tokens, 12)
        self.assertFalse(repl.log.inbox.pending())
        self.reopen()
        self.assertEqual([row.id for row in repl.log.inbox.pending()], [key])
        self.assertEqual(repl.tokens, 12)

    def test_uncertain_journal_write_never_reuses_the_delivery_sequence(self):
        writer = self.repl.log
        writer.inbox.enqueue("queue", "Once")
        with patch("wippen.core.events.os.fsync", side_effect=OSError("uncertain")):
            with self.assertRaisesRegex(OSError, "uncertain"):
                self.repl._deliver_waiting()
        with self.assertRaisesRegex(OSError, "resume"):
            writer.append("reply.finished", answer=None, tokens=None)
        for _ in range(2):
            self.reopen()
            self.assertFalse(self.repl.log.inbox.pending())
            self.assertEqual(self.repl.conversation.messages, (UserMessage("Once"),))
        records = events_of(writer.path)
        self.assertEqual([row["sequence"] for row in records], list(range(1, len(records) + 1)))
        # The retired writer stopped mid-run, so reopening holds automatic delivery.
        self.assertEqual([row["event"] for row in records[2:4]], ["inbox.paused", "session.resumed"])
        self.assertEqual(sum(row["event"] == "user.message" for row in records), 1)

    def test_directory_sync_retry_survives_resume_and_keeps_intentional_duplicates(self):
        composer = Composer(self.repl)
        box = self.repl.log.inbox
        failed, confirmed = Event(), Event()
        self.repl.display.error = lambda text: failed.set()
        self.repl.display.notice = lambda text: confirmed.set()

        def work():
            self.keyboard.send_text("same operation\t")
            self.assertTrue(failed.wait(3))
            published, = box.pending()
            self.keyboard.send_text("\t")
            self.assertTrue(confirmed.wait(3))
            self.assertEqual(box.pending(), [published])
            confirmed.clear()
            self.keyboard.send_text("same operation\t")
            self.assertTrue(confirmed.wait(3))
            return published

        with patch.object(box, "_sync_directory", side_effect=[OSError("sync"), None, None]) as sync:
            first = composer.run(work)
            self.assertEqual(sync.call_count, 3)
        self.reopen()
        rows = self.repl.log.inbox.pending()
        self.assertEqual(rows[0], first)
        self.assertEqual([item.text for item in rows], ["same operation"] * 2)
        self.assertNotEqual(rows[0].id, rows[1].id)

    def test_uncertain_publication_cannot_become_an_idle_resubmission(self):
        composer = Composer(self.repl)
        failed = Event()
        self.repl.display.error = lambda text: failed.set()

        def work():
            self.keyboard.send_text("only once\t")
            self.assertTrue(failed.wait(3))

        with patch.object(self.repl.log.inbox, "_sync_directory", side_effect=OSError("sync")):
            composer.run(work)
        self.assertFalse(composer.draft)
        self.assertEqual([row.text for row in self.repl.log.inbox.pending()], ["only once"])

    def test_cancelled_reply_pauses_delivery_until_explicit_resume(self):
        repl = self.repl
        repl.log.append("user.message", turn=1, text="First")
        repl.log.inbox.enqueue("queue", "Next")
        repl.log.append("reply.finished", answer="", tokens=0, stop_reason="cancelled")
        for _ in range(2):
            self.reopen()
            repl.run_command("/tasks")
            self.assertFalse(repl._deliver_waiting())
            self.assertEqual(len(repl.log.inbox.pending()), 1)
            self.assertEqual(self.model.seen, [])
        repl.run_command("/tasks resume")
        self.reopen()
        self.assertTrue(repl._deliver_waiting())
        self.assertFalse(repl.log.inbox.pending())

    def test_stop_at_the_budget_boundary_holds_pending_work(self):
        run = Composer.run

        def stop_at_exit(composer, execute):
            result = run(composer, execute)
            composer.cancelled.set()
            return replace(result, stop_reason="token_budget")

        self.repl.log.inbox.enqueue("queue", "Pending")
        with patch.object(Composer, "run", stop_at_exit):
            self.repl.send("Work")
        self.reopen()
        self.assertTrue(self.repl.log.inbox.receipts.paused)
        self.assertFalse(self.repl._deliver_waiting())
        self.assertEqual([row.text for row in self.repl.log.inbox.pending()], ["Pending"])

    def test_pause_belongs_to_one_session_and_direct_input_releases_it(self):
        repl = self.repl
        path = repl.log.path
        repl.log.inbox.enqueue("queue", "Next")
        repl.log.append("inbox.paused")
        repl.new_session()
        self.assertFalse(repl.log.inbox.receipts.paused)
        self.assertTrue(repl._switch_session(repl._restore(path)))
        self.assertFalse(repl._deliver_waiting())
        repl.send("Continue")
        self.reopen()
        self.assertTrue(repl._deliver_waiting())

    def test_late_corrections_precede_queued_work_and_cannot_amend_its_delegation(self):
        repl = self.repl
        repl.log.append("user.message", turn=1, text="A")
        repl.log.append("reply.finished", answer="Done", tokens=0, stop_reason="end_turn")
        box = repl.log.inbox
        box.enqueue("queue", "B")
        box.enqueue("steer", "Only for A")
        box.enqueue("steer", "Also A")
        self.reopen()
        self.assertTrue(repl._deliver_waiting())
        self.assertEqual(self.model.seen[0].messages[-1].text, "Only for A")
        self.assertEqual(self.model.seen[1].messages[-1].text, "Also A")
        self.reopen()
        instructions = repl.log.inbox.receipts.instructions
        self.assertEqual([row.text for row in instructions.corrections], ["Only for A", "Also A"])
        self.assertTrue(repl._deliver_waiting())
        self.assertEqual(self.model.seen[-1].messages[-1].text, "B")
        self.reopen()
        self.assertEqual(repl.log.inbox.receipts.instructions.delegate("B"), "B")

    def test_late_correction_leaves_unsent_text_and_attachments_in_the_editor(self):
        repl = self.repl
        repl.log.append("user.message", turn=1, text="A")
        repl.log.append("reply.finished", answer="Done", tokens=0, stop_reason="end_turn")
        repl.log.inbox.enqueue("queue", "B")
        repl.log.inbox.enqueue("steer", "Only for A")
        self.reopen()
        image = ImageBlock(b"pixels", "image/png")
        repl._set_draft(InputDraft("next", (image,)))
        defaults = []

        class Editor(Composer):
            def run(self, operation):
                defaults.append(self.draft)
                return super().run(operation)

        with patch("wippen.repl.session.Composer", Editor):
            self.assertTrue(repl._deliver_waiting())
        self.assertEqual(defaults, ["next"])
        self.assertEqual(self.model.seen[0].messages[-1], UserMessage("Only for A"))
        self.assertEqual((repl._draft.text, repl._attachments), ("next", [image]))
        # The unsent text still holds back the queued task.
        self.assertFalse(repl._deliver_waiting())
        self.assertEqual([row.text for row in repl.log.inbox.pending()], ["B"])
        self.reopen()
        inputs = [message for message in repl.conversation.messages if isinstance(message, UserMessage)]
        self.assertEqual(inputs, [UserMessage("A"), UserMessage("Only for A")])

    def test_skipped_messages_are_explained_once_with_their_cause(self):
        repl = self.repl
        hints = []
        repl.display.hint = hints.append
        repl.log.append("user.message", turn=1, text="A")
        held = repl.log.inbox.enqueue("steer", "Only for A")
        repl.log.append("user.message", turn=2, text="B")
        for _ in range(2):
            self.assertFalse(repl._deliver_waiting())
        self.assertEqual(hints, [f"Corrections held for an earlier task: #{held}. /tasks discard NUMBER removes one."])
        repl.log.inbox.enqueue("mail", "Note", sender="a" * 32)
        repl.log.inbox.receipts.wakes = MAX_WAKES
        for _ in range(2):
            self.assertFalse(repl._deliver_waiting())
        self.assertEqual(len(hints), 2)
        self.assertTrue(hints[1].startswith(f"Agent messages wait for your next input: automatic replies stop after {MAX_WAKES}"))
        self.assertIn(f"#{held}", hints[1])

    def test_pause_hint_needs_live_input(self):
        hints = []
        self.repl.display.hint = hints.append
        self.repl.log.append("inbox.paused")
        self.repl.live_input = False  # As on native Windows or redirected input.
        self.repl._session_notices()
        self.assertEqual(hints, [])
        self.repl.live_input = True
        self.repl._session_notices()
        self.assertEqual(hints, ["Automatic delivery paused. Use /tasks resume or send a new input."])

    def test_old_steer_is_held_when_a_direct_prompt_overtakes_it(self):
        repl = self.repl
        repl.log.append("user.message", turn=1, text="A")
        repl.log.append("reply.finished", answer="Done", tokens=0, stop_reason="end_turn")
        repl.log.inbox.enqueue("steer", "Only for A")
        self.reopen()
        repl.send("B")
        self.assertFalse(repl._deliver_waiting())
        self.assertEqual([row.text for row in repl.log.inbox.pending()], ["Only for A"])
        self.assertEqual(repl.log.inbox.receipts.instructions.delegate("B"), "B")
        self.assertFalse(any(m.text == "Only for A" for m in self.model.seen[-1].messages if isinstance(m, UserMessage)))


class IdlePromptTests(TestCase):
    """Drive the idle loop with scripted prompt results instead of key timing."""

    def run_repl(self, answers, *, on_start=None, during_first_request=None):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        self.model = ScriptedSession(*[ModelReply(AssistantMessage("done"), "end_turn", "end_turn", {}, 1) for _ in range(3)])
        self.shown = io.StringIO()
        config = replace(settings(SimpleNamespace(session=lambda: self.model), root), on_start=on_start)
        self.defaults = []
        answers = iter(answers)
        with create_pipe_input() as keyboard:
            if during_first_request is not None:
                prepare = self.model.prepare

                def first(conversation, *, allow_tools):
                    if not self.model.seen:
                        during_first_request(keyboard)
                    return prepare(conversation, allow_tools=allow_tools)

                self.model.prepare = first
            repl = live_repl(config, keyboard, display_output=PlainTextOutput(self.shown))
            self.assertTrue(repl.live_input)
            repl._clock = iter([0.0, 0.5, 2.0, 2.5]).__next__

            def prompt(*args, default, **kwargs):
                self.defaults.append(default)
                answer = next(answers, EOFError)
                if isinstance(answer, type) and issubclass(answer, BaseException):
                    raise answer
                return answer(repl, default) if callable(answer) else answer

            with patch.object(repl._prompt, "prompt", prompt):
                self.assertEqual(repl.run(), 0)
        self.log = sorted((root / "logs").glob("*.jsonl"))[0]
        repl._open_session(repl._restore(self.log))
        self.addCleanup(repl._close_session)
        return repl

    def test_double_ctrl_c_on_a_draft_quits_without_starting_held_work(self):
        def start(repl):
            repl.log.inbox.enqueue("queue", "Task B")
            repl._set_draft(InputDraft("unsent idea"))

        repl = self.run_repl([KeyboardInterrupt, KeyboardInterrupt], on_start=start)
        self.assertEqual(self.model.seen, [])
        self.assertEqual(self.defaults, ["unsent idea", ""])
        self.assertEqual([row.text for row in repl.log.inbox.pending()], ["Task B"])
        # The cleared draft held the task back. It stays held after a resume.
        self.assertTrue(repl.log.inbox.receipts.paused)
        self.assertEqual(self.shown.getvalue().count("Automatic delivery paused"), 1)
        self.assertEqual(self.shown.getvalue().count("press ctrl+c again to quit"), 1)

    def test_work_arriving_between_two_ctrl_c_presses_does_not_start(self):
        def arrive_then_interrupt(repl, default):
            repl.log.inbox.enqueue("queue", "Arrived")
            raise KeyboardInterrupt

        repl = self.run_repl([arrive_then_interrupt, KeyboardInterrupt])
        self.assertEqual(self.model.seen, [])
        self.assertEqual([row.text for row in repl.log.inbox.pending()], ["Arrived"])
        # Nothing was cleared, so nothing was paused either.
        self.assertFalse(repl.log.inbox.receipts.paused)

    def test_late_correction_goes_before_unsent_text(self):
        typed = Event()

        class Editor(Composer):
            def __init__(self, repl):
                super().__init__(repl)
                self.prompt.default_buffer.on_text_changed += (
                    lambda buf: typed.set() if buf.text == "next idea" else None)

        def correct_then_type(keyboard):
            # The correction is sent with Enter; the next idea stays unsent.
            keyboard.send_text("Leave B alone\rnext idea")
            self.assertTrue(typed.wait(3))

        send_draft = lambda repl, default: default
        with patch("wippen.repl.session.Composer", Editor):
            repl = self.run_repl(["Edit A and B", send_draft], during_first_request=correct_then_type)
        self.assertEqual([request.messages[-1].text for request in self.model.seen],
                         ["Edit A and B", "Leave B alone", "next idea"])
        self.assertEqual(self.defaults, ["", "next idea", ""])
        self.assertFalse(repl.log.inbox.pending())
        self.assertNotIn("Automatic replies paused", self.shown.getvalue())


class EncodingTests(TestCase):
    def test_tool_result_precedes_correction_on_every_protocol(self):
        gemini = GeminiSession(SimpleNamespace(base_url="https://example.com"), "example", "system")
        media = WireMedia(gemini)
        encoders = {
            "gemini": lambda c: gemini.prepare(c, allow_tools=True).send.args[0]["input"],
            "anthropic": lambda c: anthropic_messages._encode_messages(c, media),
            "openai": lambda c: openai_responses._encode_input(c, media),
            "chat-completions": lambda c: chat_completions._encode_messages(c, "system", media),
        }
        for protocol, encode in encoders.items():
            with self.subTest(protocol=protocol):
                native = NativeContent(protocol, ({"type": "function_call", "id": "c"},))
                assistant = replace(calling("c").message, native=native)
                old = Conversation.start("start").append(assistant).append(ToolMessage((ToolResult("c", "result"),)))
                before = encode(old)
                after = encode(old.append(UserMessage("correction")))
                self.assertEqual(before, after[:-1])
                self.assertIn("result", json.dumps(after[-2]))
                self.assertIn("correction", json.dumps(after[-1]))
