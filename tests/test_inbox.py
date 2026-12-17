"""Exercise durable queue state without a live provider."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from unittest import TestCase
from unittest.mock import patch

from test_repl import ScriptedSession, calling, events_of, workspace
from test_resume import STARTED
from wippen.core.context import ContextLimits, ContextPolicy, PreparedTurn
from wippen.core.events import EventLog
from wippen.core.inbox import InboxError, Inbox, MAX_PENDING, Receipts, rendered
from wippen.core.loop import ModelSession, run
from wippen.core.messages import (
    AssistantMessage, ContextWindowError, Conversation, ModelReply, ToolCall, ToolMessage, UserMessage, message_record,
)
from wippen.core.sessions import ResumeError, list_sessions, restore
from wippen.core.tool_registry import Tool, ToolDefinition, ToolRegistry


def answer(text="done"):
    return ModelReply(AssistantMessage(text), "end_turn", "end_turn", {}, 3)


class Replies(ModelSession):
    """Answer each request from its window, so compaction requests need no script."""

    def __init__(self, reply):
        self.reply = reply
        self.seen = []

    def prepare(self, conversation, *, allow_tools):
        self.seen.append(conversation)
        outcome = self.reply(conversation)

        def send(*_):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return PreparedTurn(100, None, send)


class InboxTests(TestCase):
    def setUp(self):
        directory, self.root = workspace()
        self.addCleanup(directory.cleanup)
        self.log = self.enterContext(EventLog(self.root / "logs"))
        self.log.append("session.started", task=None, interactive=True, **STARTED)
        self.box = self.log.inbox

    def test_concurrent_producers_caps_duplicate_and_failed_replace(self):
        def enqueue(i):
            return self.box.enqueue("queue", str(i))

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sorted(pool.map(enqueue, range(8))), list(range(1, 9)))
        first = self.box.pending()[0]
        self.assertEqual(self.box.enqueue("queue", first.text, identifier=first.id), 1)
        with patch("wippen.core.inbox.os.replace", side_effect=OSError("full")), self.assertRaises(InboxError):
            enqueue(9)
        self.assertEqual(len(self.box.pending()), 8)
        self.box.discard(1)
        self.assertEqual(enqueue(10), 9)
        with self.assertRaises(InboxError):
            self.box.enqueue("queue", "£" * 4097)
        with patch("wippen.core.inbox.MAX_PENDING", 8), self.assertRaises(InboxError):
            enqueue(11)
        self.assertEqual(MAX_PENDING, 64)
        self.box.enqueue("completion", "done", sender="a" * 32)

    def test_agent_mail_and_user_input_have_separate_capacity(self):
        self.log.append("user.message", turn=1, text="work")
        with patch("wippen.core.inbox.MAX_PENDING", 2):
            for i in range(2):
                self.box.enqueue("mail", f"chatter {i}", sender="c" * 32)
            with self.assertRaisesRegex(InboxError, "full"):
                self.box.enqueue("mail", "one more", sender="c" * 32)
            self.box.enqueue("steer", "stop editing B")
            self.box.enqueue("queue", "next task")
            with self.assertRaisesRegex(InboxError, "full"):
                self.box.enqueue("queue", "one more")
            self.box.enqueue("completion", "done", sender="a" * 32)
        self.assertEqual([row.kind for row in self.box.pending()], ["mail", "mail", "steer", "queue", "completion"])

    def test_corrupt_active_file_is_preserved(self):
        self.box.enqueue("queue", "keep")
        with self.box.path.open("ab") as file:
            file.write(b"broken\n")
        with self.assertRaises(InboxError):
            self.box.enqueue("steer", "second")
        self.assertTrue(self.box.path.read_bytes().endswith(b"broken\n"))

    def test_discard_releases_the_producer_lock_before_journal_callbacks(self):
        self.box.enqueue("completion", "done", sender="a" * 32)
        notice, = self.box.pending()
        with ThreadPoolExecutor(1) as pool:
            def listener(event, data):
                if event == "inbox.discarded":
                    self.assertEqual(pool.submit(self.box.enqueue, "queue", "Next").result(2), 2)
                    self.assertEqual([row.text for row in self.box.pending()], ["Next"])
            with patch.object(self.log, "_listeners", (listener,)):
                self.box.discard(notice.sequence)
        reopened = Inbox(self.log, restore(self.log.path, STARTED).receipts)
        self.assertEqual([row.text for row in reopened.pending()], ["Next"])

    def test_delivered_input_records_its_draft_fields(self):
        self.box.enqueue("queue", "next")
        self.box.commit(self.box.pending(), turn=1, new_input=True)
        data = events_of(self.log.path)[-1]["data"]
        self.assertEqual((data["typed"], data["draft_attachment_count"]), ("next", 0))

    def test_uncertain_discard_retires_the_writer(self):
        self.box.enqueue("completion", "done", sender="a" * 32)
        with patch("wippen.core.events.os.fsync", side_effect=OSError("sync")):
            with self.assertRaisesRegex(OSError, "sync"):
                self.box.discard(1)
        self.assertTrue(self.log.write_failed)
        self.assertFalse(Inbox(self.log, restore(self.log.path, STARTED).receipts).pending())

    def test_uncertain_publication_retry_finds_a_receipt_after_pruning(self):
        with patch.object(self.box, "_sync_directory", side_effect=OSError("sync")):
            with self.assertRaisesRegex(InboxError, "visible"):
                self.box.enqueue("queue", "once", identifier="a" * 32)
        self.box.commit(self.box.pending(), turn=1, new_input=True)
        self.box.enqueue("queue", "later")
        reopened = Inbox(self.log, restore(self.log.path, STARTED).receipts)
        self.assertEqual(reopened.enqueue("queue", "once", identifier="a" * 32), 1)
        self.assertEqual([row.text for row in reopened.pending()], ["later"])

    def test_legacy_pending_steer_is_never_guessed_to_belong_to_another_task(self):
        self.box.enqueue("steer", "Earlier task")
        header, row = self.box.path.read_text(encoding="utf-8").splitlines()
        legacy = json.loads(row)
        del legacy["target"]
        self.box.path.write_text(f"{header}\n{json.dumps(legacy)}\n", encoding="utf-8")
        self.assertIsNone(self.box.pending()[0].target)
        self.log.append("user.message", turn=1, text="Fresh task")
        self.assertFalse(self.box.select(idle=True, byte_limit=500))
        self.assertFalse(self.box.select(idle=False, byte_limit=500))
        with self.assertRaisesRegex(InboxError, "different task"):
            self.box.commit(self.box.pending(), turn=2)
        self.assertEqual(len(self.box.pending()), 1)

    def test_interrupted_delivery_and_replay_after_commit_before_cleanup(self):
        self.box.enqueue("queue", "next")
        self.box.enqueue("steer", "correction")
        queued, steer = self.box.pending()
        self.assertEqual(self.box.select(idle=False, byte_limit=90), [steer])
        self.assertEqual(self.box.select(idle=True, byte_limit=90), [queued])
        with self.assertRaises(InboxError):
            self.box.select(idle=False, byte_limit=1)
        self.assertEqual(Inbox(self.log).pending(), [queued, steer])
        self.box.commit([queued], turn=1, new_input=True)
        saved = restore(self.log.path, STARTED)
        self.assertEqual(saved.conversation.messages, (UserMessage("next"),))
        reopened = Inbox(self.log, saved.receipts)
        self.assertEqual(reopened.pending(), [steer])
        self.assertEqual(reopened.enqueue("queue", "next", identifier=queued.id), 1)
        self.assertEqual(reopened.enqueue("queue", "another"), 3)
        self.assertEqual(saved.version, 8)

    def test_steering_after_paired_results_with_untrusted_mail(self):
        def read(args):
            self.box.enqueue("queue", "after this answer")
            self.box.enqueue("steer", "only report findings")
            self.box.enqueue("mail", "child data", sender="a" * 32, untrusted=True)
            return "result"

        model = ScriptedSession(calling("a"), ModelReply(AssistantMessage("done"), "end_turn", "end_turn", {}, 1))
        self.log.append("user.message", turn=1, text="start")
        result = run(model, self.log, self.root, conversation=Conversation.start("start"), input_sequence=2,
                     context_limits=ContextLimits(10000), max_turns=4, token_budget=None, on_text=lambda _: None,
                     registry=ToolRegistry((Tool(ToolDefinition("read_file", "read", {"type": "object"}), read),)))
        self.assertIsInstance(model.seen[1].messages[-2], ToolMessage)
        self.assertIn("only report findings", model.seen[1].messages[-1].text)
        self.assertIn("child data", model.seen[1].messages[-1].text)
        self.assertEqual([item.kind for item in self.box.pending()], ["queue"])
        records = events_of(self.log.path)
        seq = next(r["sequence"] for r in records if r["event"] == "inbox.delivered")
        interrupted = restore(self.log.path, STARTED, through_sequence=seq)
        self.assertTrue(interrupted.untrusted)
        self.assertEqual(interrupted.conversation, model.seen[1])
        self.log.append("reply.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens)
        self.assertEqual(restore(self.log.path, STARTED).conversation, result.conversation)

    def test_session_list_keeps_delivered_inputs_across_interruption(self):
        for kind in ("queue", "steer", "pending"):
            with self.subTest(kind=kind):
                directory = self.root / kind
                with EventLog(directory) as log:
                    log.append("session.started", task=None, interactive=True, **STARTED)
                    log.append("user.message", turn=1, text="first")
                    if kind != "steer":
                        log.append("reply.finished", tokens=0, stop_reason="end_turn", answer="ok")
                    if kind != "pending":
                        log.inbox.enqueue(kind, "second")
                        log.inbox.commit(log.inbox.pending(), turn=2, new_input=kind == "queue")
                    log.inbox.enqueue("queue", "still pending")
                for _ in range(2):
                    saved = restore(log.path, STARTED)
                    summary, = list_sessions(directory, STARTED)
                    self.assertEqual(summary.inputs, 2 if kind == "queue" else 1)
                    self.assertEqual(summary.inputs, len(saved.exchanges))
                    self.assertEqual(summary.title, "first")
                    with EventLog.reopen(log.path, saved.session_id, saved.sequence, saved.read_size,
                                         version=saved.version) as writer:
                        writer.append("session.resumed", after_sequence=saved.sequence)

    def test_queue_owns_subsequent_wakes_and_replay(self):
        for turn, kind in enumerate(("queue", "completion"), 1):
            if kind == "queue":
                self.box.enqueue(kind, "Deferred requirement")
            else:
                self.box.enqueue(kind, "Job finished", sender="b" * 32)
            self.box.commit(self.box.pending(), new_input=True, turn=turn)
            self.log.append("reply.finished", tokens=0, stop_reason="end_turn", answer="ok")
            self.assertEqual(self.box.receipts.instructions.original, "Deferred requirement")
            self.assertEqual(restore(self.log.path, STARTED).receipts.instructions.original, "Deferred requirement")

    def test_a_custom_command_owns_its_expanded_template(self):
        # The log's typed text is only the command name, so a review would
        # otherwise never see what the template asks for.
        template = "Audit src. Check the timeout.\nAlso check the cold start."
        reference = "\n\nReferenced file \"notes.md\":\nUnrelated"
        for turn, (typed, text, expected) in enumerate((
            (" /audit src ", template, template),
            (" Fix @notes.md ", "Fix @notes.md" + reference, " Fix @notes.md "),
            (None, "Legacy text", "Legacy text"),
        ), 1):
            self.log.append("user.message", turn=turn, text=text, **({"typed": typed} if typed else {}))
            self.log.append("reply.finished", tokens=0, stop_reason="end_turn", answer="ok")
            self.assertEqual(self.box.receipts.instructions.original, expected)
            self.assertEqual(restore(self.log.path, STARTED).receipts.instructions.original, expected)

    def test_auto_wake_cap_survives_restart_and_user_resets_it(self):
        for i in range(2):
            self.box.enqueue("completion", "done", sender="b" * 32)
            self.box.commit(self.box.pending(), new_input=True, turn=i + 1)
            self.log.append("reply.finished", tokens=0, stop_reason="end_turn", answer="ok")
        self.box.enqueue("mail", "waiting", sender="a" * 32)
        saved = restore(self.log.path, STARTED)
        self.assertEqual(Inbox(self.log, saved.receipts).select(idle=True, byte_limit=1000), [])
        self.box.enqueue("queue", "user first")
        self.box.commit(self.box.select(idle=True, byte_limit=1000), turn=3, new_input=True)
        self.assertEqual(self.box.receipts.wakes, 0)

    def test_only_a_session_that_uses_messaging_pauses_on_a_cancelled_reply(self):
        def cancel(turn):
            self.log.append("user.message", turn=turn, text="Work")
            self.log.append("reply.finished", answer=None, tokens=None, stop_reason="cancelled")
            saved = restore(self.log.path, STARTED)
            self.assertEqual(saved.receipts.paused, self.box.receipts.paused)
            return saved

        older = cancel(1)
        self.assertEqual((older.version, older.receipts.paused), (1, False))
        # Tab during the run stages the input in the spool only.
        self.box.enqueue("queue", "Queued during the run")
        staged = cancel(2)
        self.assertEqual([row["event"] for row in events_of(self.log.path)][-2:], ["inbox.paused", "reply.finished"])
        self.assertEqual((staged.version, staged.receipts.paused), (8, True))
        self.log.append("inbox.resumed")
        before = self.log.sequence
        journaled = cancel(3)
        self.assertEqual(self.log.sequence, before + 2)
        self.assertTrue(journaled.receipts.paused)

    def run_input(self, model, text, **options):
        self.log.append("user.message", turn=1, text=text)
        return run(model, self.log, self.root, conversation=Conversation.start(text), input_sequence=self.log.sequence,
                   context_limits=ContextLimits(100_000), max_turns=3, token_budget=None, on_text=lambda _: None,
                   **{"registry": ToolRegistry(()), **options})

    def test_mail_pending_at_submission_leaves_a_refused_input_withdrawable(self):
        self.box.enqueue("completion", "child finished", sender="b" * 32)
        result = self.run_input(Replies(lambda _: ContextWindowError("prompt is too long")), "big paste")
        self.assertEqual((result.stop_reason, result.input_withdrawn), ("context_limit", True))
        self.assertEqual([row.kind for row in self.box.pending()], ["completion"])
        self.assertNotIn("inbox.delivered", [row["event"] for row in events_of(self.log.path)])

    def test_compaction_keeps_the_new_input_protected_while_mail_waits(self):
        request = "Rename every widget to gadget. " + "x" * 200
        self.log.append("user.message", turn=1, text="old " * 100)
        self.log.append("turn.started", turn=1, allow_tools=True)
        self.log.append("model.finished", turn=1, attempt=1, message=message_record(AssistantMessage("a " * 100)),
                        tokens=1, stop_reason="end_turn", normalized_stop_reason="end_turn", usage={})
        self.log.append("reply.finished", answer="a " * 100, stop_reason="end_turn", tokens=1)
        conversation = restore(self.log.path, STARTED).conversation.append(UserMessage(request))
        self.box.enqueue("completion", "child finished", sender="b" * 32)
        self.log.append("user.message", turn=2, text=request)
        model = Replies(lambda _: answer("summary or answer"))
        result = run(model, self.log, self.root, conversation=conversation, first_turn=2, input_sequence=self.log.sequence,
                     context_limits=ContextLimits(100_000), max_turns=3, token_budget=None, on_text=lambda _: None,
                     context_policy=ContextPolicy(compact_at=50), registry=ToolRegistry(()))
        self.assertIn("context.compacted", [row["event"] for row in events_of(self.log.path)])
        self.assertEqual(model.seen[-1].messages[-1], UserMessage(request))
        self.assertFalse(any("child finished" in getattr(item, "text", "") for item in model.seen[-1].messages))
        self.assertEqual([row.kind for row in self.box.pending()], ["completion"])
        self.log.append("reply.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens)
        self.assertEqual(restore(self.log.path, STARTED).conversation, result.conversation)

    def test_mail_pending_at_submission_follows_the_first_paired_tool_batch(self):
        self.box.enqueue("mail", "child data", sender="b" * 32)
        model = ScriptedSession(calling("a"), answer())
        tool = Tool(ToolDefinition("read_file", "read", {"type": "object"}), lambda _: "result")
        result = self.run_input(model, "start", registry=ToolRegistry((tool,)))
        self.assertEqual(model.seen[0].messages, (UserMessage("start"),))
        self.assertIsInstance(model.seen[1].messages[-2], ToolMessage)
        self.assertIn("child data", model.seen[1].messages[-1].text)
        self.assertFalse(self.box.pending())
        self.log.append("reply.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens)
        self.assertEqual(restore(self.log.path, STARTED).conversation, result.conversation)


class InboxCheckTests(TestCase):
    """Each check here guards a record or spool that a correct writer never produces."""

    def setUp(self):
        directory, self.root = workspace()
        self.addCleanup(directory.cleanup)

    def log(self, name):
        log = self.enterContext(EventLog(self.root / name))
        log.append("session.started", task=None, interactive=True, **STARTED)
        log.append("user.message", turn=1, text="Work")
        return log

    def deliver(self, log, entry, **changes):
        data = dict(turn=2, text=rendered([entry]), inbox=[asdict(entry)], wake=False) | changes
        log.append("inbox.delivered", **data)

    def test_replay_rejects_delivery_text_or_provenance_unlike_its_entries(self):
        for case in ("text", "provenance"):
            with self.subTest(case=case):
                log = self.log(case)
                log.inbox.enqueue("mail", "data", sender="a" * 32)
                entry, = log.inbox.pending()
                if case == "text":
                    self.deliver(log, entry, text="Edited after delivery")
                else:
                    # A trusted reader would otherwise inherit an untrusted entry without its marker.
                    self.deliver(log, replace(entry, untrusted=True))
                with self.assertRaisesRegex(ResumeError, "delivery text or provenance"):
                    restore(log.path, STARTED)

    def test_replay_rejects_a_delivery_between_a_call_and_its_result_or_after_the_reply(self):
        for case in ("calls", "closed"):
            with self.subTest(case=case):
                log = self.log(case)
                if case == "calls":
                    call = ToolCall("c", "read_file", {"path": "a"})
                    log.append("turn.started", turn=1, allow_tools=True)
                    log.append("model.finished", turn=1, attempt=1, message=message_record(AssistantMessage("", (call,))),
                               tokens=1, stop_reason="tool_use", normalized_stop_reason="tool_use", usage={})
                else:
                    log.append("reply.finished", answer="Done", stop_reason="end_turn", tokens=1)
                log.inbox.enqueue("mail", "data", sender="a" * 32)
                self.deliver(log, log.inbox.pending()[0])
                with self.assertRaisesRegex(ResumeError, "outside an active request boundary"):
                    restore(log.path, STARTED)

    def test_rolled_back_input_never_makes_its_correction_eligible_again(self):
        log = self.log("rollback")
        first = log.sequence
        log.append("reply.finished", answer="Done", stop_reason="end_turn", tokens=1)
        log.append("user.message", turn=2, text="Second task")
        log.inbox.enqueue("steer", "Only for the second task")
        # The process stops before the second input's first reply, so replay rolls it back.
        saved = restore(log.path, STARTED)
        self.assertEqual(saved.receipts.instructions.task, first)
        reopened = Inbox(log, saved.receipts)
        self.assertEqual([row.text for row in reopened.pending()], ["Only for the second task"])
        self.assertFalse(reopened.select(idle=False, byte_limit=1000, steers_only=True))

    def test_receipts_require_new_messages_in_enqueue_order(self):
        log = self.log("receipts")
        for text in ("one", "two"):
            log.inbox.enqueue("mail", text, sender="a" * 32)
        one, two = log.inbox.pending()
        receipts = Receipts()
        for rows in ([], [two, one], [one, one]):
            with self.subTest(rows=[row.text for row in rows]), self.assertRaisesRegex(InboxError, "enqueue order"):
                receipts.record(rows, 5, new_input=False)
        receipts.record([one], 5, new_input=False)
        with self.assertRaisesRegex(InboxError, "Duplicate"):
            receipts.record([one, two], 6, new_input=False)
        self.assertEqual(receipts.delivered, {one.id: one.sequence})

    def test_spool_next_sequence_must_follow_every_row(self):
        log = self.log("spool")
        box = log.inbox
        box.enqueue("queue", "keep")
        header, row = box.path.read_text(encoding="utf-8").splitlines()
        for rows, next_sequence in (([row], 1), ([], 0), ([], "2")):
            with self.subTest(rows=len(rows), next=next_sequence):
                lines = [json.dumps({**json.loads(header), "next": next_sequence}), *rows]
                box.path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
                with self.assertRaisesRegex(InboxError, "Preserved for recovery"):
                    box.pending()

    def test_only_the_local_composer_can_submit_user_input(self):
        box = self.log("composer").inbox
        for kind in ("steer", "queue"):
            for options in ({"sender": "a" * 32}, {"untrusted": True}):
                with self.subTest(kind=kind, **options), self.assertRaisesRegex(InboxError, "local composer"):
                    box.enqueue(kind, "Do it", **options)
        self.assertFalse(box.pending())

    def test_session_list_rejects_a_repeated_withdrawal_like_replay(self):
        # The picker hides an open log, so finish writing before listing.
        with EventLog(self.root / "withdrawn") as log:
            log.append("session.started", task=None, interactive=True, **STARTED)
            log.append("user.message", turn=1, text="Work")
            log.append("reply.finished", answer="Done", stop_reason="end_turn", tokens=1)
            log.inbox.enqueue("queue", "too long")
            log.inbox.commit(log.inbox.pending(), turn=2, new_input=True)
            withdrawal = dict(answer=None, stop_reason="context_limit", tokens=0, input_disposition="withdrawn",
                              input_sequence=log.sequence)
            log.append("reply.finished", **withdrawal)
            log.append("reply.finished", **withdrawal)
        with self.assertRaisesRegex(ResumeError, "withdrawal"):
            restore(log.path, STARTED)
        self.assertEqual(list_sessions(log.path.parent, STARTED), [])
