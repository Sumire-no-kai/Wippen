"""Synthetic transcripts for the development-only tool study."""

import csv
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bench.tool_failures import Call, analyse, calls, candidates, development_logs


def read(turn, path, failed=True, message="failed"):
    return Call(turn, "read_file", {"path": path}, message, failed)


def record(event, **data):
    return {"event": event, "data": data}


class FailureTests(unittest.TestCase):
    def test_whitespace_needs_a_unique_span(self):
        self.assertEqual(candidates("a a a", "aa"), "multiple")
        self.assertEqual(candidates("a\tb\n c", "a b c"), "unique")
        self.assertEqual(candidates("a b", "a c"), "none")
        self.assertEqual(candidates("a b", " "), "empty")

    def test_no_candidate_without_a_matching_digest(self):
        for digest, result in [(sha256(b"a b").hexdigest(), "unique"), ("stale", "unknown")]:
            tally = Counter()
            calls([
                record("tool.started", call_id="a", name="write_file", turn=1,
                       arguments={"path": "file", "text": "a b"}),
                record("file.written", path="file", sha256=digest),
                record("tool.finished", call_id="a", status="completed", text="done", is_error=False),
                record("tool.started", call_id="b", name="edit_file", turn=2,
                       arguments={"path": "file", "old_text": "ab", "new_text": "c"}),
                record("tool.finished", call_id="b", status="completed",
                       text="The original text occurs zero times.", is_error=True),
            ], tally)
            self.assertEqual(tally["whitespace " + result], 1)

    def test_repetition_requires_another_failure_and_a_future_turn_for_feedback(self):
        tally = Counter()
        analyse([read(1, "a"), read(1, "b"), read(1, "c"), read(2, "c", False)], tally)
        self.assertEqual(tally["different arguments continued"], 1)
        self.assertEqual(tally["different arguments actionable continuation"], 0)
        self.assertEqual(tally["different arguments actionable false alarm"], 1)
        analyse([read(t, "a") for t in range(3)], tally)
        self.assertEqual(tally["identical continued"], 1)
        self.assertEqual(tally["identical unresolved"], 0)
        analyse([read(i, p) for i, p in enumerate("abab")], tally)
        self.assertEqual(tally["alternating continued"], 1)
        self.assertEqual(tally["alternating unresolved"], 1)
        poll = Call(1, "run_command", {"command": "test -f ready"}, "Exit code: 1", False)
        analyse([poll] * 3, tally)
        self.assertEqual(tally["ordinary nonzero exits"], 3)
        self.assertEqual(tally["identical continued"], 1)

    def test_siblings_cannot_have_seen_validation_feedback(self):
        tally = Counter()
        bad = Call(1, "read_file", {}, "read_file requires a string path.", True)
        analyse([bad, read(1, "sibling", False), read(3, "next", False)], tally)
        self.assertEqual(tally["next call already dispatched"], 1)
        self.assertEqual(tally["argument missing"], 1)
        self.assertEqual(tally["same tool turns elapsed"], 2)
        self.assertEqual(tally["next call succeeded on same tool"], 1)
        self.assertEqual(tally["same shared arguments"], 0)

    def test_interrupted_or_denied_retry_is_not_a_correction(self):
        for status in ("cancelled", "completed"):
            tally = Counter()
            records = [
                record("tool.started", call_id="a", name="read_file", turn=1, arguments={}),
                record("tool.finished", call_id="a", status="completed", is_error=True,
                       text="read_file requires a string path."),
                record("tool.started", call_id="b", name="read_file", turn=2, arguments={"path": "b"}),
            ]
            if status == "completed":
                records.append(record("tool.approval", call_id="b", approved=False, by="user"))
            records.append(record("tool.finished", call_id="b", status=status, is_error=True, text="stopped"))
            analyse(calls(records, tally), tally)
            self.assertEqual(tally["same tool succeeded"], 0)
            self.assertEqual(tally["next call succeeded on same tool"], 0)

    def test_duplicate_id_cannot_silently_replace_a_call(self):
        start = record("tool.started", call_id="a", name="read_file", turn=1, arguments={})
        finish = record("tool.finished", call_id="a", status="completed", is_error=False, text="")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            calls([start, finish, start, finish], Counter())

    def test_unapproved_selection_is_rejected_before_opening_logs(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "three-round-review").mkdir()
            with (root / "three-round-review/tasks.csv").open("w", newline="") as f:
                csv.writer(f).writerows([["task"], ["unlisted"]])
            with self.assertRaisesRegex(ValueError, "development set"):
                development_logs(root)
