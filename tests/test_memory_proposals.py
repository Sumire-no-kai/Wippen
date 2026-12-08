"""Offer and audit proposals without asking or applying them."""

import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from wippen.core.events import EventLog
from wippen.core.memory_items import MemoryStore
from wippen.core.messages import ToolCall
from wippen.core.session_open import CurrentLog
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import ToolRegistry
from wippen.tools.propose_memory import ProposeMemory


class ProposalsTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.log = self.enterContext(EventLog(self.root / "logs"))
        self.current = CurrentLog()
        self.current.attach(self.log)
        self.store = MemoryStore(self.root / "config", ("synthetic-private-value",))
        self.tool = ProposeMemory(self.store, self.current, "project", "all")
        self.call = ToolCall("candidate", "propose_memory", {"text": "Keep synthetic-private-value out of snippets."})

    def start(self, **fields):
        self.log.append("session.started", task=None, workdir=str(self.root), provider="fixture", model="fake", **fields)

    def invoke(self, tool=None, call=None, log=None):
        result, = execute_tool_batch(
            (call or self.call,), ToolRegistry((tool or self.tool,)), log or self.log, 1, available_tokens=None,
            approve=lambda _: self.fail("Memory proposals must not prompt."),
        ).results
        return result

    def test_stores_scrubbed_candidate_and_logs_the_source_sequence(self):
        self.start()
        self.assertFalse(self.invoke().is_error)
        candidate, = self.store.items("pending")
        self.assertNotIn("synthetic-private-value", candidate.text)
        self.assertEqual((candidate.session_id, candidate.scope), (self.log.session_id, "project"))
        self.assertEqual(self.store.items("approved"), ())
        rows = [json.loads(line) for line in self.log.path.read_text().splitlines()]
        source = rows[candidate.sequence - 1]
        self.assertEqual((source["event"], source["data"]["call_id"]), ("tool.started", self.call.id))
        event, = [row["data"] for row in rows if row["event"] == "memory.proposed"]
        self.assertEqual(event, {"candidate_id": candidate.id, "scope": "project",
                                 "source_sequence": candidate.sequence, "status": "queued"})
        again = self.invoke(call=replace(self.call, id="duplicate"))
        self.assertIn("already", again.text)
        self.assertEqual(len(self.store.items("pending")), 1)

    def test_untrusted_session_and_child_are_refused(self):
        self.start()
        self.log.mark_untrusted("network", "mcp")
        self.assertTrue(self.invoke().is_error)
        with EventLog(self.root / "logs") as child:
            child.append("session.started", task=None, workdir=str(self.root), provider="fixture", model="fake",
                         parent_session_id=self.log.session_id)
            self.current.attach(child)
            self.assertTrue(self.invoke(log=child).is_error)
        self.assertEqual(self.store.items("pending"), ())

    def test_temporary_session_is_refused_even_if_tool_is_present(self):
        self.start(memory_temporary=True)
        self.assertTrue(self.invoke().is_error)
        self.assertEqual(self.store.items("pending"), ())

    def test_project_only_writer_cannot_choose_global_scope(self):
        self.start()
        restricted = replace(self.tool, write_scope="project")
        result = self.invoke(tool=restricted, call=replace(self.call, arguments=self.call.arguments | {"scope": "all"}))
        self.assertTrue(result.is_error)
        self.assertFalse(self.invoke(tool=restricted).is_error)
        self.assertEqual(self.store.items("pending")[0].scope, "project")
