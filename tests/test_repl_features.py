import io
import json
import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from threading import Timer
from unittest.mock import Mock, patch

import anthropic
import httpx2
from PIL import Image
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput

from test_repl import approval_keys, events_of, workspace
from catalog_fixture import cli_main
from wippen import cli
from wippen.providers.anthropic_messages import AnthropicSession
from wippen.tools.builtins import builtin_registry
from wippen.core.context import ContextLimits, ContextPolicy
from wippen.core.events import EventLog
from wippen.tools.attachments import read_attachment
from wippen.tools.extensions import CommandCatalog
from wippen.core.messages import FINAL_TURN, AssistantMessage, ToolCall, message_record
from wippen.tools.references import expand_references
from wippen.repl.session import DREAM_JOIN_SECONDS, CurrentLog, Repl, ReplSettings
from wippen.repl.interaction import Command
from wippen.repl.features import ReferenceSource, connect_features
from wippen.core.sessions import restore
from wippen.tools.workspace import Workspace


def sse(stop_reason, *, text=None, tool=None):
    """One Anthropic stream with a text block or a call to any tool."""
    if tool is None:
        block, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": text}
    else:
        call_id, name, arguments = tool
        block = {"type": "tool_use", "id": call_id, "name": name, "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}
    events = [
        {"type": "message_start", "message": {
            "id": "msg", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 20, "output_tokens": 0},
        }},
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None},
         "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=body)


def dream_worker(*, committing=False, alive_for=2, join_error=None, abandons=True):
    """A dream whose worker stays alive for `alive_for` joins, and the join timeouts it was given."""
    dream = Mock()
    dream.cancel_if_idle.return_value = False
    dream.committing = committing
    dream.abandon.return_value = abandons
    joins = []

    def join(timeout=None):
        joins.append(timeout)
        if join_error is not None and len(joins) == 1:
            raise join_error

    dream.worker.join.side_effect = join
    dream.worker.is_alive.side_effect = lambda: len(joins) < alive_for
    return dream, joins


class FeatureRepl(unittest.TestCase):
    """Builds the REPL the way the CLI does, with built-in tools and a mocked provider."""

    def setUp(self):
        directory, self.root = workspace()
        self.addCleanup(directory.cleanup)
        (self.root / "commands").mkdir()
        (self.root / "commands" / "greet.md").write_text("Say hello to $ARGUMENTS.", encoding="utf-8")
        (self.root / "extra").mkdir()
        (self.root / "extra" / "notes.md").write_text("Extra notes.", encoding="utf-8")

    def run_repl(self, keys, *responses, resume=None, approvals=(), on_start=None):
        requests = []
        queue = iter(responses)

        def reply(request):
            if request.url.path == "/v1/messages/count_tokens":
                return httpx2.Response(200, json={"input_tokens": 250})
            requests.append(json.loads(request.content))
            return next(queue)

        client = anthropic.Anthropic(
            api_key="test-key", base_url="http://tapedeck.test", max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(reply)),
        )
        space = Workspace(self.root / "work")
        current = CurrentLog()
        registry, todos = builtin_registry(space, current)

        def new_session():
            return AnthropicSession(client, "claude-haiku-5-5", "Answer briefly.", 4096, tools=registry.definitions)

        started = {
            "workdir": str(space.primary), "provider": "anthropic", "preset": None, "model": "claude-haiku-5-5",
            "system": "Answer briefly.", "tools": list(new_session().tools), "final_turn_prompt": FINAL_TURN,
        }
        shown = io.StringIO()
        with create_pipe_input() as keyboard, approval_keys(keyboard.send_text, *approvals):
            keyboard.send_text(keys)
            repl = Repl(
                ReplSettings(
                    new_session=new_session, log_dir=self.root / "logs", workdir=space.primary, started=started,
                    limits=ContextLimits(1_000_000), max_turns=4, token_budget=100_000, policy=ContextPolicy(),
                    model="claude-haiku-5-5", protocol="anthropic", instructions="none", registry=registry,
                    current_log=current, prepare_input=lambda text: expand_references(space, text), on_start=on_start,
                ),
                input=keyboard, output=DummyOutput(), display_output=PlainTextOutput(shown),
            )
            connect_features(repl, workspace=space, todos=todos, commands=CommandCatalog([self.root / "commands"]))
            self.assertEqual(repl.run(resume=resume), 0)
        return repl, space, requests, shown.getvalue()

    def logs(self):
        return sorted((self.root / "logs").glob("*.jsonl"), key=lambda path: events_of(path)[0]["time"])

    def test_quit_forms_offer_to_wait_for_inflight_dreaming(self):
        for keys, wait, interrupted in (("/quit\r", False, False), ("\x03\x03", True, False),
                                         ("/settings\r", True, True), ("\x04", True, False)):
            with self.subTest(keys=keys):
                dream, joins = dream_worker(join_error=KeyboardInterrupt if interrupted else None)

                def start(repl):
                    repl.dream_run = dream
                    repl.add_command(Command("settings", "relaunch", lambda session, _: session.quit()))

                # The question uses the session's own input, under the output.
                _, _, _, shown = self.run_repl(keys, on_start=start, approvals=("w" if wait else "a",))
                self.assertIn("Dreaming is in progress", shown)
                self.assertEqual(joins, ([DREAM_JOIN_SECONDS] * (1 if interrupted else 2)) if wait else [])
                self.assertEqual(dream.abandon.called, not wait or interrupted)
                self.assertEqual("Press Ctrl+C to abandon" in shown, wait)

    def test_waiting_for_dreaming_joins_in_short_slices_and_shows_the_time(self):
        # A blocking join cannot be interrupted on Windows before Python 3.14.
        dream, joins = dream_worker(alive_for=12)
        clock = iter(range(100))

        def start(repl):
            repl.dream_run = dream
            repl._clock = lambda: next(clock)

        _, _, _, shown = self.run_repl("/quit\r", on_start=start, approvals=("\r",))
        self.assertEqual(joins, [DREAM_JOIN_SECONDS] * 12)
        self.assertIn("still waiting · 5 s", shown)
        self.assertIn("still waiting · 10 s", shown)
        dream.abandon.assert_not_called()

    def test_a_reply_that_has_arrived_is_saved_without_asking_even_after_ctrl_c(self):
        dream, joins = dream_worker(committing=True, alive_for=3, join_error=KeyboardInterrupt, abandons=False)
        _, _, _, shown = self.run_repl("/quit\r", on_start=lambda repl: setattr(repl, "dream_run", dream))
        self.assertNotIn("Dreaming is in progress", shown)
        self.assertIn("Saving the dreaming result.", shown)
        dream.abandon.assert_called_once_with()
        self.assertEqual(joins, [DREAM_JOIN_SECONDS] * 3)

    def test_abandoning_after_the_reply_arrived_waits_for_the_commit(self):
        dream, joins = dream_worker(abandons=False)
        _, _, _, shown = self.run_repl("/quit\r", on_start=lambda repl: setattr(repl, "dream_run", dream),
                                       approvals=("a",))
        dream.abandon.assert_called_once_with()
        self.assertEqual(joins, [DREAM_JOIN_SECONDS] * 2)

    def test_the_dreaming_question_closes_when_the_request_ends(self):
        dream = Mock()
        dream.cancel_if_idle.return_value = False
        dream.committing = False
        checks = []
        # The worker ends while the question is open and nobody has answered.
        dream.worker.is_alive.side_effect = lambda: checks.append(1) or len(checks) < 3
        late_answer = []

        def start(repl):
            repl.dream_run = dream
            # A question that stayed open would take this stale answer instead of hanging.
            late_answer.append(Timer(10, repl._input.send_text, ("a",)))
            late_answer[0].start()

        try:
            _, _, _, shown = self.run_repl("/quit\r", on_start=start, approvals=("",))
        finally:
            late_answer[0].cancel()
        self.assertIn("The dreaming request has finished.", shown)
        dream.abandon.assert_not_called()
        dream.worker.join.assert_not_called()

    def test_interactive_repeated_failures_stop_or_continue_and_replay_on_resume(self):
        for answer, continues in (("c", True), ("s", False), ("\r", False), ("\x03", False)):
            with self.subTest(answer=answer):
                replies = [sse("tool_use", tool=(f"read-{number}", "read_file", {"path": "missing.txt"}))
                           for number in range(1, 4)]
                if continues:
                    replies.append(sse("end_turn", text="Continuing after the error."))
                # The prompt reads the session's own input, under the errors it asks about.
                repl, _, requests, shown = self.run_repl("Read a missing file.\r", *replies,
                                                         approvals=(answer + "/quit\r",))
                self.assertEqual(shown.count("Continue this message?"), 1)
                self.assertIn('read_file {"path": "missing.txt"}', shown)
                error = events_of(self.logs()[-1])
                error, = {row["data"]["text"] for row in error if row["event"] == "tool.finished"}
                self.assertIn(f"last error: {error.splitlines()[0]}", shown)
                self.assertEqual(len(requests), 4 if continues else 3)
                self.assertEqual("stopped after repeated tool failures" in shown, not continues)
                path = self.logs()[-1]
                self.assertEqual(restore(path, repl.settings.started).conversation, repl.conversation)
                _, _, resumed, shown = self.run_repl("Continue from the recorded results.\r/quit\r",
                                                     sse("end_turn", text="Resumed."), resume=path.stem)
                self.assertNotIn("Continue this message?", shown)
                self.assertEqual(len(resumed), 1)
                blocks = [block for message in resumed[0]["messages"] for block in message["content"]
                          if isinstance(block, dict) and block.get("type") == "tool_result"]
                self.assertEqual([block["tool_use_id"] for block in blocks], ["read-1", "read-2", "read-3"])
                event, = [row["data"] for row in events_of(path) if row["event"] == "tool.repeat_failure"]
                self.assertEqual((event["failures"], event["decision"], event["source"]),
                                 (3, "continue" if continues else "stop", "user"))

    def test_audit_reads_a_log_written_before_the_audit_fields_after_resume(self):
        seed, *_ = self.run_repl("/exit\r")
        write = ToolCall("legacy-write", "write_file", {"path": "notes.txt", "text": "hi\n"})
        shell = ToolCall("legacy-shell", "run_command", {"command": "curl https://example.test"})
        # Every record has the shape written before the audit fields existed:
        # approvals without a tool name or decision source, results without a
        # failure category and connections without an actor.
        with EventLog(self.root / "logs") as old:
            old.append("session.started", **(seed.settings.started | {"task": None, "interactive": True}))
            old.append("user.message", turn=1, text="Write notes and fetch the page.")
            old.append("turn.started", turn=1, allow_tools=True)
            old.append("model.finished", turn=1, stop_reason="tool_use", tokens=25,
                       message=message_record(AssistantMessage("", (write, shell))))
            old.append("tool.started", turn=1, call_id=write.id, name=write.name, arguments=write.arguments)
            old.append("tool.approval", turn=1, call_id=write.id, approved=False, by="user", reason="synthetic private text")
            old.append("tool.finished", turn=1, status="completed", elapsed_ns=1, call_id=write.id, is_error=True,
                       text="Tool was not approved and was not executed. Reason: synthetic private text")
            old.append("tool.started", turn=1, call_id=shell.id, name=shell.name, arguments=shell.arguments)
            old.append("tool.approval", turn=1, call_id=shell.id, approved=True, by="user", scope="once")
            old.append("network.connection", call_id=shell.id, host="example.test", port=443, outcome="address_denied")
            old.append("tool.finished", turn=1, status="completed", elapsed_ns=1, call_id=shell.id, is_error=False,
                       text="Exit code: 6\n")
            old.append("turn.finished", turn=1)
            old.append("turn.started", turn=2, allow_tools=True)
            old.append("model.finished", turn=2, stop_reason="end_turn", tokens=25,
                       message=message_record(AssistantMessage("Not written.")))
            old.append("turn.finished", turn=2)
            old.append("reply.finished", answer="Not written.", stop_reason="end_turn", tokens=50)
            old.append("session.finished", answer="Not written.", stop_reason="exit", tokens=50)
        _, _, requests, shown = self.run_repl("/audit\r/exit\r", resume=old.session_id)
        self.assertEqual(requests, [])
        self.assertIn("resumed session", shown)
        self.assertIn("Previous approvals do not grant access", shown)
        self.assertIn("#6 legacy-write · write_file · denied by user (legacy)", shown)
        self.assertIn("#9 legacy-shell · run_command · allowed by user (legacy)", shown)
        self.assertIn("#10 legacy-shell · example.test:443 · address_denied by unknown actor", shown)
        self.assertNotIn("synthetic private text", shown)
        self.assertNotIn("Exit code", shown)

    def test_bracketed_paste_and_dropped_paths_attach_to_the_next_message(self):
        root = self.root / "work"
        with Image.new("RGB", (3, 4)) as image:
            image.save(root / "figure one.png")
        (root / "readme.pdf").write_bytes(b"%PDF-1.4\nfixture")
        _, _, requests, _ = self.run_repl(
            "\x1b[200~figure\\ one.png\x1b[201~readme.pdf\rReview both files.\r/exit\r",
            sse("end_turn", text="Done."),
        )
        parts = requests[0]["messages"][-1]["content"]
        self.assertEqual([part["type"] for part in parts], ["text", "image", "document"])
        self.assertEqual(parts[0]["text"], "Review both files.")
        self.assertEqual(len(requests), 1)
        user = next(row for row in events_of(self.logs()[0]) if row["event"] == "user.message")
        self.assertEqual(user["version"], 2)
        self.assertEqual([part["type"] for part in user["data"]["content_blocks"]], ["text", "image", "pdf"])

    def test_image_paste_keys_without_an_image_type_nothing_and_do_not_quote_the_next_key(self):
        for name, key in (("ctrl+v", "\x16"), ("alt+v", "\x1bv")):
            with self.subTest(name), patch("wippen.repl.session.clipboard_image", return_value=None):
                _, _, requests, _ = self.run_repl(
                    f"Discard me{key}\x03Plain{key} text.\r/exit\r", sse("end_turn", text="Done."),
                )
                self.assertEqual(requests[0]["messages"][-1]["content"], "Plain text.")

    def test_alt_v_attaches_the_clipboard_image(self):
        path = self.root / "work" / "capture.png"
        with Image.new("RGB", (3, 4)) as image:
            image.save(path)
        with patch("wippen.repl.session.clipboard_image", return_value=read_attachment(path)):
            _, _, requests, _ = self.run_repl(
                "Review \x1bvthis.\r/exit\r", sse("end_turn", text="Done."),
            )
        parts = requests[0]["messages"][-1]["content"]
        self.assertEqual([part["type"] for part in parts], ["text", "image"])
        self.assertEqual(parts[0]["text"], "Review this.")

    def test_clipboard_and_screenshot_are_staged_with_session_scope(self):
        path = self.root / "work" / "capture.png"
        with Image.new("RGB", (3, 4)) as image:
            image.save(path)
        block = read_attachment(path)
        with (
            patch("wippen.repl.session.clipboard_image", return_value=block),
            patch("wippen.repl.features.screenshot", return_value=block),
        ):
            _, _, requests, _ = self.run_repl(
                "/screenshot\r/new\r\x16Review the paste.\r/exit\r", sse("end_turn", text="Done."),
            )
        parts = requests[0]["messages"][-1]["content"]
        self.assertEqual([part["type"] for part in parts], ["text", "image"])
        self.assertEqual(parts[0]["text"], "Review the paste.")
        self.assertEqual(len(self.logs()), 2)

    def test_an_unattributed_http_refusal_can_withdraw_and_retry_after_removing_reference(self):
        (self.root / "work" / "readme.pdf").write_bytes(b"%PDF-1.4\nfixture")
        refusal = httpx2.Response(400, json={"error": {"type": "invalid_request_error", "message": "invalid input"}})
        repl, _, requests, shown = self.run_repl(
            "Review @readme.pdf.\ry\r\x15Review the notes.\r/exit\r", refusal, sse("end_turn", text="Text only."),
        )
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1]["messages"], [{"role": "user", "content": "Review the notes."}])
        self.assertIn("The message was not added.", shown)
        rows = events_of(self.logs()[0])
        submitted = next(row for row in rows if row["event"] == "user.message")
        withdrawal = next(row for row in rows if row["data"].get("input_disposition") == "withdrawn")
        self.assertEqual(withdrawal["data"]["input_sequence"], submitted["sequence"])
        reopened = restore(self.logs()[0], repl.settings.started)
        self.assertEqual(reopened.conversation, repl.conversation)
        self.assertEqual(reopened.exchanges, (("Review the notes.", "Text only."),))

    def test_an_unattributed_http_refusal_keeps_the_input_when_user_declines(self):
        (self.root / "work" / "readme.pdf").write_bytes(b"%PDF-1.4\nfixture")
        refusal = httpx2.Response(400, json={"error": {"type": "invalid_request_error", "message": "invalid input"}})
        repl, _, requests, _ = self.run_repl("Review @readme.pdf.\r\r/exit\r", refusal)
        self.assertEqual(len(requests), 1)
        self.assertTrue(repl.conversation.messages[0].content_blocks)
        rows = events_of(self.logs()[0])
        self.assertFalse(any(row["data"].get("input_disposition") for row in rows))

    def test_slash_resume_validates_hook_state_before_switching_sessions(self):
        seed, _, _, _ = self.run_repl("/exit\r")
        message = {"role": "user", "kind": "input", "text": "directory added"}
        for event, data in (
            ("tool.loaded", {"definitions": [{}]}),
            ("todo.updated", {"items": [{"text": "private data"}]}),
            ("todo.updated", {"items": [{"text": "private data", "status": "invalid"}]}),
            ("workspace.directory_added", {"root": {"path": [], "load_config": False, "read_only": False},
                                           "message": message}),
            ("workspace.directory_added", {"root": {"path": "/private", "read_only": False}, "message": message}),
        ):
            with self.subTest(event=event, data=data):
                with EventLog(self.root / "logs") as bad:
                    bad.append("session.started", **(seed.settings.started | {"task": "Broken."}))
                    bad.append(event, **data)
                before = bad.path.read_bytes()
                repl, _, requests, shown = self.run_repl(
                    f"First.\r/resume {bad.session_id}\rContinue.\r/exit\r",
                    sse("end_turn", text="First."), sse("end_turn", text="Still here."),
                )
                self.assertIn("record 2", shown)
                self.assertNotIn("private data", shown)
                self.assertEqual(repl.answer, "Still here.")
                self.assertEqual(requests[-1]["messages"][0]["content"], "First.")
                self.assertEqual(bad.path.read_bytes(), before)

    def test_tools_ask_before_writing_and_keep_the_todo_list(self):
        todo = {"items": [{"text": "write the notes", "status": "completed"}]}
        repl, _, _, shown = self.run_repl(
            "Make notes.\r",
            sse("tool_use", tool=("t1", "update_todos", todo)),
            sse("tool_use", tool=("w1", "write_file", {"path": "notes.txt", "text": "hi\n"})),
            sse("end_turn", text="Done."),
            approvals=("y/todo\r/exit\r",),
        )
        self.assertEqual((self.root / "work" / "notes.txt").read_text(encoding="utf-8"), "hi\n")
        self.assertIn("? Write a file?", shown)
        self.assertIn("creates or replaces the whole file with 1 line", shown)
        self.assertIn("✓ write the notes", shown)
        events = events_of(self.logs()[0])
        approval, = [e["data"] for e in events if e["event"] == "tool.approval"]
        self.assertEqual((approval["approved"], approval["by"]), (True, "user"))
        self.assertEqual([e["data"]["items"] for e in events if e["event"] == "todo.updated"], [todo["items"]])

    def test_log_distinguishes_fresh_and_remembered_grants(self):
        # A file grant covers the path, so new contents for the same file reuse it.
        _, _, _, shown = self.run_repl(
            "Write the files.\r",
            sse("tool_use", tool=("a", "write_file", {"path": "a.txt", "text": "once"})),
            sse("tool_use", tool=("b", "write_file", {"path": "b.txt", "text": "first"})),
            sse("tool_use", tool=("c", "write_file", {"path": "b.txt", "text": "again"})),
            sse("end_turn", text="Done."),
            approvals=("y", "s/exit\r"),
        )
        self.assertEqual(shown.count("? Write a file?"), 2)
        self.assertEqual((self.root / "work" / "b.txt").read_text(), "again")
        approvals = [e["data"] for e in events_of(self.logs()[0]) if e["event"] == "tool.approval"]
        self.assertEqual(
            [(a["call_id"], a["by"], a["approved"], a.get("scope")) for a in approvals],
            [("a", "user", True, "once"), ("b", "user", True, "session"), ("c", "user", True, "remembered_session")],
        )

    def test_a_command_grant_does_not_carry_over_to_another_directory(self):
        for name in ("one", "two"):
            (self.root / "work" / name).mkdir()
        _, _, _, shown = self.run_repl(
            "Run it.\r",
            sse("tool_use", tool=("a", "run_command", {"command": "true", "cwd": "one"})),
            sse("tool_use", tool=("b", "run_command", {"command": "true", "cwd": "one"})),
            sse("tool_use", tool=("c", "run_command", {"command": "true", "cwd": "two"})),
            sse("end_turn", text="Done."),
            approvals=("s", "y/exit\r"),
        )
        self.assertEqual(shown.count("? Run a shell command?"), 2)
        approvals = [e["data"] for e in events_of(self.logs()[0]) if e["event"] == "tool.approval"]
        self.assertEqual(
            [(a["call_id"], a["by"], a["approved"], a.get("scope")) for a in approvals],
            [("a", "user", True, "session"), ("b", "user", True, "remembered_session"), ("c", "user", True, "once")],
        )

    def test_a_denied_write_returns_the_reason_to_the_model_and_log(self):
        _, _, requests, _ = self.run_repl(
            "Make notes.\r",
            sse("tool_use", tool=("w1", "write_file", {"path": "notes.txt", "text": "hi\n"})),
            sse("end_turn", text="Understood."),
            approvals=("nKeep the workspace clean.\r/exit\r",),
        )
        self.assertFalse((self.root / "work" / "notes.txt").exists())
        events = events_of(self.logs()[0])
        approval, = [e["data"] for e in events if e["event"] == "tool.approval"]
        self.assertEqual((approval["call_id"], approval["reason"]), ("w1", "Keep the workspace clean."))
        result = requests[1]["messages"][-1]["content"][0]
        self.assertEqual((result["tool_use_id"], result["is_error"]), ("w1", True))
        self.assertIn("Keep the workspace clean.", result["content"])

    def test_a_custom_command_cannot_take_a_built_in_alias(self):
        (self.root / "commands" / "q.md").write_text("Quietly do $ARGUMENTS.", encoding="utf-8")
        _, _, requests, shown = self.run_repl("/q\r")
        self.assertIn("The custom command /q has the name of a built-in command and is not available.", shown)
        self.assertEqual(requests, [])

    def test_references_directories_and_commands_survive_a_resume(self):
        first, space, requests, _ = self.run_repl(
            "/add-dir ../extra\rRead @scores.csv\r/greet Bob\r/exit\r",
            sse("end_turn", text="78.75."), sse("end_turn", text="Hello, Bob."),
        )
        self.assertIn(self.root / "extra", [root.path for root in space.roots])
        sent = requests[0]["messages"]
        self.assertIn("Additional workspace directory approved", sent[0]["content"])
        self.assertTrue(sent[1]["content"].startswith("Read @scores.csv"))
        self.assertIn("a,78.75", sent[1]["content"])
        self.assertEqual(requests[1]["messages"][-1], {"role": "user", "content": "Say hello to Bob."})
        log, = self.logs()
        typed = [e["data"].get("typed") for e in events_of(log) if e["event"] == "user.message"]
        self.assertEqual(typed, ["Read @scores.csv", "/greet Bob"])

        restored = restore(log, first.settings.started)
        self.assertEqual(restored.conversation, first.conversation)
        resumed, space, requests, shown = self.run_repl("Again.\r/exit\r", sse("end_turn", text="Again."),
                                                        resume="latest")
        self.assertIn(self.root / "extra", [root.path for root in space.roots])
        self.assertEqual(requests[0]["messages"][:len(sent)], sent)
        self.assertIn(" ›  /greet Bob", shown)

    def test_duplicate_directory_is_refused_before_logging(self):
        _, space, _, shown = self.run_repl("/add-dir ../extra\r/add-dir ../extra\r/exit\r")
        self.assertIn("already in the workspace", shown)
        self.assertEqual(len(space.roots), 2)
        added = [e for e in events_of(self.logs()[0]) if e["event"] == "workspace.directory_added"]
        self.assertEqual(len(added), 1)
        self.assertTrue(space.roots[-1].read_only)

    def test_reference_completion(self):
        source = ReferenceSource(Workspace(self.root / "work"))
        self.assertEqual([(s.text, s.replace) for s in source.suggest("look at @sco")], [("@scores.csv", 4)])
        self.assertEqual(list(source.suggest("mail@sco")), [])
        self.assertEqual(list(source.suggest("@scores.csv ")), [])

    def test_new_session_drops_dynamic_folders_and_resume_restores_them(self):
        repl, space, requests, _ = self.run_repl(
            "/add-dir ../extra\rRead @../extra/notes.md\r/new\rRead @../extra/notes.md\r/resume\r1\rRead @../extra/notes.md\r/exit\r",
            sse("end_turn", text="Old."), sse("end_turn", text="New."), sse("end_turn", text="Restored."),
        )
        self.assertIn("Extra notes.", requests[0]["messages"][-1]["content"])
        self.assertNotIn("Extra notes.", requests[1]["messages"][-1]["content"])
        self.assertIn("Extra notes.", requests[2]["messages"][-1]["content"])
        self.assertIn(self.root / "extra", [root.path for root in space.roots])


class CliWiringTests(unittest.TestCase):
    def test_each_child_records_the_directories_it_can_read_at_start(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        extra = root / "extra"
        extra.mkdir()
        (extra / "score.txt").write_text("78.75", encoding="utf-8")
        responses = iter((
            sse("tool_use", tool=("before", "run_subagent", {"task": "Inspect the workspace.", "access": "read"})),
            sse("end_turn", text="First child finished."),
            sse("end_turn", text="Done."),
            sse("tool_use", tool=("after", "run_subagent", {"task": "Read the extra score.", "access": "read"})),
            sse("tool_use", tool=("read", "read_file", {"path": "../extra/score.txt"})),
            sse("end_turn", text="78.75"),
            sse("end_turn", text="Done."),
        ))

        def respond(request):
            if request.url.path.endswith("/count_tokens"):
                return httpx2.Response(200, json={"input_tokens": 100})
            return next(responses)

        client = anthropic.Anthropic
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key", "XDG_CONFIG_HOME": str(root)}, clear=True),
            patch.object(cli, "load_dotenv"),
            patch("anthropic.Anthropic", side_effect=lambda **opts: client(
                **opts, http_client=httpx2.Client(transport=httpx2.MockTransport(respond)))),
            patch("wippen.repl.session.TerminalDisplay"), patch("wippen.repl.session.PromptSession") as prompt,
        ):
            prompt.return_value.prompt.side_effect = ["First child", "/add-dir ../extra", "Second child", "/exit"]
            self.assertEqual(cli_main(["--provider", "anthropic", "--workdir", str(root / "work"),
                                       "--log-dir", str(root / "logs")]), 0)
        logs = [events_of(p) for p in (root / "logs").glob("*.jsonl")]
        children = {log[0]["data"]["parent_call_id"]: log for log in logs if "parent_call_id" in log[0]["data"]}
        main_root = {"path": str((root / "work").resolve()), "read_only": True, "load_config": True}
        extra_root = {"path": str(extra.resolve()), "read_only": True, "load_config": False}
        self.assertEqual(children["before"][0]["data"]["workspace_roots"], [main_root])
        read, = [e["data"] for e in children["after"] if e["event"] == "tool.finished"]
        self.assertEqual((read["is_error"], read["text"]), (False, "78.75"))
        self.assertEqual(children["after"][0]["data"]["workspace_roots"], [main_root, extra_root])

    def test_mcp_shutdown_is_recorded_before_the_last_session_closes(self):
        for outcome, exit_input in (("exited", "/exit"), ("exit_failed", EOFError())):
            with self.subTest(outcome=outcome):
                directory, root = workspace()
                self.addCleanup(directory.cleanup)

                settings = root / "wippen"
                settings.mkdir()
                (settings / "config.json").write_text('{"shell_sandbox":false}', encoding="utf-8")

                @contextmanager
                def server(servers, workdir, record):
                    record({"server": "demo", "transport": "stdio", "status": "ready"})
                    try:
                        yield ()
                    finally:
                        record({"server": "demo", "transport": "stdio", "status": outcome,
                                **({"reason": "connection_closed"} if outcome == "exit_failed" else {})})

                with (
                    patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key", "XDG_CONFIG_HOME": str(root)}, clear=True),
                    patch.object(cli, "load_dotenv"),
                    patch("wippen.tools.mcp_tools.open_mcp_tools", server),
                    patch("wippen.repl.session.TerminalDisplay"),
                    patch("sys.stderr", io.StringIO()),
                    patch("wippen.repl.session.PromptSession") as prompt,
                ):
                    prompt.return_value.prompt.side_effect = ["/new", exit_input]
                    self.assertEqual(cli_main(["--provider", "anthropic", "--workdir", str(root / "work"),
                                               "--log-dir", str(root / "logs"), "--mcp-server",
                                               'demo={"transport":"stdio","command":"demo"}']), 0)
                logs = sorted((events_of(p) for p in (root / "logs").glob("*.jsonl")), key=lambda es: es[0]["time"])
                self.assertEqual([[e["data"]["status"] for e in log if e["event"] == "mcp.server"]
                                  for log in logs], [["ready"], [outcome]])
                self.assertEqual([e["event"] for e in logs[-1][-2:]], ["mcp.server", "session.finished"])

    def test_the_interactive_cli_gets_the_same_tools_as_one_shot_runs(self):
        directory, root = workspace()
        self.addCleanup(directory.cleanup)
        seen = []
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key", "XDG_CONFIG_HOME": str(root / "config")}, clear=True),
            patch.object(cli, "load_dotenv"),
            patch.object(Repl, "run", lambda repl, resume=None: seen.append(repl) or 0),
            patch("wippen.repl.session.PromptSession"),
        ):
            self.assertEqual(cli_main(["--provider", "anthropic", "--workdir", str(root / "work"),
                                       "--log-dir", str(root / "logs")]), 0)
        repl, = seen
        # With no session-scoped discovery the filtered registry already
        # contains exactly the tools for each fresh conversation.
        for _ in range(2):
            _, registry, _ = repl.settings.prepare_session(None)
            self.assertIs(registry, repl.settings.registry)
        names = {definition.name for definition in repl.settings.registry.definitions}
        self.assertTrue({"read_file", "search_files", "edit_file", "write_file", "run_command", "update_todos"} <= names)
        self.assertIn("add-dir", repl.commands)
        self.assertTrue(any(isinstance(source, ReferenceSource) for source in repl.completion_sources))
        self.assertEqual([tool["name"] for tool in repl.settings.started["tools"]], sorted(names))


if __name__ == "__main__":
    unittest.main()
