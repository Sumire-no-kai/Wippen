import json
import sys
from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from mcp.types import CallToolResult, TextContent

from wippen.core.events import EventLog
from wippen.core.messages import AssistantMessage, ToolCall, ToolResult, message_record, result_record
from wippen.core.saved_outputs import OutputStore
from wippen.core.sessions import restore
from wippen.core.tool_batches import execute_tool_batch
from wippen.core.tool_registry import ToolApproval, ToolDefinition, ToolError
from wippen.tools.builtins import builtin_registry
from wippen.tools.mcp_tools import _result_content
from wippen.tools.saved_output import read_range
from wippen.tools.shell_tool import _CommandOutput
from wippen.tools.workspace import TEXT_LIMIT, Workspace


class SavedOutputTests(TestCase):
    def test_pages_preserve_utf8_even_when_the_requested_length_is_one_byte(self):
        with TemporaryDirectory() as directory:
            with EventLog(Path(directory)) as log:
                store = OutputStore(log.path)
                with store.capture() as capture:
                    capture.add("A中🙂B".encode() + b"\xff")
                    output = capture.finish()
                log.append("tool.finished", **result_record(ToolResult("fixture", "", saved_output=output)))
            for offset, length, end, text in (
                (0, 2, 1, "A"), (1, 1, 4, "中"), (2, 2, 4, "中"),
                (4, 1, 8, "🙂"), (8, 2, 10, "B\ufffd"),
            ):
                with self.subTest(offset=offset, length=length):
                    result = read_range(store, {"id": output.id, "offset": offset, "length": length})
                    self.assertIn(f"Next offset: {end}.", result)
                    self.assertEqual(result.split("\n", 1)[1], text)

    def test_shell_round_trip_survives_resume_and_rejects_other_session(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workdir = root / "workspace"
            workdir.mkdir()
            workspace = Workspace(workdir)
            state = root / "state"
            workspace.private_paths += (state,)
            started = {"task": "Inspect the output."}
            command = f"'{sys.executable}'"
            if sys.platform == "win32":
                command = "& " + command
            body = f"print('h' * {TEXT_LIMIT}+ 'MIDDLE_FACT' + 't' * {TEXT_LIMIT})"
            shell = ToolCall("shell", "run_command", {"command": f'{command} -c "{body}"'})
            with EventLog(state) as log:
                log.append("session.started", **started)
                log.append("turn.started", turn=1, allow_tools=True)
                log.append("model.finished", message=message_record(AssistantMessage("", (shell,))))
                registry, _ = builtin_registry(workspace, log)
                batch = execute_tool_batch((shell,), registry, log, 1, approve=lambda _: ToolApproval(True, "--yes"))
                log.append("turn.finished", turn=1)
                result = batch.results[0]
                self.assertIsNotNone(result.saved_output, result.text)
                self.assertIn(result.saved_output.id, result.text)
                self.assertNotIn("MIDDLE_FACT", result.text)
                read_call = ToolCall("read", "read_saved_output", {"id": result.saved_output.id, "offset": TEXT_LIMIT, "length": 11})
                read = execute_tool_batch((read_call,), registry, log, 2).results[0]
                self.assertFalse(read.is_error, read.text)
                self.assertTrue(read.text.endswith("MIDDLE_FACT"))
            # The standalone read call above was not a model turn. The logged
            # shell batch is nevertheless a complete replayable cut.
            rows = [json.loads(line) for line in log.path.read_bytes().splitlines()]
            cut = next(row["sequence"] for row in rows if row["event"] == "turn.finished")
            restored = restore(log.path, started, through_sequence=cut)
            self.assertEqual(restored.conversation.messages[-1].results[0].saved_output, result.saved_output)
            with EventLog(state) as other:
                with self.assertRaisesRegex(ToolError, "belongs to this session"):
                    read_range(OutputStore(other.path), {"id": result.saved_output.id})
            destination = state / f"{log.session_id}.outputs" / result.saved_output.id
            destination.unlink()
            restore(log.path, started, through_sequence=cut)
            with self.assertRaisesRegex(ToolError, "missing"):
                read_range(OutputStore(log.path), {"id": result.saved_output.id})

    def test_proxy_redaction_precedes_disk_and_preview_even_across_chunks(self):
        password = b"sensitive-proxy-password"
        encoded = b64encode(b"wippen:" + password)
        replacements = ((password, b"[proxy password]"), (encoded, b"[proxy authorization]"))
        with TemporaryDirectory() as directory, EventLog(Path(directory)) as log:
            store = OutputStore(log.path)
            expected = b"[proxy password] [proxy authorization]"
            for chunk_size in range(1, len(encoded) + 1):
                refs = []
                with store.capture() as capture:
                    output = _CommandOutput(capture, refs.append, replacements)
                    raw = password + b" " + encoded
                    for index in range(0, len(raw), chunk_size):
                        output.add(raw[index:index+chunk_size])
                    self.assertEqual(output.result(0).encode(), b"Exit code: 0\n" + expected)
                self.assertEqual(store.read_output(refs[0]), expected)

    def test_mcp_keeps_full_text_and_caps_files_and_session(self):
        with TemporaryDirectory() as directory, EventLog(Path(directory)) as log:
            store = OutputStore(log.path)
            refs = []
            text = "h" * TEXT_LIMIT + "saved middle" + "t" * TEXT_LIMIT
            with patch("wippen.core.saved_outputs.OUTPUT_LIMIT", TEXT_LIMIT + 20), patch(
                "wippen.core.saved_outputs.SESSION_LIMIT", TEXT_LIMIT + 25,
            ):
                with store.capture() as capture:
                    preview = _result_content(CallToolResult(content=[TextContent(type="text", text=text)]),
                                              capture=capture, report_output=refs.append)
                self.assertNotIn("saved middle", preview)
                self.assertIn("storage limit", preview)
                self.assertTrue(refs[0].capped)
                self.assertIn(b"saved middle", store.read_output(refs[0]))
                with store.capture() as capture:
                    capture.add(b"123456789")
                    self.assertEqual(capture.finish().size_bytes, 5)
                with store.capture() as capture:
                    capture.add(b"A")
                    self.assertTrue(capture.capped)
                    self.assertIsNone(capture.finish())


    def test_mcp_redacts_decoded_credentials_before_archiving(self):
        password = "synthetic-proxy-password"
        encoded = b64encode(f"wippen:{password}".encode()).decode()
        # Simulate text obtained after JSON parsing. A server can encode
        # individual characters with escapes that a raw-line filter misses.
        escaped = "".join(f"\\u{ord(character):04x}" for character in f"{password} {encoded}")
        text = json.loads(f'"{escaped}"')
        with TemporaryDirectory() as directory, EventLog(Path(directory)) as log:
            store = OutputStore(log.path)
            refs = []
            with store.capture() as capture:
                preview = _result_content(CallToolResult(content=[TextContent(type="text", text=text)]),
                                          capture=capture, report_output=refs.append, proxy_password=password)
            expected = "[proxy credential] [proxy credential]"
            self.assertEqual(preview, expected)
            self.assertEqual(store.read_output(refs[0]), expected.encode())

    def test_older_references_resume_and_read_after_the_output_quota_shrinks(self):
        # The quota bounds new captures only. A reference written under a
        # larger quota must still resume and read, or the session is lost.
        with TemporaryDirectory() as directory:
            state = Path(directory).resolve()
            started = {"task": "Inspect the output."}
            call = ToolCall("shell", "run_command", {"command": "true"})
            with EventLog(state) as log:
                log.append("session.started", **started)
                log.append("turn.started", turn=1, allow_tools=True)
                log.append("model.finished", message=message_record(AssistantMessage("", (call,))))
                log.append("tool.started", turn=1, call_id="shell", name="run_command", arguments=call.arguments)
                store = OutputStore(log.path)
                with store.capture() as capture:
                    capture.add(b"x" * 100)
                    output = capture.finish()
                log.append("tool.finished", turn=1, status="completed", elapsed_ns=1,
                           **result_record(ToolResult("shell", "Exit code: 0", saved_output=output)))
                log.append("turn.finished", turn=1)
            with patch("wippen.core.saved_outputs.OUTPUT_LIMIT", 50):
                restored = restore(log.path, started, through_sequence=log.sequence)
                self.assertEqual(restored.conversation.messages[-1].results[0].saved_output, output)
                self.assertTrue(read_range(store, {"id": output.id}).endswith("x" * 100))

    def test_storage_limit_notes_appear_only_when_the_preview_was_cut(self):
        short = b"short output\n"
        long = b"h" * TEXT_LIMIT + b"middle" + b"t" * TEXT_LIMIT
        with TemporaryDirectory() as directory, patch("wippen.core.saved_outputs.SESSION_LIMIT", 10):
            def preview(data, used):
                # Each session has its own store. `used` bytes of earlier
                # output leave either a partial archive or none at all.
                with EventLog(Path(directory)) as log:
                    store = OutputStore(log.path)
                    if used:
                        with store.capture() as capture:
                            capture.add(b"0" * used)
                            capture.finish()
                    with store.capture() as capture:
                        output = _CommandOutput(capture)
                        output.add(data)
                        return output.result(0)

            for used in (0, 10):
                self.assertEqual(preview(short, used), "Exit code: 0\nshort output\n")
            self.assertIn("The storage limit was reached.", preview(long, 0))
            self.assertIn("[Saved output unavailable: session storage limit reached.]", preview(long, 10))

    def test_an_interrupted_call_records_no_saved_output_reference(self):
        class Interrupted:
            definition = ToolDefinition("fetch", "Fetch a page.", {"type": "object"}, read_only=False)
            parallel_safe = False

            def invoke(self, call, context):
                # The archive is published, then Ctrl+C arrives before the
                # result reaches the model or the untrusted source is marked.
                with context.output_store.capture() as capture:
                    capture.add(b"fetched page " * 1000)
                    context.report_output(capture.finish())
                context.report_untrusted("shell_network")
                raise KeyboardInterrupt

        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workdir = root / "workspace"
            workdir.mkdir()
            workspace = Workspace(workdir)
            state = root / "state"
            workspace.private_paths += (state,)
            call = ToolCall("fetch", "fetch", {})
            with EventLog(state) as log:
                log.append("session.started", task="Fetch the page.")
                registry, _ = builtin_registry(workspace, log, extra_tools=(Interrupted(),))
                batch = execute_tool_batch((call,), registry, log, 1, approve=lambda _: ToolApproval(True, "--yes"))
            self.assertTrue(batch.cancelled)
            self.assertIsNone(batch.results[0].saved_output)
            rows = [json.loads(line) for line in log.path.read_bytes().splitlines()]
            finished, = (row["data"] for row in rows if row["event"] == "tool.finished")
            self.assertEqual(finished["status"], "interrupted")
            self.assertNotIn("saved_output", finished)
            self.assertFalse(log.untrusted)
