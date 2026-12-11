"""Drive the production composer and request encoders without a real terminal."""

import json
from dataclasses import replace
from threading import Event, current_thread
from types import SimpleNamespace
from unittest import TestCase

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from test_repl import ScriptedSession, calling, settings, workspace
from wippen.core.messages import AssistantMessage, Conversation, ModelReply, NativeContent, ToolMessage, ToolResult, UserMessage
from wippen.providers import anthropic_messages, chat_completions, openai_responses
from wippen.providers.gemini_interactions import GeminiSession
from wippen.providers.media import WireMedia
from wippen.repl.composer import Composer
from wippen.repl.session import Repl


class LiveInputTests(TestCase):
    def setUp(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        self.keyboard = self.enterContext(create_pipe_input())
        self.model = ScriptedSession(calling("c"), *[
            ModelReply(AssistantMessage("done"), "end_turn", "end_turn", {}, 1) for _ in range(3)
        ])
        self.repl = Repl(settings(SimpleNamespace(session=lambda: self.model), root),
                         input=self.keyboard, output=DummyOutput())
        self.repl.live_input = True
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

    def test_status_keeps_revision_and_stop_pauses_automatic_work(self):
        self.repl.log.append("user.message", text="Check file A.", turn=1)
        before = self.repl.log.inbox.receipts.revision
        self.repl.run_command("/tasks")
        self.assertEqual(self.repl.log.inbox.receipts.revision, before)
        self.repl.log.inbox.enqueue("queue", "Another task")
        self.repl._delivery_paused = True
        self.assertFalse(self.repl._deliver_waiting())
        self.repl.run_command("/tasks resume")
        self.assertFalse(self.repl._delivery_paused)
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

    def test_stop_reaches_worker(self):
        composer = Composer(self.repl)

        def work():
            self.keyboard.send_text("\x03")
            return composer.cancelled.wait(3)

        self.assertTrue(composer.run(work))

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
