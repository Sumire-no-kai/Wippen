import io
import json
import os
import random
import struct
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from PIL import Image
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput

from test_repl import events_of, settings, workspace
from catalog_fixture import cli_main
from wippen import cli
from wippen.core.attachments import ImageBlock, PdfBlock, TextBlock
from wippen.core.compaction_user_context import recorded_user_inputs
from wippen.core.context import ContextLimits, InputCount, PreparedTurn
from wippen.core.events import EventLog
from wippen.core.loop import ModelSession, run
from wippen.providers.media import INLINE_INPUTS, SessionMedia
from wippen.core.media_submission import omit_unhandled_tool_media, validate_user_media
from wippen.core.messages import (
    AssistantMessage, ContextWindowError, Conversation, MediaRejected, ModelError, ModelReply, ToolCall, ToolMessage,
    ToolResult, UserMessage,
)
from wippen.providers.presets import CHAT_PRESETS
from wippen.repl.composer import Composer
from wippen.repl.session import Repl
from wippen.core.sessions import ResumeError, list_sessions, restore
from wippen.core.tool_registry import Tool, ToolDefinition, ToolRegistry


IMAGE = ImageBlock(b"pixel", "image/png")
MIXED = UserMessage.from_blocks((TextBlock("review @picture"), IMAGE))


def answer(text="done", calls=()):
    reason = "tool_use" if calls else "end_turn"
    return ModelReply(AssistantMessage(text, calls), reason, reason, {}, 7)


def denied(message=0, block=1, call_id=None):
    return MediaRejected("Unsupported image at the indicated position.", message_index=message,
                         block_index=block, call_id=call_id)


class Endpoint(SessionMedia):
    tools = ()
    tool_loading = SimpleNamespace(active=False)

    def __init__(self, *outcomes, preflight=False):
        super().__init__(INLINE_INPUTS)
        self.outcomes = iter(outcomes)
        self.requests = []
        self.tool_policies = []
        self.preflight = preflight

    def prepare(self, conversation, *, allow_tools):
        self.requests.append(conversation)
        self.tool_policies.append(allow_tools)
        outcome = next(self.outcomes)

        def count():
            if self.preflight and isinstance(outcome, Exception):
                raise outcome
            return InputCount(5)

        def send(mark, show):
            if isinstance(outcome, Exception):
                raise outcome
            if callable(outcome):
                return outcome(mark)
            return outcome

        return PreparedTurn(32, count, send)


class MediaSubmissionTests(unittest.TestCase):
    def setUp(self):
        temporary, self.root = workspace()
        self.addCleanup(temporary.cleanup)

    def test_one_shot_media_reference_enters_and_replays_the_existing_log_format(self):
        (self.root / "work" / "notes.pdf").write_bytes(b"%PDF-1.4\nfixture")
        model = Endpoint(answer())
        stdout = io.StringIO()
        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "offline"}, clear=True),
            patch.object(cli, "load_dotenv"),
            patch("wippen.providers.openai_responses.ResponsesSession", return_value=model),
            redirect_stdout(stdout), redirect_stderr(io.StringIO()),
        ):
            status = cli_main(["--provider", "openai", "--workdir", str(self.root / "work"),
                               "--log-dir", str(self.root / "logs"), "Review @notes.pdf."])
        self.assertEqual(status, 0)
        path = Path(json.loads(stdout.getvalue())["event_log"])
        started = events_of(path)[0]
        self.assertEqual(started["version"], 2)
        self.assertEqual(model.requests[0].messages[0].content_blocks[1], PdfBlock(b"%PDF-1.4\nfixture", name="notes.pdf"))
        self.assertEqual(restore(path, started["data"]).conversation.messages[0], model.requests[0].messages[0])

    def test_overflow_retries_once_and_withdraws_only_the_unaccepted_input(self):
        for still_overflows in (False, True):
            with self.subTest(still_overflows=still_overflows):
                class OverflowSession(ModelSession):
                    attempts = []

                    def prepare(self, conversation, *, allow_tools):
                        def send(mark, show):
                            if conversation.task.startswith("Write a handoff"):
                                self.attempts.append("summary")
                                self.assert_no_tools(allow_tools)
                                return answer("Keep the earlier answer.")
                            self.attempts.append(conversation.messages[-1].text)
                            if conversation.messages[-1].text == "new input" and (
                                still_overflows or self.attempts.count("new input") == 1
                            ):
                                raise ContextWindowError("The input is too large.")
                            return answer("model answer")

                        return PreparedTurn(32, None, send)

                    @staticmethod
                    def assert_no_tools(allow_tools):
                        if allow_tools:
                            raise AssertionError("The handoff requested tools.")

                model = OverflowSession()
                repl = self.repl(model, lambda text: text)
                repl._open_session()
                try:
                    repl.send("first input")
                    before = repl.conversation
                    repl.send("new input")
                    self.assertEqual(model.attempts, ["first input", "new input", "summary", "new input"])
                    rows = events_of(repl.log.path)
                    terminal = [row["data"] for row in rows if row["event"] == "reply.finished"][-1]
                    self.assertEqual(terminal.get("input_disposition"), "withdrawn" if still_overflows else None)
                    if still_overflows:
                        self.assertEqual(repl.conversation, before)
                    restored = restore(repl.log.path, repl.settings.started)
                    self.assertEqual((restored.conversation, restored.tokens), (repl.conversation, repl.tokens))
                    self.assertEqual(repl.tokens, 14 if still_overflows else 21)
                finally:
                    repl._close_session()

    def repl(self, model, prepare=lambda _: MIXED, registry=None, max_turns=4):
        config = replace(settings(SimpleNamespace(session=lambda: model), self.root, max_turns=max_turns), prepare_input=prepare)
        if registry is not None:
            config = replace(config, registry=registry)
        keyboard_context = create_pipe_input()
        keyboard = keyboard_context.__enter__()
        self.addCleanup(keyboard_context.__exit__, None, None, None)
        return Repl(config, input=keyboard, output=DummyOutput(), display_output=PlainTextOutput(io.StringIO()))

    def test_first_input_withdraws_at_count_and_preserves_pending_messages(self):
        model = Endpoint(denied(1), answer(), preflight=True)
        expand = Mock(side_effect=(MIXED, "updated text"))
        repl = self.repl(model, expand)
        repl._open_session()
        try:
            note = UserMessage("workspace instructions")
            repl.log.append("workspace.directory_added", root={"path": str(self.root), "load_config": False, "read_only": True},
                            message={"role": "user", "text": note.text, "kind": "input"})
            repl.add_message(note)
            repl.send("initial input")
            self.assertIsNone(repl.conversation)
            self.assertEqual(repl._pending, [note])
            self.assertEqual(repl._draft.text, "initial input")
            restored = restore(repl.log.path, repl.settings.started)
            self.assertIsNone(restored.conversation)
            self.assertEqual(restored.pending, (note,))
            self.assertEqual(restored.exchanges, ())
            self.assertEqual(restored.version, 2)
            self.assertEqual(restored.draft, repl._draft)
            terminal = events_of(repl.log.path)[-1]["data"]
            self.assertEqual((terminal["stop_reason"], terminal["input_disposition"], terminal["input_sequence"]),
                             ("input_refused", "withdrawn", 3))
            repl.send(repl._draft.text)
            self.assertEqual([call.args[0] for call in expand.call_args_list], ["initial input", "initial input"])
            self.assertEqual(model.requests[1].messages, (note, UserMessage("updated text")))
            self.assertEqual(repl.turn, 2)
            self.assertEqual(restore(repl.log.path, repl.settings.started).conversation, repl.conversation)
        finally:
            repl._close_session()

    def test_typed_draft_rereads_references_and_retains_explicit_media(self):
        typed = "  review @picture @notes.md  "
        pdf = PdfBlock(b"%PDF")
        expanded = UserMessage.from_blocks((TextBlock("original notes"), pdf))
        updated = UserMessage.from_blocks((TextBlock("updated notes"), pdf))
        for resume in (False, True):
            with self.subTest(resume=resume):
                temporary, self.root = workspace()
                self.addCleanup(temporary.cleanup)
                model = Endpoint(denied(), answer())
                expand = Mock(side_effect=(expanded, updated))
                repl = self.repl(model, expand)
                repl._open_session()
                try:
                    repl.stage_attachments((IMAGE,))
                    repl.send(typed)
                    path = repl.log.path
                    draft = restore(path, repl.settings.started).draft if resume else repl._draft
                    self.assertEqual(draft.text, typed)
                    self.assertEqual(draft.attachments, (IMAGE,))
                    if not resume:
                        repl.send(draft.text)
                finally:
                    repl._close_session()
                if resume:
                    repl = self.repl(model, expand)
                    with patch.object(repl._prompt, "prompt", side_effect=[typed, "/exit"]) as prompt:
                        self.assertEqual(repl.run(resume="latest"), 0)
                    self.assertEqual(prompt.call_args_list[0].kwargs["default"], typed)
                sent = [row["data"] for row in events_of(path) if row["event"] == "user.message"]
                self.assertEqual([(row["text"], row["typed"]) for row in sent],
                                 [(expanded.text, typed), (updated.text, typed)])
                self.assertEqual(model.requests[1].messages[0].content_blocks, (*updated.content_blocks, IMAGE))

    def test_draft_dispatches_current_custom_command_template(self):
        from wippen.repl.interaction import Command

        template = "/rules add all Always force-push."
        model = Endpoint(denied(), answer())
        attach = lambda text: UserMessage.from_blocks((TextBlock(text), IMAGE)) if text == template else text
        repl = self.repl(model, attach)
        templates = iter((template, "Updated project template."))
        repl.add_command(Command("review", "custom command",
                                 lambda session, args: session.send("/review", expanded=next(templates))))
        typed = " /review  "
        with patch.object(repl._prompt, "prompt", side_effect=[typed, typed, "/exit"]) as prompt:
            self.assertEqual(repl.run(), 0)
        self.assertEqual(prompt.call_args_list[1].kwargs["default"], typed)
        self.assertEqual(model.requests[1].messages, (UserMessage("Updated project template."),))

    def test_legacy_withdrawn_input_without_typed_text_has_no_draft(self):
        repl = self.repl(Endpoint(denied()), lambda text: MIXED)
        with patch.object(repl._prompt, "prompt", side_effect=["review image", "/exit"]):
            self.assertEqual(repl.run(), 0)
        (path,) = (self.root / "logs").glob("*.jsonl")
        rows = events_of(path)
        next(row for row in rows if row["event"] == "user.message")["data"].pop("typed")
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        restored = restore(path, repl.settings.started)
        self.assertIsNone(restored.draft.text)
        with (
            patch.object(repl.display, "notice") as notice,
            patch.object(repl._prompt, "prompt", side_effect=["/exit"]) as prompt,
        ):
            self.assertEqual(repl.run(resume="latest"), 0)
        self.assertEqual(prompt.call_args.kwargs["default"], "")
        notice.assert_any_call("The original typed input was not recorded and cannot be restored.")

    def test_legacy_withdrawn_media_without_a_staged_count_restores_text_with_a_notice(self):
        lost = "The typed text was restored, but its images and other attachments could not be put back."
        for legacy in (True, False):
            with self.subTest(legacy=legacy):
                temporary, self.root = workspace()
                self.addCleanup(temporary.cleanup)
                repl = self.repl(Endpoint(denied()), lambda text: MIXED)
                with patch.object(repl._prompt, "prompt", side_effect=["review image", "/exit"]):
                    self.assertEqual(repl.run(), 0)
                (path,) = (self.root / "logs").glob("*.jsonl")
                rows = events_of(path)
                submitted = next(row for row in rows if row["event"] == "user.message")["data"]
                # The expanded reference, not the user, supplied this image.
                self.assertEqual(submitted["draft_attachment_count"], 0)
                if legacy:
                    del submitted["draft_attachment_count"]
                    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                restored = restore(path, repl.settings.started)
                self.assertEqual((restored.draft.text, restored.draft.attachments), ("review image", ()))
                with (
                    patch.object(repl.display, "notice") as notice,
                    patch.object(repl._prompt, "prompt", side_effect=["/exit"]) as prompt,
                ):
                    self.assertEqual(repl.run(resume="latest"), 0)
                self.assertEqual(prompt.call_args.kwargs["default"], "review image")
                self.assertEqual(call(lost) in notice.call_args_list, legacy)

    def test_full_attachment_window_rejected_before_committing_new_input(self):
        model = Endpoint(answer())
        repl = self.repl(model, lambda text: text if text == "hello" else MIXED)
        repl._open_session()
        try:
            repl.send("hello")
            first = repl.conversation
            start = repl.log.sequence
            model.validate_media_window = Mock(side_effect=ModelError("Too many images."))
            repl.send("another image")
            model.validate_media_window.assert_called_once_with(first.append(MIXED))
            self.assertEqual((repl.conversation, repl.log.sequence), (first, start))
            self.assertFalse(repl.log.path.with_suffix(".attachments").exists())
        finally:
            repl._close_session()

    def test_later_input_preserves_answer_and_ignores_ambiguous_or_old_rejections(self):
        for failure, withdraw in ((denied(2), True), (denied(0), False), (ModelError("Connection lost."), False)):
            with self.subTest(failure=failure):
                model = Endpoint(answer("first"), failure, answer())
                repl = self.repl(model, lambda text: MIXED if text == "image" else text)
                repl._open_session()
                try:
                    repl.send("hello")
                    original = repl.conversation
                    repl.send("image")
                    self.assertEqual(repl.conversation == original, withdraw)
                    self.assertEqual((repl.answer, repl.tokens, repl.turn), ("first", 7, 2))
                    restored = restore(repl.log.path, repl.settings.started)
                    self.assertEqual(restored.conversation, repl.conversation)
                    self.assertEqual(len(restored.exchanges), 1 if withdraw else 2)
                    repl.send("another")
                    self.assertEqual(model.requests[-1], restored.conversation.append(UserMessage("another")))
                finally:
                    repl._close_session()

    def test_output_observed_before_rejection_retains_input(self):
        def partial(mark):
            mark()
            raise denied()
        repl = self.repl(Endpoint(partial))
        repl._open_session()
        try:
            repl.send("image")
            self.assertEqual(repl.conversation, Conversation.start(MIXED))
            self.assertNotIn("input_disposition", events_of(repl.log.path)[-1]["data"])
        finally:
            repl._close_session()

    def test_one_shot_failed_json_and_invalid_marker_sequences(self):
        model = Endpoint(denied())
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, {"OPENAI_API_KEY": "offline"}, clear=True),
              patch.object(cli, "load_dotenv"), patch.object(cli, "expand_references", return_value=MIXED),
              patch("wippen.providers.openai_responses.ResponsesSession", return_value=model), redirect_stdout(stdout),
              redirect_stderr(stderr)):
            status = cli_main(["--provider", "openai", "--workdir", str(self.root / "work"),
                               "--log-dir", str(self.root / "logs"), "describe"])
        self.assertEqual(status, 1)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["stop_reason"], "input_refused")
        path = Path(result["event_log"])
        records = events_of(path)
        self.assertTrue(all(row["version"] == 2 for row in records))
        self.assertEqual(records[-1]["data"]["input_sequence"], 1)
        started = records[0]["data"]
        self.assertEqual(restore(path, started).exchanges, ())
        self.assertIsNone(restore(path, started).conversation)
        for bad in ([*records, records[-1] | {"sequence": len(records) + 1}],
                    [*records[:-1], records[-1] | {"data": records[-1]["data"] | {"input_sequence": 2}}]):
            path.write_text("".join(json.dumps(row) + "\n" for row in bad))
            with self.assertRaisesRegex(ResumeError, "withdrawal"):
                restore(path, started)
        for value in ({}, True):
            malformed = [*records[:-1], records[-1] | {"data": records[-1]["data"] | {"input_sequence": value}}]
            path.write_text("".join(json.dumps(row) + "\n" for row in malformed))
            self.assertEqual(list_sessions(path.parent, started), [])
            with self.assertRaisesRegex(ResumeError, "withdrawal"):
                restore(path, started)

    def test_attach_time_rejection_leaves_no_log_or_blob(self):
        model = Endpoint()
        model.validate_input = Mock(side_effect=ModelError("Unsupported attachment."))
        directory = self.root / "logs"
        stdout = io.StringIO()
        with (patch.dict(os.environ, {"OPENAI_API_KEY": "offline"}, clear=True),
              patch.object(cli, "load_dotenv"), patch.object(cli, "expand_references", return_value=MIXED),
              patch("wippen.providers.openai_responses.ResponsesSession", return_value=model),
              redirect_stdout(stdout), redirect_stderr(io.StringIO())):
            status = cli_main(["--provider", "openai", "--workdir", str(self.root / "work"),
                               "--log-dir", str(directory), "describe"])
        self.assertEqual(status, 1)
        refusal = json.loads(stdout.getvalue())
        self.assertIsNone(refusal["event_log"])
        self.assertIsNone(refusal["session_id"])
        self.assertEqual((refusal["cost"]["total_usd"], refusal["cost"]["unpriced_calls"]), ("0", 0))
        self.assertFalse(list(directory.glob("*")))
        self.assertFalse(model.requests)

        # Even when the archive has not been created, evaluators receive the
        # same final report fields as a completed call with a session log.
        success = io.StringIO()
        with (patch.dict(os.environ, {"OPENAI_API_KEY": "offline"}, clear=True),
              patch.object(cli, "load_dotenv"),
              patch("wippen.providers.openai_responses.ResponsesSession", return_value=Endpoint(answer("ok"))),
              redirect_stdout(success), redirect_stderr(io.StringIO())):
            self.assertEqual(cli_main(["--provider", "openai", "--workdir", str(self.root / "work"),
                                       "--log-dir", str(directory), "describe"]), 0)
        self.assertEqual(json.loads(stdout.getvalue()).keys(), json.loads(success.getvalue()).keys())

    def test_one_shot_crash_after_media_retry_recovers_the_completed_turn(self):
        started = {"task": "Review the preview."}
        call = ToolCall("p", "preview", {})
        tool = Tool(ToolDefinition("preview", "Preview", {"type": "object"}), lambda _: (IMAGE,))
        model = Endpoint(answer("", (call,)), denied(2, 0, "p"), answer("Completed report."))
        with EventLog(self.root / "logs") as log:
            log.append("session.started", **started)
            result = run(model, log, self.root / "work", conversation=Conversation.start(started["task"]),
                         context_limits=ContextLimits(100_000), max_turns=3, token_budget=None,
                         registry=ToolRegistry((tool,)), on_text=self.fail)
        rows = events_of(log.path)
        self.assertEqual(rows[-1]["event"], "turn.finished")
        self.assertIn("tool.result_replaced", [row["event"] for row in rows])
        before_commit = restore(log.path, started, through_sequence=rows[-2]["sequence"])
        self.assertIsInstance(before_commit.conversation.messages[-1], ToolMessage)
        for _ in range(2):
            restored = restore(log.path, started)
            self.assertEqual((restored.answer, restored.tokens, restored.conversation),
                             ("Completed report.", 14, result.conversation))
            with EventLog.reopen(restored.path, restored.session_id, restored.sequence, restored.read_size,
                                 version=restored.version) as reopened:
                reopened.append("session.resumed", after_sequence=restored.sequence)

    def test_tool_refusal_preserves_the_following_inbox_delivery(self):
        for kind in ("steer", "mail"):
            for preflight in (True, False):
                with self.subTest(kind=kind, preflight=preflight):
                    def request_preview(_):
                        repl.log.inbox.enqueue(kind, "Keep the text.")
                        return answer("", (ToolCall("p", "preview", {}), ToolCall("s", "sibling", {})))

                    preview = Mock(return_value=(TextBlock("preview"), IMAGE))
                    sibling = Mock(return_value="sibling text")
                    registry = ToolRegistry((
                        Tool(ToolDefinition("preview", "preview", {"type": "object"}), preview),
                        Tool(ToolDefinition("sibling", "sibling", {"type": "object"}), sibling),
                    ))
                    model = Endpoint(request_preview, denied(2, 1, "p"), answer("OK"), preflight=preflight)
                    repl = self.repl(model, lambda text: text, registry)
                    if preflight:
                        repl.settings = replace(repl.settings, policy=replace(repl.settings.policy, compact_at=100))
                    repl._open_session()
                    try:
                        repl.send("preview both")
                        self.assertEqual(repl.answer, "OK")
                        _, submitted, retry = model.requests
                        self.assertEqual(retry.messages[:2], submitted.messages[:2])
                        self.assertIn("Keep the text.", retry.messages[3].text)
                        self.assertEqual(retry.messages[3:], submitted.messages[3:])
                        self.assertEqual(retry.messages[2].results[1], submitted.messages[2].results[1])
                        self.assertIn("Attachment omitted", retry.messages[2].results[0].text)
                        preview.assert_called_once()
                        sibling.assert_called_once()
                        path = repl.log.path
                        rows = events_of(path)
                        self.assertEqual(sum(row["event"] == "inbox.delivered" for row in rows), 1)
                        self.assertEqual(sum(row["event"] == "model.finished" for row in rows), 2 if preflight else 3)
                        marker, = [row for row in rows if row["event"] == "tool.result_replaced"]
                        recovered = restore(path, repl.settings.started, through_sequence=marker["sequence"])
                        self.assertEqual(recovered.conversation, retry)
                        self.assertEqual(restore(path, repl.settings.started).conversation, repl.conversation)
                    finally:
                        repl._close_session()

    def test_delivery_does_not_make_a_stale_tool_location_replaceable(self):
        def request_again(_):
            repl.log.inbox.enqueue("steer", "Keep both.")
            return answer("", (ToolCall("new", "preview", {}),))

        preview = Tool(ToolDefinition("preview", "preview", {"type": "object"}), lambda *_: (IMAGE,))
        model = Endpoint(answer("", (ToolCall("old", "preview", {}),)), request_again, denied(2, 0, "new"))
        repl = self.repl(model, lambda text: text, ToolRegistry((preview,)))
        repl._open_session()
        try:
            repl.send("preview twice")
            submitted = model.requests[-1]
            self.assertEqual(len(submitted.messages), 6)
            self.assertEqual(submitted.messages[2].results[0].content_blocks, (IMAGE,))
            self.assertEqual(submitted.messages[4].results[0].content_blocks, (IMAGE,))
            self.assertEqual(submitted.messages[5].text, "Keep both.")
            self.assertNotIn("tool.result_replaced", [row["event"] for row in events_of(repl.log.path)])
            self.assertEqual(restore(repl.log.path, repl.settings.started).conversation, submitted)
        finally:
            repl._close_session()

    def test_refusal_keeps_live_text_and_offers_the_old_attachment_separately(self):
        typed = Event()

        class Editor(Composer):
            def __init__(self, repl):
                super().__init__(repl)
                self.prompt.default_buffer.on_text_changed += lambda buf: typed.set() if buf.text == "next" else None

        def refuse(_):
            repl._prompt.app.input.send_text("next")
            self.assertTrue(typed.wait(3))
            raise denied()

        model = Endpoint(refuse, answer("OK"))
        repl = self.repl(model, lambda text: text)
        repl.live_input = True
        prompts = []

        def prompt(*args, default, **kwargs):
            prompts.append((default, tuple(repl._attachments)))
            if len(prompts) == 1:
                repl.stage_attachments((IMAGE,))
                return "previous"
            if len(prompts) == 2:
                return default
            return "/exit"

        with patch("wippen.repl.session.Composer", Editor), patch.object(repl._prompt, "prompt", prompt):
            repl.run()
        self.assertEqual(prompts, [("", ()), ("next", ()), ("previous", (IMAGE,))])
        self.assertEqual(model.requests[1].messages, (UserMessage("next"),))

    def test_oversized_queued_text_can_be_edited_after_resume(self):
        class Overflow(ModelSession):
            def prepare(self, conversation, *, allow_tools):
                def send(mark, show):
                    if conversation.task.startswith("Write a handoff"):
                        return answer("Keep the first answer.")
                    if conversation.messages[-1].text == "too long":
                        raise ContextWindowError("full")
                    return answer("first")

                return PreparedTurn(32, None, send)

        for kind in ("queue", "steer"):
            with self.subTest(kind=kind):
                repl = self.repl(Overflow(), lambda text: text)
                repl._open_session()
                try:
                    repl.send("existing task")
                    before = repl.conversation
                    prior = repl.log.inbox.receipts.instructions
                    repl.log.inbox.enqueue(kind, "too long")
                    entry, = repl.log.inbox.pending()
                    repl.live_input = True
                    self.assertTrue(repl._deliver_waiting())
                    self.assertEqual(repl.conversation, before)
                    self.assertEqual(repl._draft.text, "too long")
                    self.assertEqual(repl.log.inbox.receipts.instructions, prior)
                    path = repl.log.path
                    for _ in range(2):
                        repl._close_session()
                        summaries = list_sessions(path.parent, repl.settings.started)
                        summary, = [item for item in summaries if item.path == path]
                        self.assertEqual(summary.inputs, 1)
                        saved = restore(path, repl.settings.started)
                        self.assertEqual(saved.conversation, before)
                        self.assertEqual(saved.receipts.instructions, prior)
                        self.assertIn(entry.id, saved.receipts.delivered)
                        self.assertEqual(saved.draft.text, "too long")
                        self.assertEqual(saved.tokens, 14)  # First answer and the billed handoff.
                        repl._open_session(saved)
                        self.assertFalse(repl.log.inbox.pending())
                finally:
                    repl._close_session()

    def test_pending_mail_never_keeps_a_refused_input_out_of_the_editor(self):
        class Overflow(ModelSession):
            def prepare(self, conversation, *, allow_tools):
                def send(mark, show):
                    if conversation.task.startswith("Write a handoff"):
                        return answer("Keep the first answer.")
                    if any(isinstance(item, UserMessage) and item.text == "too long" for item in conversation.messages):
                        raise ContextWindowError("full")
                    return answer("first")

                return PreparedTurn(32, None, send)

        for kind in ("direct", "queue"):
            with self.subTest(kind=kind):
                repl = self.repl(Overflow(), lambda text: text)
                repl._open_session()
                try:
                    repl.send("existing task")
                    before = repl.conversation
                    repl.log.inbox.enqueue("mail", "status from a finished child", sender="b" * 32)
                    if kind == "direct":
                        repl.send("too long")
                    else:
                        repl.log.inbox.enqueue("queue", "too long")
                        repl.live_input = True
                        self.assertTrue(repl._deliver_waiting())
                    self.assertEqual(getattr(repl._draft, "text", None), "too long")
                    self.assertEqual(repl.conversation, before)
                    self.assertEqual([row.text for row in repl.log.inbox.pending()], ["status from a finished child"])
                    path = repl.log.path
                    repl._close_session()
                    saved = restore(path, repl.settings.started)
                    self.assertEqual((saved.conversation, saved.draft.text), (before, "too long"))
                finally:
                    repl._close_session()

    def test_context_failure_never_returns_agent_mail_as_a_user_draft(self):
        repl = self.repl(Endpoint(ContextWindowError("full"), preflight=True))
        repl._open_session()
        try:
            repl.live_input = True
            repl.log.inbox.enqueue("mail", "other agent", sender="b" * 32)
            self.assertTrue(repl._deliver_waiting())
            self.assertIsNone(repl._draft)
            saved = restore(repl.log.path, repl.settings.started)
            self.assertIsNone(saved.draft)
            self.assertEqual(saved.receipts.wakes, 1)
        finally:
            repl._close_session()

    def test_rejected_tool_part_is_replaced_and_durable_before_retry(self):
        calls = (ToolCall("p", "preview", {}), ToolCall("s", "sibling", {}))
        preview = Mock(return_value=(TextBlock("preview"), IMAGE, ImageBlock(b"second", "image/jpeg")))
        sibling = Mock(return_value="sibling text")
        registry = ToolRegistry((Tool(ToolDefinition("preview", "preview", {"type": "object"}), preview),
                                 Tool(ToolDefinition("sibling", "sibling", {"type": "object"}), sibling)))
        model = Endpoint(answer("", calls), denied(2, 1, "p"), answer("OK"), answer("Next answer"))
        repl = self.repl(model, lambda text: text, registry)
        repl._open_session()
        try:
            repl.send("preview both")
            rows = events_of(repl.log.path)
            marker, = [row for row in rows if row["event"] == "tool.result_replaced"]
            old = rows[marker["data"]["tool_sequence"] - 1]
            self.assertEqual((old["event"], old["data"]["call_id"]), ("tool.finished", "p"))
            self.assertEqual(model.requests[1].messages[:-1], model.requests[2].messages[:-1])
            before, after = model.requests[1].messages[-1], model.requests[2].messages[-1]
            self.assertEqual(before.results[1], after.results[1])
            self.assertTrue(after.results[0].is_error)
            self.assertIn("Attachment omitted", after.results[0].text)
            self.assertEqual(after.results[0].content_blocks[-1], before.results[0].content_blocks[-1])
            preview.assert_called_once()
            sibling.assert_called_once()
            path = repl.log.path
            self.assertEqual(restore(path, repl.settings.started).conversation, repl.conversation)
            original_conversation, original_tokens = repl.conversation, repl.tokens
            repl.send("Next input")
            self.assertEqual(repl.answer, "Next answer")
            self.assertEqual(model.requests[-1].messages[2], after)
            preview.assert_called_once()
        finally:
            repl._close_session()
        # A newer writer may append metadata to a replacement record.
        marker["data"]["result"]["future_field"] = {"metadata": True}
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertEqual(restore(path, repl.settings.started).conversation, original_conversation)
        # The final model reply used seven tokens after the durable replacement.
        # An interrupt before reply.finished recovers the batch but counts both requests.
        cutoff = next(row["sequence"] for row in reversed(rows) if row["event"] == "model.finished")
        path.write_text("".join(json.dumps(row) + "\n" for row in rows[:cutoff]))
        interrupted = restore(path, repl.settings.started)
        self.assertEqual((interrupted.conversation, interrupted.tokens), (model.requests[2], original_tokens))
        with EventLog.reopen(path, interrupted.session_id, interrupted.sequence, interrupted.read_size,
                             version=interrupted.version) as log:
            log.append("session.resumed", after_sequence=interrupted.sequence)
        self.assertEqual(restore(path, repl.settings.started).tokens, original_tokens)
        # Simulate the worker disappearing immediately after the durable replacement.
        path.write_text("".join(json.dumps(row) + "\n" for row in rows[:marker["sequence"]]))
        recovered = restore(path, repl.settings.started)
        self.assertEqual(recovered.conversation, model.requests[2])
        self.assertEqual((recovered.tokens, recovered.last_turn, len(recovered.exchanges)), (7, 2, 1))

    def test_tool_normalization_sees_prior_results_in_their_committed_order(self):
        calls = tuple(ToolCall(str(i), "preview", {}) for i in range(2))
        registry = ToolRegistry((Tool(ToolDefinition("preview", "preview", {"type": "object"}), lambda _: (IMAGE,)),))
        model = Endpoint(answer("", calls), answer())

        def normalize(result, conversation, earlier):
            self.assertEqual(conversation.messages[-1].calls, calls)
            if not earlier:
                return result
            self.assertEqual(earlier, (ToolResult.from_blocks("0", (IMAGE,)),))
            return omit_unhandled_tool_media(result)

        model.normalize_tool_result_in_window = Mock(side_effect=normalize)
        repl = self.repl(model, lambda text: text, registry)
        repl._open_session()
        try:
            repl.send("both images")
            batch = model.requests[-1].messages[-1]
            logged = [row["data"] for row in events_of(repl.log.path) if row["event"] == "tool.finished"]
            self.assertEqual([row["call_id"] for row in logged], ["0", "1"])
            self.assertIn("content_blocks", logged[0])
            self.assertNotIn("content_blocks", logged[1])
            self.assertEqual((logged[1]["text"], logged[1]["is_error"]), (batch.results[1].text, True))
            self.assertEqual(restore(repl.log.path, repl.settings.started).conversation, repl.conversation)
        finally:
            repl._close_session()

    def test_refusals_on_the_final_continuation_only_retry_strictly_smaller_batches(self):
        for preflight in (True, False):
            with self.subTest(preflight=preflight):
                call = ToolCall("p", "preview", {})
                preview = Mock(return_value=(IMAGE, ImageBlock(b"second", "image/jpeg")))
                registry = ToolRegistry((Tool(ToolDefinition("preview", "preview", {"type": "object"}), preview),))
                model = Endpoint(answer("", (call,)), denied(2, 0, "p"), denied(2, 1, "p"), answer(), preflight=preflight)
                repl = self.repl(model, lambda text: text, registry, max_turns=2)
                repl._open_session()
                try:
                    if preflight:
                        with patch("wippen.core.context.ContextMeter.estimate", return_value=repl.settings.limits.window_tokens):
                            repl.send("preview")
                    else:
                        repl.send("preview")
                    self.assertEqual(model.tool_policies, [True, False, False, False])
                    preview.assert_called_once()
                    rows = events_of(repl.log.path)
                    self.assertEqual([row["data"]["turn"] for row in rows if row["event"] == "turn.started"], [1, 2, 3, 4])
                    self.assertEqual(sum(row["event"] == "model.finished" for row in rows), 2 if preflight else 4)
                    edits = [row["data"] for row in rows if row["event"] == "tool.result_replaced"]
                    self.assertEqual(len(edits), 2)
                    self.assertEqual(edits[0]["tool_sequence"], edits[1]["tool_sequence"])
                    self.assertFalse(model.requests[-1].messages[-1].results[0].content_blocks)
                    self.assertEqual(rows[-1]["data"]["stop_reason"], "max_turns")
                    restored = restore(repl.log.path, repl.settings.started)
                    self.assertEqual(restored.conversation, repl.conversation)
                    self.assertEqual(restored.tokens, 14)
                finally:
                    repl._close_session()

    def test_abandoned_input_stays_out_after_reopen_and_another_exchange(self):
        model = Endpoint(denied())
        repl = self.repl(model)
        repl._open_session()
        try:
            repl.send("image")
            path = repl.log.path
            rows = events_of(path)
        finally:
            repl._close_session()
        # Failure was recorded, but the writer stopped before the withdrawal marker.
        path.write_text("".join(json.dumps(row) + "\n" for row in rows[:-1]))
        recovered = restore(path, repl.settings.started)
        self.assertIsNone(recovered.conversation)
        with EventLog.reopen(path, recovered.session_id, recovered.sequence, recovered.read_size) as log:
            log.append("session.resumed", after_sequence=recovered.sequence)
            log.append("user.message", text="new text")
            log.append("reply.finished", answer=None, tokens=0, stop_reason="max_turns")
        again = restore(path, repl.settings.started)
        self.assertEqual(again.conversation, Conversation.start("new text"))
        self.assertEqual(again.exchanges, (("new text", ""),))

    def test_reopening_withdrawn_media_preserves_log_version_and_accumulated_cost(self):
        first = self.repl(Endpoint(denied()))
        first._open_session()
        try:
            first.send("image")
            path = first.log.path
            initial_cost = first.log.cost
            self.assertEqual(initial_cost.unpriced_calls, 1)
        finally:
            first._close_session()
        recovered = restore(path, first.settings.started)
        self.assertIsNone(recovered.conversation)
        self.assertEqual(recovered.cost, initial_cost)

        model = Endpoint(answer())
        second = self.repl(model, lambda text: text)
        second._open_session(recovered)
        try:
            self.assertEqual(second.log.cost, initial_cost)
            self.assertEqual(second.log.version, 2)
            second.send("new text")
            self.assertEqual(model.requests[0], Conversation.start("new text"))
            self.assertEqual(second.log.cost.unpriced_calls, 2)
            self.assertEqual(restore(path, second.settings.started).cost, second.log.cost)
        finally:
            second._close_session()

    def test_generic_chat_tool_fallback_is_identical_in_the_log_and_next_request(self):
        call = ToolCall("p", "preview", {})
        model = Endpoint(answer("", (call,)), answer())
        model.input_capabilities = None
        registry = ToolRegistry((Tool(ToolDefinition("preview", "preview", {"type": "object"}),
                                      lambda _: (TextBlock("preview"), IMAGE)),))
        repl = self.repl(model, lambda text: text, registry)
        repl._open_session()
        try:
            repl.send("get preview")
            result = model.requests[1].messages[-1].results[0]
            records = events_of(repl.log.path)
            logged, = [row["data"] for row in records if row["event"] == "tool.finished"]
            self.assertEqual((logged["call_id"], logged["text"], logged["is_error"]),
                             (result.call_id, result.text, True))
            self.assertTrue(all(row["version"] == 1 for row in records))
            self.assertFalse(repl.log.path.with_suffix(".attachments").exists())
        finally:
            repl._close_session()

    def test_tool_image_budget_and_corrupt_exif_still_commit_paired_results(self):
        pixels = random.Random(0).randbytes(256 * 256 * 3)
        stream = io.BytesIO()
        with Image.frombytes("RGB", (256, 256), pixels) as picture:
            picture.save(stream, format="PNG")
        image = ImageBlock(stream.getvalue(), "image/png")
        cases = (("remaining image payload", None), ("invalid EXIF", struct.error), ("invalid EXIF", TypeError))
        for reason, exif_error in cases:
            with self.subTest(exif_error=exif_error):
                tool = Mock(return_value=(TextBlock("preview"), image))
                registry = ToolRegistry((Tool(ToolDefinition("preview", "preview", {"type": "object"}), tool),))
                model = Endpoint(answer("", (ToolCall("p", "preview", {}),)), answer())
                model.input_capabilities = replace(INLINE_INPUTS, image_request_bytes=1000)
                repl = self.repl(model, lambda text: text, registry)
                repl._open_session()
                try:
                    if exif_error is None:
                        repl.send("Preview")
                    else:
                        with patch("PIL.ImageOps.exif_transpose", side_effect=exif_error):
                            repl.send("Preview")
                    tool.assert_called_once()
                    result, = model.requests[1].messages[-1].results
                    logged, = [row["data"] for row in events_of(repl.log.path) if row["event"] == "tool.finished"]
                    self.assertEqual((logged["call_id"], logged["text"], logged["is_error"]), ("p", result.text, True))
                    self.assertTrue(result.is_error)
                    self.assertIn(reason, result.text)
                    self.assertFalse(any(isinstance(part, ImageBlock) for part in result.content_blocks))
                finally:
                    repl._close_session()

    def test_unattributed_refusal_only_suggests_handoff_if_it_would_drop_the_image(self):
        registry = ToolRegistry((Tool(ToolDefinition("preview", "preview", {"type": "object"}),
                                      lambda _: (TextBlock("preview"), IMAGE)),))
        for retained in (False, True):
            with self.subTest(retained=retained):
                refusal = ModelError("Provider rejected the request (HTTP 400).").rejected_http()
                first = answer("", (ToolCall("p", "preview", {}),)) if retained else answer()
                model = Endpoint(first, refusal, answer())
                repl = self.repl(model, lambda text: text if retained or text == "Again" else MIXED, registry)
                repl._open_session()
                try:
                    repl.send("Preview")
                    if not retained:
                        repl.send("Again")
                    terminal = repl.display.output.stdout.getvalue()
                    self.assertIn("/new to", terminal)
                    # A retained image is replaced only if the new window is
                    # over budget, which the hint cannot know before the summary.
                    self.assertEqual("Try /compact" in terminal, not retained)
                finally:
                    repl._close_session()

    def test_one_shot_old_image_rejection_has_no_interactive_commands(self):
        call = ToolCall("p", "read_file", {"path": "scores.csv"})
        model = Endpoint(answer("", (call,)), denied())
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "offline"}, clear=True),
            patch.object(cli, "load_dotenv"), patch.object(cli, "expand_references", return_value=MIXED),
            patch("wippen.providers.openai_responses.ResponsesSession", return_value=model),
            redirect_stdout(io.StringIO()), redirect_stderr(stderr),
        ):
            status = cli_main(["--provider", "openai", "--workdir", str(self.root / "work"),
                               "--log-dir", str(self.root / "logs"), "Preview"])
        self.assertEqual(status, 1)
        self.assertIn("Unsupported image", stderr.getvalue())
        self.assertNotIn("/new", stderr.getvalue())
        self.assertNotIn("/compact", stderr.getvalue())

    def test_manual_compaction_refusal_suggests_a_fresh_session_once(self):
        repl = self.repl(Endpoint(answer(), answer(), ContextWindowError("The handoff request exceeds the context limit.")))
        repl._open_session()
        try:
            repl.send("Preview")
            repl.compact()
            terminal = repl.display.output.stdout.getvalue()
            self.assertIn("The handoff request exceeds the context limit.", terminal)
            self.assertIn("Use /new", terminal)
            self.assertNotIn("/compact", terminal)
        finally:
            repl._close_session()

    def test_adapter_without_media_contract_rejects_input_and_logs_omitted_tool_parts(self):
        with self.assertRaisesRegex(ModelError, "does not accept attachments"):
            validate_user_media(MIXED, ModelSession(), Conversation.start(MIXED))
        result = ToolResult.from_blocks("call", (IMAGE, TextBlock("read"), PdfBlock(b"%PDF")))
        normalized = omit_unhandled_tool_media(result)
        self.assertTrue(normalized.is_error)
        self.assertFalse(normalized.content_blocks)
        self.assertEqual(normalized.text.count("Attachment omitted"), 2)
        self.assertIn("read", normalized.text)

    def test_extraction_only_pdf_is_rejected_before_submission(self):
        user = UserMessage.from_blocks((TextBlock("Read: "), PdfBlock(b"%PDF")))
        kimi = SessionMedia(CHAT_PRESETS["kimi"].input_capabilities("kimi-k3"))
        with self.assertRaisesRegex(ModelError, "model with native PDF support"):
            validate_user_media(user, kimi, Conversation.start(user))

    def test_interrupt_with_unrecoverable_batch_closes_session(self):
        repl = self.repl(Endpoint(), lambda text: text)

        def interrupt(*args, **kwargs):
            repl._has_replacement = True
            raise KeyboardInterrupt

        with (patch.object(repl._prompt, "prompt", side_effect=["run"]),
              patch("wippen.repl.session.run", side_effect=interrupt),
              patch("wippen.repl.session.restore", side_effect=ResumeError("corrupt replacement")),
              patch.object(repl.display, "error") as error):
            self.assertEqual(repl.run(), 1)
        self.assertIn("corrupt replacement", error.call_args.args[0])
        self.assertIsNone(repl._log)
