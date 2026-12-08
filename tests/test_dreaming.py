"""Check consolidation selection and execution with a local fake model."""

import json
import os
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from wippen.core.context import PreparedTurn
from wippen.core.dreaming import IDLE_SECONDS, DreamRun, plan_dream, select_sources
from wippen.core.events import EventLog
from wippen.core.loop import ModelSession
from wippen.core.memory_items import MemoryStore, project_key
from wippen.core.messages import AssistantMessage, ModelReply
from wippen.core.session_visibility import archive_marker
from wippen.repl.audit import audit_rows


class DreamTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.logs = self.root / "logs"
        self.store = MemoryStore(self.root / "config", ("fixture-private-key",))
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
