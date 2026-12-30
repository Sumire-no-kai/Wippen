"""Read real JSONL records through the offline OTLP exporter."""

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from wippen.core.branching import fork_session
from wippen.core.events import EventLog
from wippen.core.input_draft import InputDraft
from wippen.core.session_visibility import archive_marker
from wippen.trace import export_trace, main


PRIVATE = "private-fixture-value"


def sample(directory: Path):
    with EventLog(directory) as log:
        log.append("session.started", task=PRIVATE, system=PRIVATE, workdir=str(directory), model=PRIVATE)
        log.append("turn.started", turn=1, allow_tools=True)
        log.append("context.compaction_started", turn=1, attempt=1, trigger="automatic")
        log.append("context.compacted", turn=1, attempt=1, status="ok", tokens=4, summary=PRIVATE)
        log.append("model.started", turn=1, attempt=1)
        log.append("model.finished", turn=1, attempt=1, normalized_stop_reason="error", message=None,
                   partial_text=PRIVATE, error=PRIVATE, tokens=None)
        log.append("model.retry", turn=1, attempt=2, delay_seconds=0.01, error_class=PRIVATE)
        log.append("model.started", turn=1, attempt=2)
        log.append("model.finished", turn=1, attempt=2, normalized_stop_reason="tool_use", tokens=21,
                   usage={"private": PRIVATE}, message={"text": PRIVATE}, elapsed_ns=123)
        for call in (PRIVATE, "other"):
            log.append("tool.started", turn=1, name=PRIVATE, call_id=call, arguments={"command": PRIVATE})
        log.append("tool.finished", turn=1, call_id="other", status="completed", is_error=True, text=PRIVATE)
        with EventLog(directory) as child:
            child.append("session.started", parent_session_id=log.session_id, parent_turn=1, parent_call_id=PRIVATE)
            child.append("turn.started", turn=1, allow_tools=False)
            child.append("model.started", turn=1, attempt=1)
            child.append("model.finished", turn=1, attempt=1, tokens=15, normalized_stop_reason="end_turn")
            child.append("turn.finished", turn=1)
            child.append("session.finished", stop_reason="end_turn", answer=PRIVATE)
        link = {"turn": 1, "call_id": PRIVATE, "child_session_id": child.session_id, "background_run_id": "b" * 32}
        log.append("subagent.background_started", **link, revision=1)
        log.append("tool.finished", turn=1, call_id=PRIVATE, status="completed", is_error=False, text=PRIVATE)
        log.append("turn.finished", turn=1)
        log.append("subagent.linked", **link, tokens=15, notice=PRIVATE, status="completed", untrusted=False)
        log.append("session.finished", stop_reason="end_turn", answer=PRIVATE)
    return log.path, child.path


def spans(path):
    request = export_trace(path)
    resource, = request["resourceSpans"]
    scope, = resource["scopeSpans"]
    return scope["spans"]


def fields(span):
    return {entry["key"]: next(iter(entry["value"].values())) for entry in span["attributes"]}


class TraceTests(TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_tree_retry_parallel_tools_and_child_are_private(self):
        path, child = sample(self.directory)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([str(path)]), 0)
        for private in (PRIVATE, path.stem, child.stem, str(self.directory)):
            self.assertNotIn(private, output.getvalue())
        rows = json.loads(output.getvalue())["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual(len({span["traceId"] for span in rows}), 1)
        self.assertEqual(len({span["spanId"] for span in rows}), len(rows))
        by_id = {span["spanId"]: span for span in rows}
        root, turn, compact, model, first, second, spawn, other, nested, child_turn, child_model, attempt = rows
        self.assertNotIn("parentSpanId", root)
        for span, expected_parent in zip(rows[1:], (root, turn, turn, model, model, turn, turn, spawn,
                                                    nested, child_turn, child_model), strict=True):
            self.assertIs(by_id[span["parentSpanId"]], expected_parent)
        for span in rows:
            self.assertRegex(span["traceId"], r"^[0-9a-f]{32}$")
            self.assertRegex(span["spanId"], r"^[0-9a-f]{16}$")
            self.assertIsInstance(span["startTimeUnixNano"], str)
            self.assertGreaterEqual(int(span["endTimeUnixNano"]), int(span["startTimeUnixNano"]))
        self.assertEqual(compact["name"], "wippen.compaction")
        self.assertEqual([fields(s)["wippen.attempt"] for s in (first, second)], ["1", "2"])
        self.assertNotIn("wippen.tokens", fields(first))
        self.assertEqual(fields(second)["wippen.tokens"], "21")
        self.assertEqual(fields(second)["wippen.elapsed_ns"], "123")
        self.assertEqual(first["status"]["code"], 2)
        self.assertNotIn("status", model)
        self.assertNotIn("status", spawn)
        self.assertEqual(other["status"]["code"], 2)
        self.assertEqual(attempt["kind"], 3)

    def test_incomplete_then_resumed_log_and_legacy_finish(self):
        with EventLog(self.directory) as log:
            log.append("session.started")
            log.append("turn.started", turn=1)
            log.append("model.started", turn=1, attempt=1)
            log.append("session.resumed")
            log.append("context.compaction_started", trigger="user", attempt=1)
            log.append("context.compacted", trigger="user", attempt=1, status="compaction_error")
            log.append("turn.started", turn=2)
            log.append("model.finished", turn=2, normalized_stop_reason="end_turn", tokens=9)
            log.append("turn.finished", turn=2)
            log.append("session.finished", stop_reason="end_turn")
        with log.path.open("ab") as stream:
            stream.write(b'{"torn":')
        root, turn, model, attempt, compact, second, final, legacy = spans(log.path)
        self.assertEqual([fields(s)["error.type"] for s in (turn, attempt)], ["incomplete"] * 2)
        self.assertEqual(model["status"]["code"], 2)
        self.assertEqual(compact["parentSpanId"], root["spanId"])
        self.assertEqual(compact["status"]["code"], 2)
        self.assertEqual(final["parentSpanId"], second["spanId"])
        self.assertEqual(fields(legacy)["wippen.start"], "missing")
        self.assertEqual(fields(legacy)["wippen.tokens"], "9")

    def test_time_is_exact_and_a_clock_step_cannot_invert_the_interval(self):
        with EventLog(self.directory) as log:
            log.append("session.started")
            log.append("session.finished")
        rows = [json.loads(line) for line in log.path.read_bytes().splitlines()]
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        for row, micros in zip(rows, [1_800_000_000_000_123, 1_800_000_000_000_120], strict=True):
            row["time"] = (epoch + timedelta(microseconds=micros)).isoformat()
        log.path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        root, = spans(log.path)
        self.assertEqual(root["startTimeUnixNano"], "1800000000000123000")
        self.assertEqual(root["endTimeUnixNano"], root["startTimeUnixNano"])

    def test_a_branch_includes_the_children_of_the_session_it_came_from(self):
        path, _ = sample(self.directory)
        expected = [span["name"] for span in spans(path)]
        # A branch of a branch still links to children of the first session.
        for _ in range(2):
            size, count = path.stat().st_size, len(path.read_bytes().splitlines())
            with EventLog.reopen(path, path.stem, count, size) as log:
                log.append("user.message", text="Next")
                path = fork_session(log, log.sequence, InputDraft("Next"))
            self.assertEqual([span["name"] for span in spans(path)], expected)

    def test_missing_or_hidden_child_has_one_unavailable_span(self):
        parent, child = sample(self.directory)
        archive_marker(child).parent.mkdir()
        archive_marker(child).touch()
        for hidden in (True, False):
            if not hidden:
                archive_marker(child).unlink()
                child.unlink()
            tree = spans(parent)
            self.assertEqual(len(tree), 9)
            self.assertEqual(fields(tree[-1])["error.type"], "unavailable")

    def test_invalid_log_and_unrelated_child_do_not_expose_details(self):
        parent, child = sample(self.directory)
        child.write_text(child.read_text(encoding="utf-8").replace(parent.stem, "a" * 32), encoding="utf-8")
        for path in (parent, self.directory / PRIVATE):
            output, error = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                self.assertEqual(main([str(path)]), 1)
            self.assertEqual(output.getvalue(), "")
            self.assertNotIn(PRIVATE, error.getvalue())
            self.assertNotIn(str(self.directory), error.getvalue())

    def test_child_reference_cannot_supply_a_path(self):
        with EventLog(self.directory) as log:
            log.append("session.started")
            log.append("subagent.linked", turn=1, call_id="tool", child_session_id="../" + PRIVATE)
        with self.assertRaises(ValueError):
            export_trace(log.path)
