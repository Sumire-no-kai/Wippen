from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from test_resume import STARTED
from wippen.core.branching import fork_session
from wippen.core.events import EventLog
from wippen.core.input_draft import InputDraft
from wippen.core.ownership import TaskError
from wippen.core.sessions import restore


class OwnershipTests(TestCase):
    def setUp(self):
        self.log = self.enterContext(EventLog(Path(self.enterContext(TemporaryDirectory())).resolve()))
        self.log.append("session.started", task=None, interactive=True, **STARTED)
        self.now = 100

    def apply(self, action, revision, task="a", proposal=None, **details):
        before = self.log.inbox.receipts.tasks
        self.assertEqual(restore(self.log.path, STARTED).receipts.tasks, before)
        if action == "claim":
            details = dict(request="Check both", input_revision=0, seconds=20) | details
        result = before.apply(self.log, task, proposal or str(self.log.sequence), action, revision,
                              clock=lambda: self.now, **details)
        self.log.inbox.receipts = restore(self.log.path, STARTED).receipts
        self.assertEqual(self.log.inbox.receipts.tasks, before)
        return result

    def test_revisions_retirement_renewal_handoff_and_terminal(self):
        first = self.apply("claim", 0, owner="a"*32, proposal="first")
        for action, revision, details in [
            ("claim", 0, {"owner": "b"*32}), ("claim", 1, {"owner": "b"*32, "reason": "compete"}),
            ("settle", 1, {"generation": 1, "outcome": "done"}),
            ("deliver", 1, {"generation": 1, "owner": "b"*32, "evidence": {"fake": True}}),
            ("renew", 1, {"generation": 1, "seconds": 10}),
        ]:
            with self.assertRaises(TaskError):
                self.apply(action, revision, **details)
        self.assertEqual(self.apply("renew", 1, generation=1, seconds=30).claim.expires, 130)
        evidence = {"observed": "one"}
        self.apply("deliver", 2, generation=1, owner="a"*32, evidence=evidence)
        result = self.apply("handoff", 3, generation=1)
        self.assertEqual(result.handoffs[0]["evidence"], evidence)
        with self.assertRaises(TaskError):
            self.apply("claim", 4, owner="b"*32)
        self.apply("claim", 4, owner="b"*32, reason="remaining check")
        self.apply("deliver", 5, generation=2, owner="b"*32, evidence={"observed": "both"})
        late = self.apply("deliver", 6, generation=1, owner="a"*32, evidence=evidence)
        self.assertEqual(late.late[0]["generation"], 1)
        self.assertEqual(late.delivery["observed"], "both")
        self.assertEqual(self.apply("settle", 7, generation=2, outcome="done").outcome, "done")
        for action in ("claim", "settle"):
            with self.assertRaises(TaskError):
                self.apply(action, 8, generation=2, outcome="again")
        self.assertEqual(self.apply("claim", 0, proposal="first"), first)
        self.assertEqual(self.log.sequence, 9)

    def test_hold_and_expiry_survive_rewind_branch_starts_empty(self):
        self.apply("claim", 0, owner="a"*32)
        self.log.append("user.message", turn=1, text="another")
        self.apply("deliver", 1, generation=1, owner="a"*32, evidence={"effects": ["receipt"]})
        self.log.append("reply.finished", answer="wait", stop_reason="end_turn", tokens=1)
        self.log.append("conversation.rewound", input_sequence=3)
        self.now = 120
        with self.assertRaises(TaskError):
            self.apply("retire", 2, generation=1, reason="stopped")
        with self.assertRaises(TaskError):
            self.apply("resolve", 2, effect="receipt", decision="sent")
        self.apply("resolve", 2, effect="receipt", decision="sent", proof="record 3")
        with self.assertRaises(TaskError):
            self.apply("renew", 3, generation=1, seconds=20)
        self.apply("retire", 3, generation=1, reason="checked")
        self.log.append("user.message", turn=2, text="next")
        branch = fork_session(self.log, self.log.sequence, InputDraft("next"))
        self.assertFalse(restore(branch, STARTED).receipts.tasks.records)

    def test_capacity(self):
        for index in range(16):
            self.apply("claim", 0, task=str(index), owner=f"{index:032x}")
        with self.assertRaisesRegex(TaskError, "16"):
            self.apply("claim", 0, owner="a"*32)
        self.assertEqual(len(self.log.inbox.receipts.tasks.records), 16)
