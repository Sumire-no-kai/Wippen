import json
import os
import shlex
import sys
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from wippen.tools.builtins import builtin_registry, workspace_read_tools
from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.tool_registry import ToolApproval, ToolRegistry
from wippen.tools.workspace import TEXT_LIMIT, Workspace, open_text


class BuiltinToolsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.project = self.root / "project"
        self.extra = self.root / "extra"
        self.project.mkdir()
        self.extra.mkdir()
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.log = stack.enter_context(EventLog(self.root / "logs"))
        self.registry, self.todos = builtin_registry(Workspace(self.project, writable=(self.extra,)), self.log)

    def call(self, name, arguments, *, approve=True):
        authorize = (lambda _: ToolApproval(True, "--yes")) if approve else None
        return self.registry.execute(ToolCall("call-id", name, arguments), approve=authorize)

    def test_line_and_character_reads_use_bounded_utf8_output(self):
        path = self.extra / "lines.txt"
        path.write_bytes(b"one\r\ntwo\r\nthree\r\n")
        selected = {"path": str(path)}
        line = self.call("read_file", {**selected, "start_line": 2, "end_line": 2})
        self.assertEqual((line.text, line.is_error), ("two\r\n", False))
        self.assertEqual(self.call("read_file", {**selected, "offset": 5}).text, "two\r\nthree\r\n")
        invalid = self.call("read_file", {**selected, "start_line": 3, "end_line": 1})
        self.assertTrue(invalid.is_error)
        self.assertIn("greater than or equal", invalid.text)
        path.write_text("x" * (TEXT_LIMIT + 10) + "\n", encoding="utf-8")
        capped = self.call("read_file", {**selected, "start_line": 1})
        self.assertIn(f"offset={TEXT_LIMIT}", capped.text)

    def test_edit_requires_one_exact_match_without_a_prior_read(self):
        path = self.project / "sample.txt"
        path.write_bytes(b"before\r\nvalue=value\r\nafter\r\n")
        args = {"path": "sample.txt", "old_text": "value", "new_text": "updated"}
        self.assertIn("more than once", self.call("edit_file", args).text)
        self.assertIn("zero times", self.call("edit_file", {**args, "old_text": "absent"}).text)
        result = self.call("edit_file", {**args, "old_text": "value=value"})
        self.assertFalse(result.is_error)
        self.assertEqual(path.read_bytes(), b"before\r\nupdated\r\nafter\r\n")
        result = self.call("edit_file", {**args, "old_text": "updated", "new_text": "done"})
        self.assertFalse(result.is_error)
        self.assertEqual(path.read_bytes(), b"before\r\ndone\r\nafter\r\n")

    def test_line_range_preserves_line_boundaries_and_continuation_offsets(self):
        path = self.project / "long.txt"
        for separator in ("\r\n", "\r", "\n"):
            with self.subTest(separator=separator):
                skipped = "é" * (TEXT_LIMIT - 1) + separator
                line = "x" * (TEXT_LIMIT + 2)
                path.write_bytes((skipped + line + "\r\nlast").encode())
                result = self.call("read_file", {"path": "long.txt", "start_line": 2, "end_line": 2})
                self.assertTrue(result.text.startswith("x" * TEXT_LIMIT + "\n"), result.text[:20])
                self.assertIn(f"offset={len(skipped) + TEXT_LIMIT}", result.text)
                self.assertEqual(self.call("read_file", {"path": "long.txt", "start_line": 3}).text, "last")

    def test_edit_refuses_a_file_above_its_byte_budget_before_replacing_it(self):
        path = self.project / "sample.txt"
        original = "old ééé".encode()
        path.write_bytes(original)
        with patch("wippen.tools.file_tools._EDIT_BYTE_LIMIT", len(original) - 1, create=True):
            result = self.call("edit_file", {"path": "sample.txt", "old_text": "old", "new_text": "new"})
        self.assertTrue(result.is_error)
        self.assertIn("size limit", result.text)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_sizes_the_read_to_the_open_file(self):
        path = self.project / "sample.txt"
        original = b"old\n"
        path.write_bytes(original)

        @contextmanager
        def observe_read(*args, **kwargs):
            with open_text(*args, **kwargs) as stream:
                with patch.object(stream.buffer, "read", wraps=stream.buffer.read) as read:
                    yield stream
                    read.assert_called_once_with(len(original) + 1)

        with patch("wippen.tools.file_tools.open_text", observe_read):
            result = self.call("edit_file", {"path": path.name, "old_text": "old", "new_text": "new"})
        self.assertFalse(result.is_error, result.text)
        self.assertEqual(path.read_bytes(), b"new\n")

    @unittest.skipIf(os.name == "nt", "tests the POSIX descriptor open path")
    def test_edit_validates_the_open_file_before_reading(self):
        path = self.project / "sample.txt"
        path.write_text("before")
        real_open = os.open

        def open_device(target, flags, *args, **kwargs):
            if flags & os.O_DIRECTORY:
                return real_open(target, flags, *args, **kwargs)
            self.assertTrue(flags & os.O_NONBLOCK)
            self.assertTrue(flags & os.O_NOFOLLOW)
            return real_open(os.devnull, flags)

        with patch("wippen.tools.file_tools.os.open", side_effect=open_device):
            result = self.call("edit_file", {"path": path.name, "old_text": "before", "new_text": "after"})
        self.assertTrue(result.is_error)
        self.assertIn("regular file", result.text)
        self.assertEqual(path.read_text(), "before")

    def test_edit_does_not_overwrite_a_concurrent_change(self):
        path = self.project / "sample.txt"
        path.write_text("original")
        with patch("wippen.tools.file_tools.os.fsync", side_effect=lambda _: path.write_text("changed on disk")):
            result = self.call("edit_file", {"path": "sample.txt", "old_text": "original", "new_text": "edited"})
        self.assertTrue(result.is_error)
        self.assertIn("changed before writing", result.text)
        self.assertEqual(path.read_text(), "changed on disk")
        self.assertEqual(list(self.project.iterdir()), [path])

    def test_multiline_edit_preserves_the_bom_and_uses_local_line_endings(self):
        path = self.project / "sample.txt"
        path.write_bytes(b"\xef\xbb\xbf[first]\r\nsecond\r\nthird\nuntouched\r\n")
        result = self.call("edit_file", {
            "path": path.name, "old_text": "[first]\nsecond", "new_text": "updated\nanother\nline",
        })
        self.assertFalse(result.is_error)
        self.assertEqual(path.read_bytes(), b"\xef\xbb\xbfupdated\r\nanother\r\nline\r\nthird\nuntouched\r\n")

    def test_edit_counts_equivalent_line_endings_as_multiple_matches(self):
        path = self.project / "sample.txt"
        original = b"a\r\nb\na\nb"
        path.write_bytes(original)
        result = self.call("edit_file", {"path": path.name, "old_text": "a\nb", "new_text": "updated"})
        self.assertTrue(result.is_error)
        self.assertIn("more than once", result.text)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_accepts_a_unique_exact_crlf_match_in_a_mixed_file(self):
        path = self.project / "sample.txt"
        path.write_bytes(b"a\r\nb\na\nb")
        result = self.call("edit_file", {"path": path.name, "old_text": "a\r\nb", "new_text": "updated"})
        self.assertFalse(result.is_error)
        self.assertEqual(path.read_bytes(), b"updated\na\nb")

    def test_edit_adds_a_bom_only_to_files_without_one(self):
        path = self.project / "sample.txt"
        path.write_bytes(b"hello\n")
        result = self.call("edit_file", {"path": path.name, "old_text": "hello", "new_text": "\ufeffhello"})
        self.assertFalse(result.is_error)
        self.assertEqual(path.read_bytes(), b"\xef\xbb\xbfhello\n")

    def test_edit_says_when_only_line_endings_were_requested(self):
        path = self.project / "sample.txt"
        path.write_bytes(b"a\r\nb\r\n")
        result = self.call("edit_file", {"path": path.name, "old_text": "a\r\nb\r\n", "new_text": "a\nb\n"})
        self.assertIn("write_file", result.text)
        self.assertEqual(path.read_bytes(), b"a\r\nb\r\n")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires a POSIX FIFO")
    def test_edit_rejects_a_fifo_before_opening_it(self):
        path = self.project / "pipe"
        os.mkfifo(path)
        with patch("wippen.tools.file_tools.os.open") as opened:
            result = self.call("edit_file", {"path": path.name, "old_text": "a", "new_text": "b"})
        self.assertTrue(result.is_error)
        self.assertIn("regular file", result.text)
        opened.assert_not_called()

    def test_edit_keeps_only_one_bom_when_both_arguments_include_it(self):
        path = self.project / "sample.txt"
        path.write_bytes(b"\xef\xbb\xbfvalue\r\nvalue\r\n")
        result = self.call("edit_file", {"path": path.name, "old_text": "\ufeffvalue", "new_text": "\ufeffupdated"})
        self.assertFalse(result.is_error)
        self.assertEqual(path.read_bytes(), b"\xef\xbb\xbfupdated\r\nvalue\r\n")
        result = self.call("edit_file", {"path": path.name, "old_text": "\ufeffvalue", "new_text": "wrong"})
        self.assertIn("zero times", result.text)

    def test_edit_uses_the_matched_line_ending_in_a_mixed_file(self):
        path = self.project / "sample.txt"
        path.write_bytes(b"a\r\nb\nc\r\n")
        result = self.call("edit_file", {"path": path.name, "old_text": "b", "new_text": "x\r\ny"})
        self.assertFalse(result.is_error)
        self.assertEqual(path.read_bytes(), b"a\r\nx\ny\nc\r\n")

    def test_edit_that_only_normalizes_line_endings_reports_no_change(self):
        path = self.project / "sample.txt"
        path.write_bytes(b"a\r\nb")
        result = self.call("edit_file", {"path": path.name, "old_text": "a\nb", "new_text": "a\nb"})
        self.assertEqual((result.is_error, result.text), (False, "No changes were needed."))
        self.assertEqual(path.read_bytes(), b"a\r\nb")

    def test_edit_treats_crlf_as_one_newline(self):
        path = self.project / "sample.txt"
        path.write_bytes(b"one\r\ntwo")
        result = self.call("edit_file", {"path": path.name, "old_text": "\n", "new_text": " "})
        self.assertFalse(result.is_error)
        self.assertEqual(path.read_bytes(), b"one two")

    def test_atomic_writes_require_approval_and_respect_roots(self):
        path = self.extra / "file.txt"
        args = {"path": str(path), "text": "complete"}
        self.assertTrue(self.call("write_file", args, approve=False).is_error)
        self.assertFalse(path.exists())
        self.assertFalse(self.call("write_file", args).is_error)
        self.assertEqual(path.read_text(), "complete")
        blocked = self.call("write_file", {"path": str(self.root / "outside.txt"), "text": "bad"})
        self.assertTrue(blocked.is_error)
        self.assertFalse((self.root / "outside.txt").exists())
        rename = ("wippen.safety.windows_paths._nt_set_file" if os.name == "nt"
                  else "wippen.tools.file_tools.os.replace")
        with patch(rename, side_effect=OSError("simulated rename failure")):
            failed = self.call("write_file", {**args, "text": "replacement"})
        self.assertTrue(failed.is_error)
        self.assertEqual(path.read_text(), "complete")
        self.assertEqual(list(self.extra.iterdir()), [path])

    @unittest.skipIf(os.name == "nt", "uses POSIX shell syntax")
    def test_shell_reports_exit_code_and_does_not_inherit_api_keys(self):
        interpreter = shlex.quote(sys.executable)
        script = shlex.quote("import os; print('key present', bool(os.getenv('WIPPEN_CHAT_API_KEY'))); raise SystemExit(7)")
        with patch.dict(os.environ, {"WIPPEN_CHAT_API_KEY": "test-fixture"}, clear=False):
            result = self.call("run_command", {"command": f"{interpreter} -c {script}", "cwd": str(self.extra)})
        self.assertFalse(result.is_error)
        self.assertIn("Exit code: 7", result.text)
        self.assertIn("key present False", result.text)
        sleeper = shlex.quote("import time; time.sleep(5)")
        timed_out = self.call("run_command", {"command": f"{interpreter} -c {sleeper}", "timeout_seconds": 1})
        self.assertTrue(timed_out.is_error)
        self.assertIn("timed out", timed_out.text)

    @unittest.skipIf(os.name == "nt", "uses POSIX shell syntax")
    def test_shell_keeps_the_head_and_final_stderr_at_the_output_limit(self):
        script = shlex.quote(f"import os; os.write(1, b'start\\n' + b'x' * {TEXT_LIMIT}); os.write(2, b'\\nfinal')")
        result = self.call("run_command", {"command": f"{shlex.quote(sys.executable)} -c {script}"})
        head, tail = result.text.removeprefix("Exit code: 0\n").split(
            "\n[Omitted 12 output bytes from the middle. Run a more specific command to see them.]\n",
        )
        self.assertEqual(head, "start\n" + "x" * (TEXT_LIMIT // 2 - 6))
        self.assertEqual(tail, "x" * (TEXT_LIMIT - TEXT_LIMIT // 2 - 6) + "\nfinal")

    @unittest.skipIf(os.name == "nt", "uses POSIX shell syntax")
    def test_shell_does_not_split_utf8_in_untruncated_output(self):
        script = shlex.quote(f"print('x' * {TEXT_LIMIT // 2 - 1} + '\u00e9')")
        result = self.call("run_command", {"command": f"{shlex.quote(sys.executable)} -c {script}"})
        self.assertEqual(result.text, "Exit code: 0\n" + "x" * (TEXT_LIMIT // 2 - 1) + "\u00e9\n")

    @unittest.skipIf(os.name == "nt", "uses POSIX shell syntax")
    def test_shell_counts_partial_utf8_characters_as_omitted_at_both_cuts(self):
        script = shlex.quote(r"import os; os.write(1, b'>' + b'\xe2\x82\xac' * 4000 + b'<')")
        result = self.call("run_command", {"command": f"{shlex.quote(sys.executable)} -c {script}"})
        self.assertFalse(result.is_error)
        self.assertEqual(
            result.text,
            "Exit code: 0\n>" + "\u20ac" * 1666
            + "\n[Omitted 2004 output bytes from the middle. Run a more specific command to see them.]\n"
            + "\u20ac" * 1666 + "<",
        )

    @unittest.skipIf(os.name == "nt", "uses POSIX shell syntax")
    def test_shell_keeps_a_binary_tail_made_of_continuation_bytes(self):
        script = shlex.quote(f"import os; os.write(1, b'a' * {TEXT_LIMIT} + bytes([0x80]) * {TEXT_LIMIT})")
        result = self.call("run_command", {"command": f"{shlex.quote(sys.executable)} -c {script}"})
        tail = result.text.split("the middle. Run a more specific command to see them.]\n")[1]
        # At most three bytes can belong to a split character; the rest stays visible.
        self.assertEqual(tail, "\ufffd" * (TEXT_LIMIT - TEXT_LIMIT // 2 - 3))

    def test_search_respects_nested_gitignores_workspace_boundaries_and_limits(self):
        (self.project / ".gitignore").write_bytes(b"# comment \xff\n*.txt\nprivate/\n")
        for relative in ("visible", "private", ".git", "ignored"):
            (self.project / relative).mkdir()
        (self.project / "visible" / ".gitignore").write_text("!keep.txt\n")
        (self.project / "visible" / "keep.txt").write_text("match-1")
        (self.project / "visible" / "other.txt").write_text("match hidden")
        (self.project / "private" / "file.py").write_text("match hidden")
        (self.project / ".git" / "hidden.py").write_text("match hidden")
        (self.extra / "data.txt").write_text("match-2")
        (self.extra / ".ENV").write_text("match hidden")
        glob = self.call("search_files", {"mode": "glob", "pattern": "*.txt"})
        self.assertIn("visible/keep.txt", glob.text)
        self.assertIn(json.dumps(str(self.extra / "data.txt"), ensure_ascii=False), glob.text)
        self.assertNotIn("other.txt", glob.text)
        with patch("wippen.tools.search.SEARCH_LIMIT", 1):
            regex = self.call("search_files", {"mode": "regex", "pattern": "match"})
        self.assertIn("match-1", regex.text)
        self.assertIn("1 more matches", regex.text)
        self.assertTrue(self.call("search_files", {"mode": "regex", "pattern": "["}).is_error)

    def test_invalid_gitignore_patterns_are_skipped_like_git(self):
        # Git 2.55.0 matched nothing with these two patterns and still
        # applied the file's other lines (observed 2026-12-08).
        (self.project / ".gitignore").write_text("[z-a]\nfoo\\\n*.log\n")
        (self.project / "notes.txt").write_text("needle")
        (self.project / "debug.log").write_text("needle")
        listed = self.call("search_files", {"mode": "glob", "pattern": "*"})
        self.assertFalse(listed.is_error)
        self.assertIn("notes.txt", listed.text)
        self.assertNotIn("debug.log", listed.text)
        self.assertIn("notes.txt", self.call("search_files", {"mode": "regex", "pattern": "needle"}).text)

    def test_regex_skips_long_lines_and_reports_exhausted_scan_budget(self):
        (self.project / "a.txt").write_text("needle " + "a" * 100 + "\nneedle\n")
        (self.project / "b.txt").write_text("needle\n")
        with patch("wippen.tools.search.LINE_SCAN_LIMIT", 16):
            result = self.call("search_files", {"mode": "regex", "pattern": "needle"})
            self.assertIn('"a.txt":2: needle', result.text)
            self.assertNotIn('"a.txt":1:', result.text)
            self.assertIn("Skipped 1 lines", result.text)
            with patch("wippen.tools.search.TEXT_SCAN_LIMIT", 64):
                result = self.call("search_files", {"mode": "regex", "pattern": "needle"})
            self.assertIn("No matches in scanned text.", result.text)
            self.assertIn("Results may be incomplete", result.text)
            self.assertNotIn("b.txt", result.text)

    def test_todo_list_is_logged_and_schema_checked(self):
        items = [{"text": "Read the source", "status": "in_progress"}]
        self.assertFalse(self.call("update_todos", {"items": items}, approve=False).is_error)
        self.assertEqual(self.todos.items, items)
        invalid = self.call("update_todos", {"items": [{"text": "Read the source", "status": "done"}]})
        self.assertTrue(invalid.is_error)
        record, = [json.loads(line) for line in self.log.path.read_text().splitlines()]
        self.assertEqual(record["event"], "todo.updated")
        self.assertEqual(record["data"], {"items": items})

    def test_completion_check_only_on_a_changed_nonempty_finished_list(self):
        def update(*states):
            items = [{"text": str(i), "status": state} for i, state in enumerate(states)]
            return self.call("update_todos", {"items": items}, approve=False).text

        self.assertNotIn("proxy-only", update("completed", "pending"))
        self.assertIn("proxy-only", update("completed", "completed"))
        self.assertNotIn("proxy-only", update("completed", "completed"))
        self.assertNotIn("proxy-only", update())
        self.assertIn("proxy-only", update("completed"))

    def test_read_only_child_registry_exposes_only_read_and_search(self):
        (self.project / "fixture.txt").write_text("initial")
        child = ToolRegistry(workspace_read_tools(Workspace(self.project)))
        self.assertEqual([tool.name for tool in child.definitions], ["read_file", "search_files"])
        result = child.execute(ToolCall("child", "read_file", {"path": "fixture.txt"}))
        self.assertFalse(result.is_error)
