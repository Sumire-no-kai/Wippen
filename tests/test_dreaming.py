"""Check consolidation selection and execution with a local fake model."""

import io
import json
import os
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import anthropic
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput

from catalog_fixture import _WINDOWS_RUNTIME, cli_main
from test_repl import MockAnthropic, sse
from wippen import cli
from wippen.core.context import PreparedTurn
from wippen.core.dreaming import (
    IDLE_SECONDS, MAX_PROPOSALS, OUTPUT_TOKENS, PROMPT, DreamRun, plan_dream, proposals_from, select_sources,
)
from wippen.core.events import EventLog
from wippen.core.loop import ModelSession
from wippen.core.memory_items import ITEM_LIMIT, PENDING_LIMIT, MemoryItemError, MemoryStore, project_key
from wippen.core.memory_privacy import redact_memory
from wippen.core.messages import AssistantMessage, ModelReply
from wippen.core.session_lifecycle import LifecycleError, archive, delete
from wippen.core.session_visibility import archive_marker, deletion_marker
from wippen.providers.pricing import estimate_request_cost, price_call
from wippen.repl.audit import audit_rows
from wippen.repl.session import Repl


class DreamTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.logs = self.root / "logs"
        self.store = MemoryStore(self.root / "config", ("fixture-private-key",), log_dir=self.logs)
        self.now = time()
        self.fields = {"provider": "fixture", "model": "fake", "workdir": str(self.root)}
        self.project = project_key(str(self.root))

    def add(self, *, age=IDLE_SECONDS + 1, marked=False, **fields):
        with EventLog(self.logs) as log:
            log.append("session.started", task="Verified setup uses small batches. API_KEY=fixture-private-key",
                       **(self.fields | fields))
            log.append("user.message", text="Only deploy after reading the validation report.")
            if marked:
                log.mark_untrusted("external", "mcp")
            log.append("session.finished", answer="Done.", stop_reason="end_turn", tokens=0)
        os.utime(log.path, (self.now - age,) * 2)
        return log.path

    def selection(self, scope="all"):
        return select_sources(self.logs, self.store, scope, self.project, now=self.now)

    def test_audit_reports_malformed_cost_as_unpriced(self):
        with EventLog(self.logs) as log:
            log.append("session.started", **self.fields)
            log.append("memory.dreamed", status="completed",
                       cost={"currency": "USD", "unpriced_calls": "invalid"})
        self.assertIn("1 unpriced", "\n".join(audit_rows(log.path, 10)))

    def test_excludes_open_temporary_archived_recent_child_and_untrusted(self):
        eligible = self.add()
        self.add(age=0)
        self.add(memory_temporary=True)
        self.add(parent_session_id="parent")
        self.add(memory_dream=True)
        self.add(marked=True)
        archived = self.add()
        archive_marker(archived).parent.mkdir()
        archive_marker(archived).touch()
        with EventLog(self.logs) as active:
            active.append("session.started", task="still open", **self.fields)
            os.utime(active.path, (self.now - IDLE_SECONDS - 1,) * 2)
            sources = self.selection()
        self.assertEqual([source.path for source in sources], [eligible])
        self.assertNotIn("fixture-private-key", sources[0].text)

    def test_a_crashed_session_with_a_torn_final_write_is_eligible(self):
        source = self.add()
        with source.open("ab") as stream:
            stream.write(b'{"version": 1, "session_id": "unterminated')
        os.utime(source, (self.now - IDLE_SECONDS - 1,) * 2)
        sources = self.selection()
        self.assertEqual([item.path for item in sources], [source])
        self.assertNotIn("unterminated", sources[0].text)

    def test_source_labels_early_typed_inputs_and_summaries_before_replies(self):
        with EventLog(self.logs) as log:
            log.append("session.started", task="Expanded first input", typed="First input", **self.fields)
            log.append("model.finished", message={"text": "First reply"})
            log.append("user.message", text="Expanded second input", typed="Second input")
            log.append("context.compacted", window={"checkpoint": None, "messages": [
                {"role": "user", "kind": "compaction_resume", "text": "Compaction summary"},
            ]})
            log.append("model.finished", message={"text": "Latest reply"})
        os.utime(log.path, (self.now - IDLE_SECONDS - 1,) * 2)
        source, = self.selection()
        self.assertEqual(source.text, "User inputs:\nFirst input\nSecond input\n"
                                      "Compaction summaries:\nCompaction summary\n"
                                      "Assistant replies:\nFirst reply\nLatest reply")

    def test_a_long_early_paste_keeps_the_newest_summary(self):
        with EventLog(self.logs) as log:
            log.append("session.started", typed="pasted log line\n" * 1_300, **self.fields)
            for summary in ("Older summary.", "Newest summary: the user prefers pytest -q."):
                log.append("model.finished", message={"text": "reply"})
                log.append("context.compacted", window={"checkpoint": None, "messages": [
                    {"role": "user", "kind": "compaction_resume", "text": summary},
                ]})
            log.append("model.finished", message={"text": "Latest reply"})
        os.utime(log.path, (self.now - IDLE_SECONDS - 1,) * 2)
        source, = self.selection()
        self.assertEqual(len(source.text), 20_000)
        self.assertTrue(source.text.startswith("User inputs:\npasted log line\n"))
        self.assertTrue(source.text.endswith("\nCompaction summaries:\nNewest summary: the user prefers pytest -q."))
        self.assertNotIn("Older summary.", source.text)

    def test_source_cap_applies_to_redacted_text_and_keeps_newest_reply_last(self):
        secret = "exact-fixture-secret-" * 25
        self.store = MemoryStore(self.root / "config", (secret,))
        with EventLog(self.logs) as log:
            log.append("session.started", typed=secret + " " + "α" * 19_900, **self.fields)
            log.append("model.finished", message={"text": "old reply " * 40})
            log.append("model.finished", message={"text": "newest reply"})
        os.utime(log.path, (self.now - IDLE_SECONDS - 1,) * 2)
        source, = self.selection()
        self.assertEqual(len(source.text), 20_000)
        self.assertTrue(source.text.startswith("User inputs:\n[credential removed] α"))
        self.assertTrue(source.text.endswith("newest reply"))
        plan = plan_dream((source,), lambda inputs, outputs: Decimal(inputs + outputs))
        self.assertGreater(plan.input_tokens, len((PROMPT + plan.task).encode("utf-8")))
        self.assertEqual(plan.cost, plan.input_tokens + plan.output_tokens)

    def test_logs_between_two_and_eight_mib_are_eligible(self):
        with EventLog(self.logs) as log:
            log.append("session.started", typed="Durable input.", **self.fields)
            log.append("fixture.padding", data="x" * (3 * 1024**2))
        os.utime(log.path, (self.now - IDLE_SECONDS - 1,) * 2)
        self.assertEqual([entry.path for entry in self.selection()], [log.path])
        with EventLog(self.logs) as large:
            large.append("session.started", typed="Oversize input.", **self.fields)
            large.append("fixture.padding", data="x" * (8 * 1024**2))
        os.utime(large.path, (self.now - IDLE_SECONDS - 1,) * 2)
        self.assertEqual([entry.path for entry in self.selection()], [log.path])

    @contextmanager
    def clock(self, *, per_reading=0.0, per_character=0.0):
        """Run discovery on a simulated clock, so timing does not depend on this machine.

        Each reading of the clock advances it by `per_reading` seconds, which
        stands for reading one record, and each redacted character by
        `per_character`.
        """
        from wippen.core import dreaming

        now = 0.0

        def monotonic():
            nonlocal now
            now += per_reading
            return now

        def redact(text, secrets):
            nonlocal now
            now += len(text) * per_character
            return redact_memory(text, secrets)

        with patch.object(dreaming, "monotonic", monotonic), patch.object(dreaming, "redact_memory", redact):
            yield

    def test_several_mib_of_conversation_are_read_within_the_budget(self):
        older = self.add(age=IDLE_SECONDS + 100)
        with EventLog(self.logs) as log:
            log.append("session.started", typed="First input.", **self.fields)
            for number in range(700):
                log.append("user.message", text=f"Input {number}.")
                log.append("model.finished", message={"text": f"Reply {number}. " + "detail " * 600})
        os.utime(log.path, (self.now - IDLE_SECONDS - 1,) * 2)
        self.assertGreater(log.path.stat().st_size, 3 * 1024**2)
        # Redaction ran at one to two million characters a second in review.
        with self.clock(per_character=1e-6):
            sources = self.selection()
        self.assertEqual([source.path for source in sources], [log.path, older])
        self.assertTrue(sources[0].text.startswith("User inputs:\nFirst input.\nInput 0."))
        self.assertTrue(sources[0].text.endswith("Reply 699. " + "detail " * 600))

    def test_a_slow_log_leaves_time_for_older_logs(self):
        older = self.add(age=IDLE_SECONDS + 100)
        with EventLog(self.logs) as log:
            log.append("session.started", typed="A long session.", **self.fields)
            for _ in range(2_000):
                log.append("session.resumed")
        os.utime(log.path, (self.now - IDLE_SECONDS - 1,) * 2)
        with self.clock(per_reading=0.001):
            self.assertEqual([source.path for source in self.selection()], [older])

    def test_budget_and_project_scope(self):
        other = self.root / "other"
        other.mkdir()
        self.add(workdir=str(other))
        self.add()
        sources = self.selection("project")
        self.assertEqual(len(sources), 1)
        self.assertEqual(len(self.selection()), 2)
        self.assertEqual(self.selection("off"), ())
        estimate = lambda inputs, outputs: Decimal(inputs + outputs) / Decimal(1_000_000)
        plan = plan_dream(sources, estimate)
        self.assertEqual(plan.cost, estimate(plan.input_tokens, plan.output_tokens))
        self.assertGreater(plan.input_tokens, len(plan.task.encode()))
        self.assertIsNone(plan_dream(sources, estimate, max_cost=Decimal(0)))
        self.assertIsNone(plan_dream(sources, estimate, token_budget=1))
        self.assertIsNone(plan_dream(sources, lambda *_: None))

    def test_directory_entries_without_file_identity_can_discover_sources(self):
        path = self.add()
        info = path.stat()
        directory_stat = SimpleNamespace(st_dev=0, st_ino=0, st_size=info.st_size,
                                         st_mtime=info.st_mtime, st_mtime_ns=info.st_mtime_ns,
                                         st_ctime_ns=info.st_ctime_ns)
        entry = SimpleNamespace(path=str(path), is_file=lambda **_: True, stat=lambda **_: directory_stat)

        @contextmanager
        def scan(_):
            yield [entry]

        with patch("wippen.core.dreaming.os.scandir", scan):
            self.assertEqual([source.path for source in self.selection()], [path])

    def test_background_deduplication_metering_and_reconsolidation_after_change(self):
        source = self.add()
        self.store.propose("Keep batches small.", "project", self.project, "existing", sequence=2)
        plan = plan_dream(self.selection(), lambda *_: Decimal(".01"))
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        answer = json.dumps([
            {"session_id": source.stem, "scope": "project", "text": "Keep batches small."},
            {"session_id": source.stem, "scope": "all", "text": "Use a validation report. Password=do-not-store"},
        ])

        class Fake(ModelSession):
            def prepare(self, conversation, *, allow_tools):
                self.task = conversation.latest_input()
                def respond(*_):
                    entered.set()
                    if not release.wait(3):
                        raise RuntimeError("Offline fixture was not released.")
                    return ModelReply(AssistantMessage(answer), "end_turn", "fixture", {"input_tokens": 15}, 20)
                return PreparedTurn(1_024, None, respond)

        model = Fake()

        @contextmanager
        def open_model(prompt, output):
            yield model

        run = DreamRun(plan, self.store, self.logs, self.fields, open_model, lambda *_args, **_kw: Decimal(".002"),
                       "project")
        run.start()
        self.assertTrue(entered.wait(3))
        self.assertEqual(run.status, "running")
        self.assertEqual(len(self.store.items("pending")), 1)
        release.set()
        run.worker.join(3)
        self.assertEqual(run.status, "completed")
        self.assertNotIn("fixture-private-key", model.task)
        pending = self.store.items("pending")
        self.assertEqual(len(pending), 2)
        extracted, = (item for item in pending if item.dream_id is not None)
        self.assertEqual((extracted.scope, extracted.session_id), ("project", source.stem))
        self.assertNotIn("do-not-store", extracted.text)
        self.assertIn("USD 0.002 known", "\n".join(audit_rows(run.log.path, 10)))
        self.assertEqual(self.selection(), ())
        records = source.read_bytes()
        old = json.loads(records.splitlines()[-1])
        next_row = old | {"sequence": old["sequence"] + 1, "event": "user.message", "data": {"text": "A new decision."}}
        with source.open("ab") as stream:
            stream.write(json.dumps(next_row).encode() + b"\n")
        os.utime(source, (self.now - IDLE_SECONDS - 1,) * 2)
        self.assertEqual([item.path for item in self.selection()], [source])

    def proposal(self, source, text="Use small batches."):
        answer = json.dumps([{"session_id": source.stem, "scope": "project", "text": text}])
        return ModelReply(AssistantMessage(answer), "end_turn", "fixture", {"input_tokens": 15}, 20)

    def test_lifecycle_operations_cannot_race_a_claimed_source(self):
        source = self.add()

        def respond(*_):
            with self.assertRaises(LifecycleError):
                archive(source)
            with self.assertRaises(LifecycleError):
                delete(source, self.store, (), frozenset())
            return self.proposal(source)

        run = self.dream_run(respond)
        run.run()
        self.assertEqual(run.status, "completed")
        self.assertEqual(len(self.store.items("pending")), 1)
        self.assertEqual(self.store.loaded(self.project, "all"), ())
        delete(source, self.store, (), frozenset())
        self.assertEqual(self.store.items("pending"), ())

    def test_changed_sources_while_the_model_runs_never_commit(self):
        for change in ("append", "archive", "delete"):
            with self.subTest(change=change):
                source = self.add()

                def respond(*_):
                    # External programs can ignore the advisory writer lock.
                    if change == "append":
                        with source.open("ab") as stream:
                            stream.write(b"new content")
                    elif change == "delete" and os.name != "nt":
                        source.unlink()
                    else:
                        # Windows denies unlink while a handle is open.
                        marker = archive_marker(source) if change == "archive" else deletion_marker(source)
                        marker.parent.mkdir(exist_ok=True)
                        marker.touch()
                    return self.proposal(source)

                self.dream_run(respond).run()
                self.assertNotIn(source.stem, self.store.revisions())
                self.assertEqual(self.store.items("pending", source=source.stem), ())
                self.assertEqual(self.store.loaded(self.project, "all"), ())

    def test_reopened_queue_checks_source_again_on_display_and_approval(self):
        for change in ("append", "archive", "delete"):
            with self.subTest(change=change):
                source = self.add()
                self.dream_run(lambda *_: self.proposal(source, text=change)).run()
                restarted = MemoryStore(self.root / "config", log_dir=self.logs)
                pending, = restarted.items("pending", source=source.stem)
                if change == "append":
                    with source.open("ab") as stream:
                        stream.write(b"new content")
                elif change == "archive":
                    archive(source)
                else:
                    source.unlink()
                with self.assertRaises(MemoryItemError):
                    restarted.change("approve", pending.id)
                unavailable = []
                self.assertEqual(restarted.items("pending", source=source.stem, unavailable=unavailable), ())
                self.assertEqual(unavailable, [pending.id])
                self.assertEqual(restarted.loaded(self.project, "all"), ())
                if change == "archive":
                    archive(source, restore=True)
                    self.assertEqual(restarted.items("pending", source=source.stem), (pending,))
                else:
                    restarted.change("reject", pending.id)

    def test_reconsolidation_does_not_revalidate_a_superseded_proposal(self):
        source = self.add()
        self.dream_run(lambda *_: self.proposal(source)).run()
        old, = self.store.items("pending")
        self.append(source, "session.resumed", {})
        self.assertEqual(self.selection(), ())  # bookkeeping only
        self.assertEqual(self.store.items("pending"), (old,))
        self.append(source, "user.message", {"text": "Use larger batches."})
        self.dream_run(lambda *_: self.proposal(source, "Use larger batches.")).run()
        fresh, = self.store.items("pending")
        self.assertEqual(fresh.text, "Use larger batches.")
        with self.assertRaises(MemoryItemError):
            self.store.change("approve", old.id)
        self.assertEqual(self.store.loaded(self.project, "all"), ())
        self.store.change("approve", fresh.id)
        archive(source)
        self.assertEqual([item.id for item in self.store.loaded(self.project, "all")], [fresh.id])

    def test_a_reply_received_after_close_is_still_committed(self):
        source = self.add()
        plan = plan_dream(self.selection(), lambda *_: Decimal(".01"))
        answer = json.dumps([{"session_id": source.stem, "scope": "project", "text": "Keep batches small."}])
        run = None

        class Fake(ModelSession):
            def prepare(self, conversation, *, allow_tools):
                def respond(*_):
                    # The REPL closes, as on quit or a settings relaunch,
                    # while the paid request is in flight.
                    run.close()
                    return ModelReply(AssistantMessage(answer), "end_turn", "fixture", {"input_tokens": 15}, 20)
                return PreparedTurn(1_024, None, respond)

        @contextmanager
        def open_model(prompt, output):
            yield Fake()

        run = DreamRun(plan, self.store, self.logs, self.fields, open_model, lambda *_args, **_kw: Decimal(".002"),
                       "project")
        run.start()
        run.worker.join(3)
        self.assertEqual(run.status, "completed")
        self.assertEqual([item.text for item in self.store.items("pending")], ["Keep batches small."])
        self.assertEqual(self.selection(), ())

    def test_abandon_keeps_cost_unknown_even_if_provider_replies_later(self):
        source = self.add()
        plan = plan_dream(self.selection(), lambda *_: Decimal(".01"))
        entered, release = Event(), Event()
        answer = json.dumps([{"session_id": source.stem, "scope": "project", "text": "Keep batches small."}])

        class Fake(ModelSession):
            def prepare(self, conversation, *, allow_tools):
                def respond(*_):
                    entered.set()
                    if not release.wait(3):
                        raise RuntimeError("Offline fixture was not released.")
                    return ModelReply(AssistantMessage(answer), "end_turn", "fixture", {"input_tokens": 15}, 20)
                return PreparedTurn(1_024, None, respond)

        @contextmanager
        def open_model(prompt, output):
            yield Fake()

        run = DreamRun(plan, self.store, self.logs, self.fields, open_model, lambda *_args, **_kw: Decimal(".002"),
                       "project")
        run.start()
        try:
            self.assertTrue(entered.wait(3))
            self.assertFalse(run.cancel_if_idle())
            self.assertTrue(run.abandon())
        finally:
            release.set()
            run.worker.join(3)
        self.assertEqual(run.status, "abandoned")
        self.assertEqual(run.log.cost.record()["status"], "unknown")
        self.assertEqual(self.store.items("pending"), ())
        records = [json.loads(line) for line in run.log.path.read_bytes().splitlines()]
        self.assertEqual([row["event"] for row in records],
                         ["session.started", "model.started", "memory.dreamed", "session.finished"])

    def dream_run(self, respond, opened=lambda: None):
        """A run over the eligible sessions whose model answers with `respond`.

        `opened` runs when the worker opens its model, before the request.
        """
        plan = plan_dream(self.selection(), lambda *_: Decimal(".01"))

        class Fake(ModelSession):
            def prepare(self, conversation, *, allow_tools):
                return PreparedTurn(1_024, None, respond)

        @contextmanager
        def open_model(prompt, output):
            opened()
            yield Fake()

        return DreamRun(plan, self.store, self.logs, self.fields, open_model, lambda *_args, **_kw: Decimal(".002"),
                        "project")

    def test_an_exit_waits_for_a_reply_being_committed_without_asking(self):
        source = self.add()
        answer = json.dumps([{"session_id": source.stem, "scope": "project", "text": "Keep batches small."}])
        committing, release = Event(), Event()
        self.addCleanup(release.set)
        commit_dream = self.store.commit_dream

        def slow_commit(*args):
            committing.set()
            if not release.wait(3):
                raise RuntimeError("Offline fixture was not released.")
            return commit_dream(*args)

        run = self.dream_run(lambda *_: ModelReply(AssistantMessage(answer), "end_turn", "fixture",
                                                   {"input_tokens": 15}, 20))
        with patch.object(self.store, "commit_dream", slow_commit):
            run.start()
            try:
                self.assertTrue(committing.wait(3))
                # The reply has been paid for: quitting must wait, and cannot abandon it.
                self.assertFalse(run.cancel_if_idle())
                self.assertFalse(run.abandon())
                self.assertTrue(run.committing)
            finally:
                release.set()
                run.worker.join(3)
        self.assertEqual(run.status, "completed")
        self.assertFalse(run.committing)
        self.assertTrue(run.cancel_if_idle())
        self.assertEqual([item.text for item in self.store.items("pending")], ["Keep batches small."])
        records = [json.loads(line) for line in run.log.path.read_bytes().splitlines()]
        self.assertEqual([row["event"] for row in records],
                         ["session.started", "model.started", "model.finished", "memory.dreamed", "session.finished"])
        self.assertEqual(records[3]["data"]["status"], "completed")

    def test_an_exit_before_the_request_cancels_it_without_waiting(self):
        self.add()
        requests = []

        def respond(*_):
            requests.append(True)
            return ModelReply(AssistantMessage("[]"), "end_turn", "fixture", {"input_tokens": 15}, 20)

        with self.subTest("the worker has not reached the request"):
            opened, release = Event(), Event()
            self.addCleanup(release.set)

            def wait_for_exit():
                opened.set()
                if not release.wait(3):
                    raise RuntimeError("Offline fixture was not released.")

            run = self.dream_run(respond, wait_for_exit)
            run.start()
            try:
                self.assertTrue(opened.wait(3))
                self.assertTrue(run.cancel_if_idle())
            finally:
                release.set()
                run.worker.join(3)
            self.assertEqual((run.status, requests), ("cancelled", []))
            records = [json.loads(line) for line in run.log.path.read_bytes().splitlines()]
            self.assertEqual([row["event"] for row in records],
                             ["session.started", "memory.dreamed", "session.finished"])
            self.assertEqual(records[1]["data"]["status"], "cancelled")

        with self.subTest("the exit check races the worker's last check"):
            run = self.dream_run(respond)
            answers = []
            exit_check = Thread(target=lambda: answers.append(run.cancel_if_idle()))
            append = run.log.append

            def check_exit_while_starting(event, **data):
                if event == "model.started":
                    # The exit check runs on another thread, as in the REPL. It
                    # must wait until the request counts as in flight, or the
                    # request would start after the exit was cleared.
                    exit_check.start()
                    exit_check.join(0.5)
                return append(event, **data)

            run.log.append = check_exit_while_starting
            run.start()
            run.worker.join(3)
            exit_check.join(3)
            self.assertEqual((run.status, requests, answers), ("completed", [True], [False]))

    def append(self, path, event, data):
        last = json.loads(path.read_bytes().splitlines()[-1])
        row = last | {"sequence": last["sequence"] + 1, "event": event, "data": data}
        with path.open("ab") as stream:
            stream.write(json.dumps(row).encode() + b"\n")
        os.utime(path, (self.now - IDLE_SECONDS - 1,) * 2)

    def test_only_new_conversation_makes_a_consolidated_session_eligible_again(self):
        source = self.add()
        plan = plan_dream(self.selection(), lambda *_: Decimal(".01"))

        class Fake(ModelSession):
            def prepare(self, conversation, *, allow_tools):
                return PreparedTurn(1_024, None, lambda *_: ModelReply(AssistantMessage("[]"), "end_turn", "fixture",
                                                                       {"input_tokens": 15}, 20))

        @contextmanager
        def open_model(prompt, output):
            yield Fake()

        run = DreamRun(plan, self.store, self.logs, self.fields, open_model, lambda *_args, **_kw: Decimal(".002"),
                       "project")
        run.start()
        run.worker.join(3)
        self.assertEqual(run.status, "completed")
        # A resume that adds no input changes the file but not the conversation.
        self.append(source, "session.resumed", {})
        self.append(source, "session.finished", {"answer": "", "stop_reason": "exit", "tokens": 0})
        self.assertEqual(self.selection(), ())
        self.assertEqual(self.selection(), ())
        self.append(source, "user.message", {"text": "A new decision."})
        self.assertEqual([item.path for item in self.selection()], [source])

    def test_invalid_candidates_are_dropped_one_by_one(self):
        source, other = "a" * 32, "b" * 32
        valid = [{"session_id": source, "scope": "project", "text": f"Durable fact {number}."} for number in range(9)]
        redacted_past_cap = "a" * (ITEM_LIMIT - 14) + " password=abcd"
        rows = [
            {"session_id": other, "scope": "project", "text": "Unknown source."},
            {"session_id": source, "scope": "team", "text": "Unknown scope."},
            {"session_id": source, "scope": "project", "text": redacted_past_cap},
            {"session_id": source, "scope": "project", "text": "  "},
            "not an object",
            *valid,
        ]
        answer = "```json\n" + json.dumps(rows) + "\n```"
        candidates, dropped = proposals_from(answer, {source: ("project", "stamp")}, "all", self.store._text)
        self.assertEqual([text for _, _, text in candidates], [f"Durable fact {number}." for number in range(MAX_PROPOSALS)])
        self.assertEqual(dropped, len(rows) - MAX_PROPOSALS)
        for unusable in ("No durable facts.", '{"session_id": "x"}'):
            with self.assertRaises(ValueError):
                proposals_from(unusable, {source: ("project", "stamp")}, "all", self.store._text)

    def test_quote_covers_us_only_inference(self):
        started = {"provider": "anthropic", "model": "claude-haiku-5-5",
                   "configuration": {"endpoint_origin": "https://api.anthropic.com"}}
        usage = {"input_tokens": 1_000, "output_tokens": OUTPUT_TOKENS, "inference_geo": "us"}
        charge = price_call(started, usage, datetime.now(timezone.utc))
        quote = estimate_request_cost("anthropic", "https://api.anthropic.com", "claude-haiku-5-5", 1_000, OUTPUT_TOKENS)
        self.assertGreaterEqual(quote, charge)


class DreamStartupTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.config = self.root / "config" / "wippen"
        self.config.mkdir(parents=True)
        (self.config / "config.json").write_text('{"shell_sandbox":false}')
        self.logs = self.root / "logs"

    def source(self, task="Check the signed manifest."):
        with EventLog(self.logs) as source:
            source.append("session.started", task=task, workdir=str(self.work),
                          provider="anthropic", model="claude-haiku-5-5")
        os.utime(source.path, (time() - IDLE_SECONDS - 2,) * 2)
        return source

    def start(self, *, accept=False, relaunch=None):
        """Open the REPL once and quit, recording the dreaming offer."""
        shown = io.StringIO()
        # Build the SDK client before the environment is cleared: on Windows
        # the SDK needs USERPROFILE to find the home directory.
        client = MockAnthropic(sse("end_turn", text="[]")).client
        with create_pipe_input() as keyboard:
            keyboard.send_text("/quit\r")
            with (
                # The relaunch path calls the CLI directly, so keep the Windows
                # locations that cli_main would otherwise restore.
                patch.dict(os.environ, {**_WINDOWS_RUNTIME, "XDG_CONFIG_HOME": str(self.config.parent),
                                        "ANTHROPIC_API_KEY": "fixture-secret-token"}, clear=True),
                patch.object(cli, "load_dotenv"),
                patch.object(anthropic, "Anthropic", return_value=client),
                patch("wippen.repl.session.Repl", side_effect=lambda settings: Repl(
                    settings, input=keyboard, output=DummyOutput(), display_output=PlainTextOutput(shown))),
                patch("wippen.repl.provider_dialog.confirm", return_value=accept) as confirm,
                patch.object(DreamRun, "start"),
                patch("wippen.cli.configure_model_catalog", return_value=None),
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
            ):
                argv = ["--provider", "anthropic", "--workdir", str(self.work), "--log-dir", str(self.logs)]
                code = cli._main(argv, {}, relaunch) if relaunch is not None else cli_main(argv)
        self.assertEqual(code, 0)
        return confirm, shown.getvalue()

    def test_the_offer_names_each_session_its_project_and_age(self):
        self.source(task="Check the signed manifest before every release. " * 4)
        confirm, _ = self.start()
        question = confirm.call_args.args[1]
        self.assertIn("Check the signed manifest before every release.", question)
        self.assertIn("…", question)
        self.assertIn(self.work.name, question)
        self.assertIn("hours ago", question)
        self.assertIn("Estimated cost", question)

    def test_a_declined_offer_waits_until_the_eligible_sessions_change(self):
        self.source()
        self.assertEqual(self.start()[0].call_count, 1)
        self.assertEqual(self.start()[0].call_count, 0)
        self.source(task="Another closed session.")
        self.assertEqual(self.start()[0].call_count, 1)

    def test_a_settings_relaunch_does_not_offer_dreaming_again(self):
        self.source()
        relaunch = cli._Relaunch("provider", "anthropic", "claude-haiku-5-5", "anthropic", "claude-haiku-5-5",
                                 reopened=True)
        self.assertEqual(self.start(relaunch=relaunch)[0].call_count, 0)

    def test_no_paid_run_is_offered_when_the_approval_list_cannot_take_its_reply(self):
        store = MemoryStore(self.config)
        project = project_key(str(self.work))
        # A hidden candidate still occupies a slot until rejected.
        store.propose("Unavailable source.", "project", project, "0" * 32, dream_id="1" * 32)
        for number in range(PENDING_LIMIT - MAX_PROPOSALS):
            store.propose(f"Fixture candidate {number}.", "project", project, "source", sequence=1)
        with EventLog(self.logs) as source:
            source.append("session.started", task="Check the signed manifest.", workdir=str(self.work),
                          provider="anthropic", model="claude-haiku-5-5")
        os.utime(source.path, (time() - IDLE_SECONDS - 2,) * 2)
        mock = MockAnthropic(sse("end_turn", text="Done."))
        shown = io.StringIO()
        with create_pipe_input() as keyboard:
            keyboard.send_text("/quit\r")
            with (
                patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config.parent),
                                       "ANTHROPIC_API_KEY": "fixture-secret-token"}, clear=True),
                patch.object(cli, "load_dotenv"), patch.object(anthropic, "Anthropic", return_value=mock.client),
                patch("wippen.repl.session.Repl", side_effect=lambda settings: Repl(
                    settings, input=keyboard, output=DummyOutput(), display_output=PlainTextOutput(shown))),
                patch("wippen.repl.provider_dialog.confirm", return_value=True) as confirm,
                patch.object(DreamRun, "start") as start,
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
            ):
                code = cli_main(["--provider", "anthropic", "--workdir", str(self.work), "--log-dir", str(self.logs)])
        self.assertEqual(code, 0)
        confirm.assert_not_called()
        start.assert_not_called()
        self.assertIn("approval list is nearly full", shown.getvalue())

    def test_the_paid_request_has_room_low_effort_and_no_tools(self):
        with EventLog(self.logs) as source:
            source.append("session.started", task="Check the signed manifest.", workdir=str(self.work),
                          provider="anthropic", model="claude-haiku-5-5")
        os.utime(source.path, (time() - IDLE_SECONDS - 2,) * 2)
        rows = [{"session_id": source.session_id, "scope": "project", "text": "Check the signed manifest first."},
                {"session_id": "c" * 32, "scope": "project", "text": "Unknown source."}]
        mock = MockAnthropic(sse("end_turn", text="```json\n" + json.dumps(rows) + "\n```"))
        shown = io.StringIO()
        with create_pipe_input() as keyboard:
            keyboard.send_text("/quit\r")
            with (
                patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config.parent),
                                       "ANTHROPIC_API_KEY": "fixture-secret-token"}, clear=True),
                patch.object(cli, "load_dotenv"), patch.object(anthropic, "Anthropic", return_value=mock.client),
                patch("wippen.repl.session.Repl", side_effect=lambda settings: Repl(
                    settings, input=keyboard, output=DummyOutput(), display_output=PlainTextOutput(shown))),
                patch("wippen.repl.provider_dialog.confirm", return_value=True),
                patch.object(DreamRun, "start", lambda run: run.run()),
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()),
            ):
                code = cli_main(["--provider", "anthropic", "--workdir", str(self.work), "--log-dir", str(self.logs)])
        self.assertEqual(code, 0)
        request, = (body for body in mock.requests if body.get("system") == PROMPT)
        self.assertNotIn("tools", request)
        self.assertNotIn("tool_choice", request)
        self.assertEqual(request["max_tokens"], OUTPUT_TOKENS)
        self.assertEqual(request["output_config"], {"effort": "low"})
        pending, = MemoryStore(self.config, log_dir=self.logs).items("pending")
        self.assertEqual(pending.text, "Check the signed manifest first.")
        dreamed, = (json.loads(line) for path in self.logs.glob("*.jsonl") for line in path.read_text().splitlines()
                    if json.loads(line)["event"] == "memory.dreamed")
        self.assertEqual((dreamed["data"]["status"], dreamed["data"]["dropped_candidates"]), ("completed", 1))
        dream_log, = (path for path in self.logs.glob("*.jsonl")
                      if json.loads(path.read_text().splitlines()[0])["data"].get("memory_dream"))
        self.assertIn("dreaming completed · 1 invalid candidates dropped", "\n".join(audit_rows(dream_log, 10)))
