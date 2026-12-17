import io
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from shutil import copytree
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput
from prompt_toolkit.utils import get_cwidth

from test_compaction import ScriptedSession as CompactingSession
from test_repl import MockAnthropic, ScriptedSession, calling, events_of, settings, sse, workspace
from catalog_fixture import cli_main
from wippen import cli
from wippen.core import sessions
from wippen.core.attachments import PdfBlock
from wippen.core.context import ContextLimits, ContextPolicy
from wippen.core.events import EventLog, LogUnavailable
from wippen.core.loop import run
from wippen.core.messages import FINAL_TURN, AssistantMessage, Conversation, ToolCall, ToolMessage, ToolResult, UserMessage, message_record
from wippen.core.session_lifecycle import archive
from wippen.core.session_open import current_branch
from wippen.repl.session import Repl
from wippen.repl.session_picker import Picker, _age, preview
from wippen.core.sessions import ResumeError, find_session, list_sessions, restore
from wippen.tools.file_tools import read_file_tool
from wippen.core.tool_registry import Tool, ToolDefinition, ToolRegistry

STARTED = {"workdir": "/work", "provider": "openai", "preset": None, "model": "m", "system": "s",
           "tools": [], "final_turn_prompt": FINAL_TURN}


class RebuildTests(unittest.TestCase):
    """The rebuilt conversation equals the one the loop returned."""

    def logged_run(self, session, task, **options):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        (root / "work" / "file.txt").write_text("fixture", encoding="utf-8")
        with EventLog(root / "logs") as log:
            log.append("session.started", task=task, **STARTED)
            result = run(
                session, log, root / "work", conversation=Conversation.start(task),
                context_limits=ContextLimits(10_000), on_text=lambda _: None,
                **{"max_turns": 3, "token_budget": 10_000, "registry": ToolRegistry((read_file_tool(root / "work"),)), **options},
            )
            log.append("session.finished", answer=result.answer, stop_reason=result.stop_reason, tokens=result.tokens)
        return result, restore(log.path, STARTED)

    def test_compaction_window_and_last_turn_note(self):
        result, restored = self.logged_run(
            CompactingSession(), "Read file.txt.", context_policy=ContextPolicy(compact_after_turn=1), max_turns=2,
        )
        self.assertIsNotNone(result.conversation.checkpoint)
        self.assertEqual(restored.conversation, result.conversation)
        self.assertEqual((restored.last_turn, restored.tokens, restored.answer), (2, result.tokens, "result"))

    def test_interrupted_and_skipped_calls(self):
        outcomes = iter(["text", KeyboardInterrupt])

        def read(arguments):
            outcome = next(outcomes)
            if outcome is KeyboardInterrupt:
                raise KeyboardInterrupt
            return outcome

        registry = ToolRegistry((Tool(ToolDefinition("read_file", "Read.", {"type": "object"}), read, parallel_safe=False),))
        result, restored = self.logged_run(ScriptedSession(calling("a", "b", "c")), "Read.", registry=registry)
        self.assertEqual(result.stop_reason, "cancelled")
        self.assertIsInstance(restored.conversation.messages[-1], ToolMessage)
        self.assertEqual(restored.conversation, result.conversation)


class ResumeTests(unittest.TestCase):
    def setUp(self):
        directory, self.root = workspace()
        self.addCleanup(directory.cleanup)

    def repl(self, mock, keys, *, resume=None, max_turns=2):
        shown = io.StringIO()
        with create_pipe_input() as keyboard:
            keyboard.send_text(keys)
            repl = Repl(settings(mock, self.root, max_turns=max_turns), input=keyboard, output=DummyOutput(),
                        display_output=PlainTextOutput(shown))
            self.assertEqual(repl.run(resume=resume), 0)
        return repl, shown.getvalue()

    def logs(self):
        return sorted((self.root / "logs").glob("*.jsonl"), key=lambda path: events_of(path)[0]["time"])

    def test_streaming_restore_keeps_the_current_window_and_writer_boundary(self):
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Read the report.", **STARTED)
            attachment = UserMessage.from_blocks((PdfBlock(b"%PDF-1.5\nfixture"),))
            for message in (attachment, AssistantMessage("Final summary")):
                log.append("context.compacted", status="ok", window={
                    "checkpoint": None, "messages": [message_record(message, log.attachments)],
                })
            log.append("session.finished", answer="Final summary", tokens=6)

        with patch.object(Path, "read_bytes", side_effect=AssertionError("A session should be read one record at a time.")):
            self.assertEqual(list_sessions(log.path.parent, STARTED)[0].session_id, log.session_id)
            resumed = restore(log.path, STARTED, require_finished=True)
        self.assertEqual(resumed.conversation.messages, (AssistantMessage("Final summary"),))
        self.assertEqual(resumed.read_size, log.path.stat().st_size)
        self.assertEqual(resumed.sequence, log.sequence)
        with EventLog.reopen(log.path, resumed.session_id, resumed.sequence, resumed.read_size,
                             version=resumed.version) as writer:
            writer.append("future.audit")
        self.assertEqual(restore(log.path, STARTED).conversation, resumed.conversation)

    def test_continue_rebuilds_the_exact_conversation_and_prefix(self):
        first = MockAnthropic(
            sse("tool_use", tool=("call_read", {"path": "scores.csv"})),
            sse("end_turn", text="78.75"),
            sse("end_turn", text="Noted."),
        )
        original, _ = self.repl(first, "Read the score.\rRemember it.\r/exit\r")
        (path,) = self.logs()
        restored = restore(path, original.settings.started)
        self.assertEqual(restored.conversation, original.conversation)
        self.assertIn(("Read the score.", "78.75"), restored.exchanges)

        second = MockAnthropic(sse("end_turn", text="It was 78.75."))
        resumed, shown = self.repl(second, "What was it?\r/exit\r", resume="latest")
        last = first.requests[-1]["messages"]
        sent = second.requests[0]["messages"]
        self.assertEqual(sent[:len(last)], last)
        self.assertEqual(sent[len(last)]["role"], "assistant")
        self.assertEqual(sent[-1], {"role": "user", "content": "What was it?"})
        self.assertIn("resumed session", shown)
        self.assertIn(" ›  Remember it.", shown)

        self.assertEqual(self.logs(), [path])
        events = events_of(path)
        self.assertEqual([event["sequence"] for event in events], list(range(1, len(events) + 1)))
        names = [event["event"] for event in events]
        self.assertEqual(names.count("session.resumed"), 1)
        self.assertEqual(names[-1], "session.finished")
        turns = [event["data"]["turn"] for event in events if event["event"] == "turn.started"]
        self.assertEqual(turns, sorted(set(turns)))
        self.assertEqual(resumed.tokens, restored.tokens + 25)

    def test_pending_messages_survive_repeated_empty_resumes_after_the_first_input_is_abandoned(self):
        announcement = {"role": "user", "kind": "input", "text": "An extra directory is available."}
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task=None, **STARTED)
            log.append("workspace.directory_added", message=announcement, root={
                "path": str(self.root / "work"), "load_config": False, "read_only": False,
            })
            log.append("user.message", text="Abandoned first question")
            log.append("session.resumed", after_sequence=3, **STARTED)
            log.append("session.resumed", after_sequence=4, **STARTED)
            log.append("user.message", text="New first question")
            log.append("reply.finished", answer="Done.", tokens=1)
        restored = restore(log.path, STARTED)
        self.assertEqual(restored.conversation.task, "New first question")
        self.assertEqual([message.text for message in restored.conversation.messages],
                         [announcement["text"], "New first question"])
        self.assertEqual(restored.pending, ())
        self.assertEqual(restored.exchanges, (("New first question", "Done."),))

    def test_resume_switches_sessions_from_the_list(self):
        mock = MockAnthropic(sse("end_turn", text="A."), sse("end_turn", text="B."), sse("end_turn", text="A again."))
        repl, shown = self.repl(mock, "First topic.\r/new\rSecond topic.\r/resume\r1\rBack to the first.\r/exit\r")
        self.assertIn("First topic.", shown)
        a, b = self.logs()
        self.assertEqual([e["data"]["text"] for e in events_of(a) if e["event"] == "user.message"],
                         ["First topic.", "Back to the first."])
        self.assertEqual([e["event"] for e in events_of(b)][-1], "session.finished")
        self.assertEqual(mock.requests[2]["messages"][0], {"role": "user", "content": "First topic."})

    def test_busy_or_changed_logs_fail_and_an_unchanged_torn_tail_recovers(self):
        original, _ = self.repl(MockAnthropic(sse("end_turn", text="Hi.")), "Hello.\r/exit\r")
        (path,) = self.logs()
        restored = restore(path, original.settings.started)
        with EventLog.reopen(path, restored.session_id, restored.sequence, restored.read_size):
            self.assertEqual(list_sessions(self.root / "logs", original.settings.started), [])
            with self.assertRaisesRegex(LogUnavailable, "another Wippen process"):
                EventLog.reopen(path, restored.session_id, restored.sequence, restored.read_size).__enter__()
        prefix = path.read_bytes()
        with path.open("a") as log:
            log.write('{"version": 1')
        with self.assertRaisesRegex(LogUnavailable, "changed after it was read"):
            EventLog.reopen(path, restored.session_id, restored.sequence, restored.read_size).__enter__()
        recovered = restore(path, original.settings.started)
        self.assertEqual(recovered.conversation, restored.conversation)
        self.assertEqual(path.read_bytes(), prefix + b'{"version": 1')
        self.assertEqual(list_sessions(self.root / "logs", original.settings.started)[0].path, path)
        path.write_bytes(prefix + b'{"version": 2')
        changed = path.stat()
        os.utime(path, ns=(changed.st_atime_ns, changed.st_mtime_ns + 2_000_000_000))
        with self.assertRaisesRegex(LogUnavailable, "changed after it was read"):
            with EventLog.reopen(path, recovered.session_id, recovered.sequence, recovered.read_size,
                                 version=recovered.version, torn_tail=recovered.torn_tail):
                self.fail("The reopened log must reject a changed tail.")
        self.repl(MockAnthropic(), "/exit\r", resume="latest")
        self.assertEqual(self.logs(), [path])
        self.assertTrue(path.read_bytes().startswith(prefix))
        self.assertIsNone(restore(path, original.settings.started).torn_tail)
        resumed, = [event["data"] for event in events_of(path) if event["event"] == "session.resumed"]
        self.assertEqual(resumed["discarded_tail_bytes"], len(b'{"version": 2'))

    def test_torn_tail_is_removed_only_with_the_record_that_reports_it(self):
        from contextlib import nullcontext
        from wippen.core.session_open import open_session

        call = ToolCall("c1", "read_file", {"path": "a"})
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Hello", **STARTED)
            log.append("turn.started", turn=1, allow_tools=True)
            log.append("model.finished", message=message_record(AssistantMessage("", (call,))), tokens=3)
        complete = log.path.read_bytes()
        torn = b'{"version": 1, "sess'
        with log.path.open("ab") as stream:
            stream.write(torn)

        def failing_model(_definitions):
            raise RuntimeError("The model client could not be built.")

        # Opening claims the log, but a failure before the first record
        # must leave the torn bytes for a later writer to report.
        with self.assertRaisesRegex(RuntimeError, "could not be built"):
            with open_session(log.path.parent, (), failing_model, restored=restore(log.path, STARTED)):
                self.fail("The model factory should have failed.")
        self.assertEqual(log.path.read_bytes(), complete + torn)
        with open_session(log.path.parent, (), lambda _: nullcontext(object()),
                          restored=restore(log.path, STARTED)) as opening:
            opening.start({"tools": []})
        rows = events_of(log.path)
        self.assertTrue(log.path.read_bytes().startswith(complete + b"{"))
        self.assertEqual([row["event"] for row in rows[3:]], ["tool.batch_recovered", "session.resumed"])
        self.assertEqual(rows[3]["data"]["discarded_tail_bytes"], len(torn))
        self.assertNotIn("discarded_tail_bytes", rows[4]["data"])
        self.assertIsNone(restore(log.path, STARTED).torn_tail)

    def test_picker_matches_resume_and_full_id_reads_only_one_log(self):
        directory = self.root / "logs"
        (directory / "archive.jsonl").mkdir(parents=True)
        with EventLog(directory) as other:
            other.append("session.started", task="Other", **STARTED)
        with EventLog(directory) as log:
            log.append("session.started", task=None, **STARTED)
            log.append("user.message", text="Cancelled")
            log.append("reply.finished", answer=None, tokens=None)
            log.append("user.message", text="Kept expansion", typed="Kept")
            log.append("reply.finished", answer="Done.", tokens=1)
            log.append("user.message", text="Abandoned")
        with patch.object(sessions, "_records", wraps=sessions._records) as records:
            summary = find_session(directory, STARTED, log.session_id)
            self.assertTrue(summary.still_selectable())
            with patch("wippen.core.sessions.is_hidden", return_value=True):
                self.assertFalse(summary.still_selectable())
            self.assertEqual(records.call_count, 1)
        rebuilt = restore(log.path, STARTED)
        self.assertEqual((summary.title, summary.inputs), (rebuilt.exchanges[0][0], len(rebuilt.exchanges)))
        self.assertEqual({row.path for row in list_sessions(directory, STARTED)}, {log.path, other.path})
        with log.path.open("ab") as stream:
            stream.write(b"{")
        self.assertFalse(summary.still_selectable())

    def test_missing_one_shot_summary_restores_answer_and_tokens_after_repeated_resume(self):
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Hello", **STARTED)
            log.append("turn.started", turn=1, allow_tools=True)
            log.append("model.finished", message=message_record(AssistantMessage("Done.")), tokens=380)
        for _ in range(3):
            restored = restore(log.path, STARTED)
            self.assertEqual((restored.tokens, restored.answer, restored.exchanges), (
                380, "Done.", (("Hello", "Done."),),
            ))
            with EventLog.reopen(log.path, restored.session_id, restored.sequence, restored.read_size,
                                 version=restored.version) as reopened:
                reopened.append("session.resumed", after_sequence=restored.sequence)

    def test_missing_one_shot_summary_keeps_the_last_complete_answer_after_a_failed_stream(self):
        from test_subagents import Session, reply
        from wippen.core.messages import ModelError

        def failed_stream(_on_output, show):
            show("Partial text of a failed stream")
            raise ModelError("The stream ended early.")

        call = ToolCall("c1", "check", {})
        model = Session(reply("Checked the file.", (call,)), failed_stream)
        tool = Tool(ToolDefinition("check", "Check", {"type": "object"}), lambda _: "ok")
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Hello", **STARTED)
            result = run(model, log, self.root, conversation=Conversation.start("Hello"),
                         context_limits=ContextLimits(100_000), max_turns=3, token_budget=None,
                         on_text=lambda _: None, registry=ToolRegistry((tool,)))
        # The process stopped before the one-shot summary was written.
        self.assertEqual((result.stop_reason, result.answer), ("error", "Checked the file."))
        self.assertEqual(restore(log.path, STARTED).answer, result.answer)

    def test_resume_rejects_a_changed_endpoint_without_echoing_either_origin(self):
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Hello", **STARTED, configuration={"endpoint_origin": "https://original.example"})
        with self.assertRaisesRegex(ResumeError, r"^Cannot resume at record 1: The API origin differs"):
            restore(log.path, STARTED | {"configuration": {"endpoint_origin": "https://different.example"}})

    def test_resume_recovers_a_started_tool_once_without_running_it(self):
        first = MockAnthropic(sse("end_turn", text="Got it."))
        started = settings(first, self.root).started
        calls = tuple(ToolCall(call_id, "read_file", {"path": "scores.csv"}) for call_id in ("done", "active", "pending"))
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task=None, **started)
            log.append("user.message", text="Keep this input")
            log.append("turn.started", turn=1, allow_tools=True)
            log.append("model.finished", message=message_record(AssistantMessage("", calls)), tokens=25)
            log.append("tool.started", call_id="done")
            log.append("tool.finished", call_id="done", text="preserved result", is_error=False)
            log.append("tool.started", call_id="active")

        resumed, _ = self.repl(first, "/exit\r", resume="latest")
        self.assertEqual(first.requests, [])
        self.assertEqual(resumed.tokens, 25)
        batch = resumed.conversation.messages[-1]
        self.assertEqual(batch.results[0], ToolResult("done", "preserved result"))
        self.assertEqual(batch.results[1], ToolResult(
            "active", "Interrupted: this call may or may not have run. Check before repeating it.", True,
        ))
        self.assertTrue(batch.results[2].is_error)
        self.assertEqual(resumed.conversation.messages[0].text, "Keep this input")
        self.repl(first, "/exit\r", resume="latest")
        restored = restore(log.path, started)
        self.assertEqual(restored.conversation, resumed.conversation)
        self.assertEqual(restored.tokens, 25)
        rows = events_of(log.path)
        recovered, = [row for row in rows if row["event"] == "tool.batch_recovered"]
        self.assertEqual(recovered["version"], 3)
        self.assertTrue(all(row["version"] == 3 for row in rows[recovered["sequence"] - 1:]))

    def test_completed_tool_effect_survives_a_later_interrupted_generation(self):
        mock = MockAnthropic()
        started = settings(mock, self.root).started
        call = ToolCall("done", "write_file", {"path": "example", "text": "done"})
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task=None, **started)
            log.append("user.message", text="Write once")
            log.append("turn.started", turn=1, allow_tools=True)
            log.append("model.finished", message=message_record(AssistantMessage("", (call,))), tokens=25)
            log.append("tool.started", call_id="done")
            log.append("tool.finished", call_id="done", text="Written", is_error=False)
            log.append("turn.finished", turn=1)
            log.append("turn.started", turn=2, allow_tools=True)
            log.append("model.started", turn=2)

        self.repl(mock, "/exit\r", resume="latest")
        self.repl(mock, "/exit\r", resume="latest")
        restored = restore(log.path, started)
        self.assertEqual(restored.conversation.messages[-1].results, (ToolResult("done", "Written"),))
        self.assertEqual(restored.tokens, 25)
        self.assertEqual(mock.requests, [])
        marker, = [row for row in events_of(log.path) if row["event"] == "input.tool_progress_retained"]
        self.assertEqual((marker["version"], marker["data"]["turn"]), (3, 1))

    def test_legacy_replacement_boundaries_match_master(self):
        fixture = Path(__file__).parent / "fixtures" / "legacy-e5688c7"
        with TemporaryDirectory() as directory:
            root = Path(directory) / "log"
            copytree(fixture, root)
            for name, tokens in (("one-shot", 10), ("interactive", 12)):
                with self.subTest(name=name):
                    restored = restore(root / f"{name}.jsonl", STARTED)
                    self.assertEqual(restored.tokens, tokens)
                    self.assertEqual(restored.version, 2)
                    self.assertIsInstance(restored.conversation.messages[-1], ToolMessage)
                    self.assertIn("Attachment omitted", restored.conversation.messages[-1].results[0].text)
            path = root / "interactive.jsonl"
            # Cut before the old writer's resume. A new writer keeps the
            # completed compaction only by recording a v3 recovery boundary.
            path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
            recovered = restore(path, STARTED)
            self.assertEqual(recovered.conversation.messages[-1].text, "Compacted window")
            with EventLog.reopen(path, recovered.session_id, recovered.sequence, recovered.read_size,
                                 version=recovered.version) as log:
                self.assertTrue(recovered.record_recovery(log))
                log.append("session.resumed", after_sequence=recovered.sequence)
            self.assertEqual(restore(path, STARTED).conversation, recovered.conversation)
            self.assertEqual(events_of(path)[-2]["version"], 3)

    def test_undispatched_calls_are_recovered_and_recorded_wording_is_authoritative(self):
        for task in (None, "Read"):
            for ids in (("first", "second"), ("second", "first"), ("first", "first")):
                with self.subTest(task=task, ids=ids):
                    calls = tuple(ToolCall(key, "read_file", {}) for key in ("first", "second"))
                    with EventLog(self.root / "logs") as log:
                        log.append("session.started", task=task, **STARTED)
                        if task is None:
                            log.append("user.message", text="Read")
                        log.append("turn.started", turn=1, allow_tools=True)
                        log.append("model.finished", message=message_record(AssistantMessage("", calls)), tokens=7)
                    restored = restore(log.path, STARTED)
                    self.assertEqual(tuple(item.call_id for item in restored.interrupted_batch), ("first", "second"))
                    with EventLog.reopen(log.path, restored.session_id, restored.sequence, restored.read_size,
                                         version=restored.version) as reopened:
                        reopened.append("tool.batch_recovered", turn=1, results=[
                            {"call_id": key, "text": "historical wording", "is_error": False} for key in ids
                        ])
                    if ids == ("first", "second"):
                        restored = restore(log.path, STARTED)
                        self.assertEqual(restored.conversation.messages[-1].results,
                                         tuple(ToolResult(key, "historical wording") for key in ids))
                        self.assertEqual(restored.tokens, 7)
                    else:
                        with self.assertRaisesRegex(ResumeError, "Invalid interrupted tool batch"):
                            restore(log.path, STARTED)

    def test_replay_anchors_meter_to_logged_compaction_count(self):
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Read", **STARTED)
            log.append("context.compacted", status="ok", trigger="user", tokens=3, input_tokens_after=44,
                       window={"checkpoint": None, "messages": [message_record(AssistantMessage("Summary"))]})
        restored = restore(log.path, STARTED)
        self.assertEqual(restored.context_meter.last_compaction_tokens, 44)
        self.assertEqual(restored.context_meter.estimate(restored.conversation, (), ""), 44)

    def test_workspace_metadata_alone_does_not_block_resume(self):
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Hello", **STARTED, workspace_roots=[])
        self.assertEqual(restore(log.path, STARTED).conversation, Conversation.start("Hello"))

    def test_malformed_replay_payload_reports_its_sequence(self):
        for event, data in [
            ("tool.finished", {"call_id": "c", "is_error": False}),
            ("model.finished", {"normalized_stop_reason": "completed"}),
            ("model.finished", {"message": {"role": "tool", "results": []}}),
            ("turn.started", {"turn": True, "allow_tools": True}),
            ("tool.loaded", {"definitions": [{"unexpected": "private data"}]}),
            ("context.compacted", {"status": "ok", "window": {
                "checkpoint": None, "messages": [{"role": "tool", "results": [{}]}],
            }}),
            ("context.compacted", {"status": "ok", "window": {
                "checkpoint": None, "messages": [], "restored_tools": [{"unexpected": "private data"}],
            }}),
        ]:
            with self.subTest(event=event, data=data):
                with EventLog(self.root / "logs") as log:
                    log.append("session.started", task="Read.", **STARTED)
                    log.append(event, **data)
                original = log.path.read_bytes()
                with self.assertRaisesRegex(ResumeError, r"record 2\b") as caught:
                    restore(log.path, STARTED)
                self.assertNotIn("private data", str(caught.exception))
                self.assertEqual(log.path.read_bytes(), original)

    def test_picker_skips_invalid_records_without_hiding_a_healthy_session(self):
        with EventLog(self.root / "logs") as good:
            good.append("session.started", task="Keep.", **STARTED)
        with EventLog(self.root / "logs") as bad:
            bad.append("session.started", task="Broken.", **STARTED)
            bad.append("user.message", typed="missing text")
        header, message = bad.path.read_bytes().splitlines(keepends=True)
        for invalid in (message, b"null\n", b"{broken\n"):
            with self.subTest(invalid=invalid):
                bad.path.write_bytes(header + invalid)
                self.assertEqual([s.path for s in list_sessions(self.root / "logs", STARTED)], [good.path])
                with self.assertRaisesRegex(ResumeError, r"record 2\b"):
                    restore(bad.path, STARTED)

    def test_unknown_fields_in_replayed_results_and_definitions_are_ignored(self):
        definition = {"name": "lookup", "description": "Find.", "parameters": {}, "future": 123}
        result = {"call_id": "c", "text": "found", "future": {"metadata": True}}
        call = {"id": "c", "name": "lookup", "arguments": {}}
        assistant = {"role": "assistant", "text": "", "calls": [call], "native": None}
        tool_message = {"role": "tool", "results": [result], "loaded_tools": [definition]}
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Read.", **STARTED)
            log.append("model.finished", message=assistant)
            log.append("tool.finished", **result, is_error=False)
            log.append("tool.loaded", definitions=[definition])
            log.append("turn.finished")
            before_compaction = restore(log.path, STARTED).conversation
            log.append("context.compacted", status="ok", window={
                "messages": [assistant, tool_message], "restored_tools": [definition], "checkpoint": None,
            })
            log.append("future.audit", metadata={"unknown": True})
        expected = ToolDefinition("lookup", "Find.", {})
        after_compaction = restore(log.path, STARTED).conversation
        for window in (before_compaction, after_compaction):
            self.assertEqual(window.messages[-1], ToolMessage((ToolResult("c", "found"),), (expected,)))
        self.assertEqual(after_compaction.restored_tools, (expected,))

    def test_internal_replay_error_is_not_reported_as_a_damaged_record(self):
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Read.", **STARTED)
            log.append("future.audit")
        with patch("wippen.core.sessions.CostLedger.advance", side_effect=TypeError("internal error")):
            with self.assertRaisesRegex(TypeError, "internal error"):
                restore(log.path, STARTED)

    def test_unknown_version_and_role_name_the_value_and_sequence(self):
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Read.", **STARTED)
            log.append("model.finished", message={"role": "future_role"})
        with self.assertRaisesRegex(ResumeError, r"record 2.*future_role"):
            restore(log.path, STARTED)
        rows = events_of(log.path)
        rows[-1]["version"] = 83
        log.path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        with self.assertRaisesRegex(ResumeError, r"version 83.*record 2"):
            restore(log.path, STARTED)

    def test_other_settings_and_child_sessions_are_left_out(self):
        original, _ = self.repl(MockAnthropic(sse("end_turn", text="Hi.")), "Hello.\r/exit\r")
        (path,) = self.logs()
        started = original.settings.started
        self.assertEqual(restore(path, {**started, "system": "Changed instructions."}).started["system"], started["system"])
        self.assertEqual(list_sessions(self.root / "logs", {**started, "model": "other"}), [])
        with EventLog(self.root / "logs") as child:
            child.append("session.started", task="Look.", parent_session_id="x", **started)
        self.assertEqual([s.path for s in list_sessions(self.root / "logs", started)], [path])

    def test_summaries_read_name_branch_cost_and_interruption_from_the_log(self):
        charge = {"currency": "USD", "known_usd": "0.25", "priced_calls": 1, "unpriced_calls": 0}
        with EventLog(self.root / "logs") as named:
            named.append("session.started", task="Fix the login\nwith details", git_branch="main", **STARTED)
            named.append("model.finished", cost=charge, message={"role": "assistant", "text": "Done.", "calls": [], "native": None})
            named.append("session.finished", answer="Done.", stop_reason="exit", tokens=1)
            named.append("session.renamed", name="Login fix")
        with EventLog(self.root / "logs") as crashed:
            crashed.append("session.started", task="Older task", **STARTED)
            crashed.append("session.resumed", after_sequence=1, git_branch="topic", **STARTED)
        with EventLog(self.root / "logs") as other:
            other.append("session.started", task="Other model", **{**STARTED, "model": "other"})
        with EventLog(self.root / "logs") as elsewhere:
            elsewhere.append("session.started", task="Elsewhere", **{**STARTED, "workdir": "/other", "model": "other"})

        by_path = {summary.path: summary for summary in list_sessions(self.root / "logs", STARTED, other_routes=True)}
        self.assertEqual(set(by_path), {named.path, crashed.path, other.path})
        first, second, third = by_path[named.path], by_path[crashed.path], by_path[other.path]
        self.assertEqual((first.label, first.git_branch, first.cost.display(), first.interrupted), ("Login fix", "main", "$0.250000", False))
        # A rename labels the session but does not make it newer.
        self.assertEqual(first.updated, datetime.fromisoformat(events_of(named.path)[2]["time"]))
        self.assertEqual((second.label, second.git_branch, second.interrupted), ("Older task", "topic", True))
        self.assertEqual((third.label, third.git_branch, third.unavailable), ("Other model", None, "started with openai/other"))
        self.assertIsNone(first.unavailable)
        # Without other_routes, and for --continue and --resume ID, only matching sessions count.
        self.assertEqual({s.path for s in list_sessions(self.root / "logs", STARTED)}, {named.path, crashed.path})
        with self.assertRaisesRegex(ResumeError, "No earlier session"):
            find_session(self.root / "logs", STARTED, other.session_id)
        # Older readers replay past the rename.
        self.assertEqual(restore(named.path, STARTED).answer, "Done.")

    def test_a_malformed_name_does_not_hide_the_session(self):
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="Keep me", **STARTED)
            log.append("session.renamed", name=7)
        summary, = list_sessions(self.root / "logs", STARTED)
        self.assertEqual(summary.label, "Keep me")

    def test_a_branch_ignores_processes_recorded_in_its_copied_prefix(self):
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task=None, forked_from_session_id="a" * 32, forked_from_sequence=3,
                       forked_input={"typed": "Draft"}, **STARTED)
            log.append("session.resumed", after_sequence=1, **STARTED)
        summary, = list_sessions(self.root / "logs", STARTED)
        self.assertEqual((summary.label, summary.interrupted), ("Draft", False))

    def test_sessions_for_other_models_do_not_crowd_out_the_ones_that_can_continue(self):
        original, _ = self.repl(MockAnthropic(sse("end_turn", text="Hi.")), "Still here.\r/exit\r")
        for number in range(25):
            with EventLog(self.root / "logs") as other:
                other.append("session.started", task=f"Other {number}.", **{**original.settings.started, "model": "other-model"})
        repl, shown = self.repl(MockAnthropic(), "/resume\r1\r/exit\r")
        self.assertEqual(shown.count("started with anthropic/other-model"), 10)
        self.assertRegex(shown, r"1  just now\s+Still here\.")
        self.assertEqual(repl.conversation.messages[0].text, "Still here.")

    def test_resume_dash_explains_an_archived_previous_session(self):
        mock = MockAnthropic(sse("end_turn", text="A."), sse("end_turn", text="B."))
        new_session = Repl.new_session

        def archive_the_first(repl):
            first = repl.log.path
            new_session(repl)
            archive(first)

        with patch.object(Repl, "new_session", archive_the_first):
            _, shown = self.repl(mock, "First.\r/new\rSecond.\r/resume -\r/exit\r")
        self.assertIn("was archived or deleted", " ".join(shown.split()))

    def test_picker_rows_rename_and_branch_from_real_sessions(self):
        git = self.root / "work" / ".git"
        git.mkdir()
        (git / "HEAD").write_text("ref: refs/heads/feature/login\n", encoding="utf-8")
        mock = MockAnthropic(sse("end_turn", text="Done."))
        first, shown = self.repl(mock, "Fix the login.\r/rename\r/rename   Login \t fix  \r/rename " + "x" * 101 + "\r/exit\r")
        self.assertIn("Give the session a name: /rename NAME", shown)
        self.assertIn("A session name can have at most 100 characters.", shown)
        self.assertEqual(len(mock.requests), 1)
        (login,) = self.logs()
        events = events_of(login)
        self.assertEqual([e["data"] for e in events if e["event"] == "session.renamed"], [{"name": "Login fix"}])
        self.assertEqual(events[0]["data"]["git_branch"], "feature/login")

        (git / "HEAD").write_text("0123456789abcdef0123456789abcdef01234567\n", encoding="utf-8")
        self.repl(MockAnthropic(sse("end_turn", text="Ok.")), "Second task.\r/exit\r")
        crashed = self.logs()[-1]
        self.assertNotIn("git_branch", events_of(crashed)[0]["data"])
        lines = crashed.read_text(encoding="utf-8").splitlines(keepends=True)
        self.assertIn('"session.finished"', lines[-1])
        crashed.write_text("".join(lines[:-1]), encoding="utf-8")
        with EventLog(self.root / "logs") as other:
            other.append("session.started", task="Other model.", **{**first.settings.started, "model": "other-model"})

        (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        _, shown = self.repl(MockAnthropic(), "/resume\r2\r/exit\r")
        rows = [line for line in shown.splitlines() if "Other model." in line or "Second task." in line or "Login fix" in line]
        self.assertEqual(len(rows), 3, shown)
        self.assertRegex(rows[0], r"^\s+·  just now\s+Other model\.\s+· started with anthropic/other-model$")
        self.assertRegex(rows[1], r"^\s+1  just now\s+Second task\.\s+· 1 message · unknown · interrupted$")
        self.assertRegex(rows[2], r"^\s+2  just now\s+Login fix\s+· 1 message · unknown · feature/login$")
        resumed = [e["data"] for e in events_of(login) if e["event"] == "session.resumed"]
        self.assertEqual([data["git_branch"] for data in resumed], ["main"])

    def test_terminal_picker_filters_previews_and_restores(self):
        git = self.root / "work" / ".git"
        git.mkdir()
        (git / "HEAD").write_text("ref: refs/heads/topic-search\n", encoding="utf-8")
        self.repl(MockAnthropic(sse("end_turn", text="First"), sse("end_turn", text="Last\x1b[31m\nreply")),
                  "Original query\r/rename Short name\rNext question\r/exit\r")
        selected, = self.logs()
        (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

        def pick(keys):
            self.repl(MockAnthropic(sse("end_turn", text="Other")), "Unrelated\r/exit\r")
            with patch("wippen.repl.session_picker.terminal_input", return_value=True):
                return self.repl(MockAnthropic(), "/resume\r" + keys + "\r/exit\r")[0]

        for query in ("topic-search", "SHORT", "Original", "2", "\x1b[B"):
            with self.subTest(query=query):
                self.assertEqual(pick(query).conversation.messages[0].text, "Original query")
        with patch("wippen.repl.session_picker.preview", wraps=preview) as read:
            pick("short\x10")
            read.assert_called_once()
            shown = preview(*read.call_args.args)
            self.assertIn("Next question", shown)
            self.assertIn("Last", shown)
            self.assertNotIn("\x1b", shown)
            self.assertNotIn("Original query", shown)
        archive(selected)
        self.assertIsNone(pick("short").conversation)
        with patch("wippen.repl.session_picker.archive", wraps=archive) as unhide:
            self.assertEqual(pick("\x07short").conversation.messages[0].text, "Original query")
            unhide.assert_called_once_with(selected, restore=True)

    def test_terminal_picker_fits_a_narrow_terminal(self):
        with EventLog(self.root / "logs") as log:
            log.append("session.started", task="\u7ec8\u7aef " * 40, git_branch="topic", **STARTED)
            log.append("reply.finished", answer="\u56de\u7b54 words " * 40, tokens=1, stop_reason="end_turn")
        row, = list_sessions(self.root / "logs", STARTED)
        menu = Picker([row])

        def lines(columns):
            screen = menu.screen("Sessions", "enter keeps this session", columns)
            self.assertEqual(any("[SetCursorPosition]" in style for style, _ in screen), not menu.detail)
            return "".join(text for _, text in screen).splitlines()[1:-1]

        for columns in (80, 120):
            listed, = lines(columns)
            self.assertLessEqual(get_cwidth(listed), columns)
            for detail in ("1 message", "topic", "interrupted"):
                self.assertIn(detail, listed)
        menu.detail = preview(row, STARTED)
        for columns in (40, 80):
            shown = lines(columns)
            self.assertLessEqual(max(map(get_cwidth, shown)), columns)
            self.assertIn(menu.detail.splitlines()[-1], "".join(line.removeprefix("  ") for line in shown))

    def test_terminal_picker_cannot_choose_a_different_model(self):
        original, _ = self.repl(MockAnthropic(sse("end_turn", text="Hi.")), "Hello.\r/exit\r")
        with EventLog(self.root / "logs") as other:
            other.append("session.started", task="Incompatible", **{**original.settings.started, "model": "other"})
        with patch("wippen.repl.session_picker.terminal_input", return_value=True):
            repl, shown = self.repl(MockAnthropic(), "/resume\rIncompatible\r/exit\r")
        self.assertIsNone(repl.conversation)
        # The picker kept the current session. It did not try to resume and fail.
        self.assertNotIn("differs from the saved session", shown)

    def test_picker_refuses_answers_that_are_not_row_numbers(self):
        self.repl(MockAnthropic(sse("end_turn", text="Hi.")), "Hello.\r/exit\r")
        for answer in ("\u00b2", "\u2460", "-1", "0", "2", "1.0", "9" * 5000):
            with self.subTest(answer=answer[:8]):
                repl, shown = self.repl(MockAnthropic(), f"/resume\r{answer}\r/exit\r")
                self.assertIn("No session with that number.", shown)
                self.assertIsNone(repl.conversation)
        # Digits typed with a full-width input method still work.
        repl, _ = self.repl(MockAnthropic(), "/resume\r\uff11\r/exit\r")
        self.assertEqual(repl.conversation.messages[0].text, "Hello.")

    def test_a_damaged_worktree_pointer_does_not_stop_a_session_from_starting(self):
        (self.root / "work" / ".git").write_bytes(b"gitdir: a\x00b\n")
        self.repl(MockAnthropic(sse("end_turn", text="Hi.")), "Hello.\r/exit\r")
        log, = self.logs()
        self.assertNotIn("git_branch", events_of(log)[0]["data"])
        self.assertEqual(events_of(log)[-1]["event"], "session.finished")

    def test_picker_explains_when_no_listed_session_can_continue(self):
        original, _ = self.repl(MockAnthropic(sse("end_turn", text="Hi.")), "Hello.\r/exit\r")
        with EventLog(self.root / "logs") as other:
            other.append("session.started", task="Other model.", **{**original.settings.started, "model": "other-model"})
        (self.logs()[0]).unlink()
        _, shown = self.repl(MockAnthropic(), "/resume\r/exit\r")
        self.assertIn("started with anthropic/other-model", shown)
        self.assertIn("None of these can continue with the current provider and model.", shown)
        self.assertNotIn("number to resume", shown)

    def test_resume_dash_toggles_between_the_last_two_sessions(self):
        mock = MockAnthropic(*(sse("end_turn", text=text) for text in ("A.", "B.", "A2.", "B2.")))
        _, shown = self.repl(mock, (
            "/resume -\r/new\r/resume -\rFirst.\r/new\rSecond.\r/resume -\rBack in first.\r"
            "/resume -\rBack in second.\r/exit\r"
        ))
        self.assertIn("There is no previous session to return to.", shown)
        self.assertIn("The previous session cannot be resumed: it has no messages, was archived or deleted, "
                      "or another process has it open.", " ".join(shown.split()))
        texts = {
            tuple(e["data"]["text"] for e in events_of(path) if e["event"] == "user.message") for path in self.logs()
        }
        self.assertEqual(texts, {(), ("First.", "Back in first."), ("Second.", "Back in second.")})

    def test_nothing_to_continue_starts_a_new_session(self):
        _, shown = self.repl(MockAnthropic(), "/exit\r", resume="latest")
        self.assertIn("There is no earlier session for this directory and model. Starting a new session.", shown)


class CurrentBranchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def head(self, git_dir, text):
        git_dir.mkdir(parents=True, exist_ok=True)
        (git_dir / "HEAD").write_text(text, encoding="utf-8")

    def test_reads_the_branch_from_a_checkout_and_a_linked_worktree(self):
        self.head(self.root / "repo" / ".git", "ref: refs/heads/main\n")
        (self.root / "repo" / "src" / "deep").mkdir(parents=True)
        self.assertEqual(current_branch(self.root / "repo" / "src" / "deep"), "main")
        self.head(self.root / "repo" / ".git" / "worktrees" / "wt", "ref: refs/heads/feature/x\n")
        (self.root / "wt").mkdir()
        (self.root / "wt" / ".git").write_text("gitdir: ../repo/.git/worktrees/wt\n", encoding="utf-8")
        self.assertEqual(current_branch(self.root / "wt"), "feature/x")

    def test_detached_reftable_malformed_and_special_heads_give_none(self):
        work = self.root / "repo"
        for text in ("0123456789abcdef0123456789abcdef01234567\n", "ref: refs/heads/.invalid\n",
                     "ref: refs/heads/a\x1b[31mb\n", "ref: refs/heads/a\u202eb\n", "ref: refs/heads/\n", "ref: refs/tags/v1\n", "x" * 5000):
            with self.subTest(text=text[:40]):
                self.head(work / ".git", text)
                self.assertIsNone(current_branch(work))
        if hasattr(os, "mkfifo"):
            (work / ".git" / "HEAD").unlink()
            os.mkfifo(work / ".git" / "HEAD")
            # A FIFO would block a plain open() until a writer appears.
            self.assertIsNone(current_branch(work))
        (self.root / "bad").mkdir()
        for pointer in (b"not a pointer\n", b"gitdir: a\x00b\n", b"gitdir: \xff\n", b"gitdir: \n", b""):
            with self.subTest(pointer=pointer):
                (self.root / "bad" / ".git").write_bytes(pointer)
                self.assertIsNone(current_branch(self.root / "bad"))
        (self.root / "dangling").mkdir()
        (self.root / "dangling" / ".git").write_text("gitdir: missing\n", encoding="utf-8")
        self.assertIsNone(current_branch(self.root / "dangling"))

    def test_age_is_coarse_and_falls_back_to_the_date(self):
        now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        cases = [(timedelta(seconds=5), "just now"), (timedelta(minutes=3), "3 min ago"), (timedelta(hours=5), "5 h ago"),
                 (timedelta(days=2), "2 d ago"), (timedelta(days=30), "2026-11-05"), (timedelta(seconds=-30), "just now")]
        for delta, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(_age(now - delta, now), expected)


class CliTests(unittest.TestCase):
    def test_explicit_resume_from_another_directory_uses_saved_workspace(self):
        temporary, root = workspace()
        self.addCleanup(temporary.cleanup)
        original = MockAnthropic(sse("end_turn", text="First."))
        resumed = MockAnthropic(sse("end_turn", text="Second."))
        args = ["--log-dir", str(root / "logs")]
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key", "XDG_CONFIG_HOME": str(root)}, clear=True),
            patch.object(cli, "load_dotenv"),
            patch("anthropic.Anthropic", side_effect=[original.client, resumed.client]),
            patch("wippen.repl.session.TerminalDisplay"), patch("wippen.repl.session.PromptSession") as prompt,
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            prompt.return_value.prompt.side_effect = ["First request", "/exit"]
            self.assertEqual(cli_main([*args, "--provider", "anthropic", "--workdir", str(root / "work")]), 0)
            (path,) = (root / "logs").glob("*.jsonl")
            config = root / "wippen"
            config.mkdir()
            (config / "config.json").write_text(json.dumps({"provider": "gemini", "model": "configured-alternative"}))
            prompt.return_value.prompt.side_effect = ["Second request", "/exit"]
            with patch.object(sessions, "_session_summary", wraps=sessions._session_summary) as summarize:
                self.assertEqual(cli_main([*args, "--provider", "anthropic", "--workdir", str(root),
                                           "--resume", path.stem[:8]]), 0)
                self.assertEqual(summarize.call_count, 1)
            self.assertEqual(resumed.requests[0]["model"], original.requests[0]["model"])
        self.assertIn("resuming in", stderr.getvalue())
        self.assertEqual(resumed.requests[0]["messages"][:1], original.requests[0]["messages"])
        self.assertEqual({row["session_id"] for row in events_of(path)}, {path.stem})
    def test_global_prefix_prefers_unique_current_directory_and_reports_missing_saved_directory(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            logs = root / "logs"
            home = root / "active"
            home.mkdir()
            other = root / "removed"
            for suffix, workdir in (("here", home), ("there", other)):
                log = EventLog(logs)
                log.session_id = f"matching-{suffix}"
                log.path = logs / f"{log.session_id}.jsonl"
                with log:
                    log.append("session.started", task="fixture", **(STARTED | {"workdir": str(workdir)}))
            self.assertEqual(find_session(logs, None, "matching-", preferred_workdir=home).session_id, "matching-here")
            with self.assertRaisesRegex(ResumeError, "More than one"):
                find_session(logs, None, "matching-", preferred_workdir=root)
            for flags, expected in (
                (["--resume", "matching-there"], "saved working directory"),
                (["--resume", "matching-here", "--provider", "gemini"], "provider differs"),
                (["--resume", "matching-here", "--preset", "kimi"], "preset differs"),
                (["--resume", "matching-here", "--model", "other"], "model differs"),
            ):
                with self.subTest(flags=flags), patch("sys.stderr", new_callable=io.StringIO) as err, self.assertRaises(SystemExit):
                    cli_main(["--workdir", str(home), "--log-dir", str(logs), *flags])
                self.assertIn(expected, err.getvalue())

    def test_double_resume_sends_the_committed_prefix_after_an_abandoned_input(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        original = MockAnthropic(sse("end_turn", text="A reply"), sse("end_turn", text="B reply"))
        first = MockAnthropic(sse("end_turn", text="C reply"))
        second = MockAnthropic(sse("end_turn", text="D reply"))
        args = ["--provider", "anthropic", "--workdir", str(root / "work"), "--log-dir", str(root / "logs")]
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key", "XDG_CONFIG_HOME": str(root)}, clear=True),
            patch.object(cli, "load_dotenv"),
            patch("anthropic.Anthropic", side_effect=[original.client, first.client, second.client]),
            patch("wippen.repl.session.TerminalDisplay"), patch("wippen.repl.session.PromptSession") as prompt,
        ):
            prompt.return_value.prompt.side_effect = ["A", "B (abandoned)", "/exit"]
            self.assertEqual(cli_main(args), 0)
            (path,) = (root / "logs").glob("*.jsonl")
            rows = events_of(path)
            # Simulate process loss after B was billed and before the REPL committed its reply.
            last_model = max(i for i, row in enumerate(rows) if row["event"] == "model.finished")
            crashed_log = b"".join(path.read_bytes().splitlines(keepends=True)[:last_model + 1])
            path.write_bytes(crashed_log)

            prompt.return_value.prompt.side_effect = ["C", "/exit"]
            self.assertEqual(cli_main([*args, "--continue"]), 0)
            prompt.return_value.prompt.side_effect = ["D", "/exit"]
            self.assertEqual(cli_main([*args, "--resume", rows[0]["session_id"]]), 0)

        first_resume, second_resume = first.requests[0]["messages"], second.requests[0]["messages"]
        self.assertEqual([msg["content"] for msg in first_resume if msg["role"] == "user"], ["A", "C"])
        self.assertEqual(second_resume[:len(first_resume)], first_resume)
        self.assertEqual([msg["content"] for msg in second_resume if msg["role"] == "user"], ["A", "C", "D"])
        self.assertTrue(path.read_bytes().startswith(crashed_log))
        restored = restore(path, rows[0]["data"])
        self.assertEqual(restored.exchanges, (("A", "A reply"), ("C", "C reply"), ("D", "D reply")))
        self.assertEqual(restored.cost.priced_calls + restored.cost.unpriced_calls, 4)
        self.assertEqual(restored.tokens, 100)  # B is rolled back, but its billed tokens still count.

    def test_changed_instructions_extend_the_recorded_request_and_keep_cache_and_output_options(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        original = MockAnthropic(sse("end_turn", text="First answer"))
        resumed = MockAnthropic(sse("end_turn", text="Second answer"))
        again = MockAnthropic(sse("end_turn", text="Third answer"))
        work = root / "work"
        agents = work / "AGENTS.md"
        agents.write_text("Use the original constraint.", encoding="utf-8")
        args = ["--provider", "anthropic", "--workdir", str(work), "--log-dir", str(root / "logs")]
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key", "XDG_CONFIG_HOME": str(root)}, clear=True),
            patch.object(cli, "load_dotenv"),
            patch("anthropic.Anthropic", side_effect=[original.client, resumed.client, again.client]),
            patch("wippen.repl.session.TerminalDisplay"), patch("wippen.repl.session.PromptSession") as prompt,
        ):
            prompt.return_value.prompt.side_effect = ["First", "/exit"]
            self.assertEqual(cli_main([*args, "--anthropic-prompt-cache", "--max-output-tokens", "1300"]), 0)
            agents.write_text("Use the revised constraint.", encoding="utf-8")
            prompt.return_value.prompt.side_effect = ["Second", "/exit"]
            self.assertEqual(cli_main([*args, "--continue", "--no-anthropic-prompt-cache"]), 0)
            prompt.return_value.prompt.side_effect = ["Third", "/exit"]
            self.assertEqual(cli_main([*args, "--continue"]), 0)

        before, after = original.requests[0], resumed.requests[0]
        for key in ("system", "tools", "cache_control", "max_tokens"):
            self.assertEqual(json.dumps(before[key]), json.dumps(after[key]), key)
        self.assertEqual(json.dumps(before["messages"]), json.dumps(after["messages"][:len(before["messages"])]))
        self.assertIn("Use the revised constraint.", json.dumps(after["messages"]))
        self.assertEqual(json.dumps(again.requests[0]["messages"]).count("Use the revised constraint."), 1)
        (path,) = (root / "logs").glob("*.jsonl")
        self.assertEqual([row["event"] for row in events_of(path)].count("workspace.instructions_updated"), 1)

    def test_continue_and_resume_open_the_repl(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        for flags, expected in ((["--continue"], "latest"), (["--resume"], "pick"), (["--resume", "ab12"], "ab12")):
            with (
                self.subTest(flags=flags),
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}, clear=True),
                patch.object(cli, "load_dotenv"),
                patch("wippen.repl.session.Repl") as repl,
            ):
                repl.return_value.run.return_value = 0
                self.assertEqual(cli_main(["--provider", "anthropic", "--workdir", str(root / "work"), *flags]), 0)
                repl.return_value.run.assert_called_once_with(resume=expected)
        with patch("sys.stderr", io.StringIO()) as stderr, self.assertRaises(SystemExit):
            cli_main(["--provider", "anthropic", "--continue", "Do it."])
        self.assertIn("leave out the task", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
