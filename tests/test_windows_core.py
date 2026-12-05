"""Exercise real file, writer and credential operations on Windows runners."""

from contextlib import ExitStack
from pathlib import Path
import json
import multiprocessing
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from wippen.core.events import EventLog, LogUnavailable, log_in_use
from wippen.core.messages import ToolCall
from wippen.core.tool_registry import ToolApproval
from wippen.tools.builtins import builtin_registry
from wippen.tools.file_observations import observation_path
from wippen.tools.workspace import ReadError, Workspace


def _hold_log(directory, pipe):
    with EventLog(directory) as log:
        log.append("session.started", task="Lock fixture")
        pipe.send((log.path, log.session_id, log.sequence, log.path.stat().st_size))
        if pipe.poll(20):
            pipe.recv()


def _reparse_tag(path):
    """The reparse tag seen by a handle that does not follow the reparse point, or None."""
    import ctypes
    from wippen.safety import windows_paths

    # FILE_READ_ATTRIBUTES; share all; OPEN_EXISTING; FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT.
    handle = windows_paths._create_file(str(path), 0x80, 7, None, 3, 0x02200000, None)
    if handle == windows_paths._INVALID:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = windows_paths._AttributeTag()
        if not windows_paths._get_file_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        return info.ReparseTag if info.Attributes & 0x400 else None
    finally:
        windows_paths._close(handle)


@unittest.skipUnless(sys.platform == "win32", "requires native Windows")
class WindowsCoreTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.workspace = Workspace(self.root)
        resources = ExitStack()
        self.addCleanup(resources.close)
        log = resources.enter_context(EventLog(self.root / "tool-logs"))
        self.registry, _ = builtin_registry(self.workspace, log)

    def _write(self, path, *, approve=None):
        return self.registry.execute(ToolCall("write", "write_file", {"path": str(path), "text": "updated"}),
                                     approve=approve or (lambda _: ToolApproval(True, "user")))

    def test_remote_process_owns_the_original_log_until_writer_closes(self):
        context = multiprocessing.get_context("spawn")
        connection, child = context.Pipe()
        process = context.Process(target=_hold_log, args=(self.root, child))
        process.start()
        child.close()
        try:
            self.assertTrue(connection.poll(10))
            path, session_id, sequence, size = connection.recv()
            self.assertTrue(log_in_use(path))
            self.assertEqual(json.loads(path.read_text())["data"]["task"], "Lock fixture")
            with self.assertRaises(LogUnavailable):
                with EventLog.reopen(path, session_id, sequence, size):
                    self.fail("The second writer entered a locked log.")
            connection.send("done")
        finally:
            connection.close()
            process.join(12)
            if process.is_alive():
                process.terminate()
                process.join()
        self.assertEqual(process.exitcode, 0)
        self.assertFalse(log_in_use(path))
        with EventLog.reopen(path, session_id, sequence, size) as log:
            log.append("session.finished", answer="Done")

    def test_local_aliases_and_win32_special_names(self):
        path = self.root / "Long workspace filename.txt"
        path.write_text("original")
        swapped = Path(path.drive.swapcase() + str(path)[len(path.drive):]).with_name(path.name.swapcase())
        self.assertEqual(self.workspace.resolve(str(swapped)), path)
        self.assertEqual(observation_path(swapped), observation_path(path))
        for spelling in (str(path) + ".", str(path) + " ", str(path) + ":stream", "NUL.txt", "CON", "LPT¹",
                         "\\\\?\\" + str(path), "\\\\server\\share\\file.txt"):
            with self.subTest(spelling=spelling), self.assertRaises(ReadError):
                self.workspace.resolve(spelling, allow_missing=True, write=True)
        self.assertFalse(self._write(swapped).is_error)
        self.assertEqual(path.read_text(), "updated")

    def test_short_alias_shares_the_long_file_observation(self):
        from ctypes import WinDLL, create_unicode_buffer, wintypes

        long = self.root / "Long workspace filename.txt"
        long.write_text("original")
        short_path = WinDLL("kernel32", use_last_error=True).GetShortPathNameW
        short_path.argtypes = wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD
        short_path.restype = wintypes.DWORD
        buffer = create_unicode_buffer(4096)
        self.assertTrue(short_path(str(long), buffer, len(buffer)))
        short = Path(buffer.value)
        if short.name == long.name:
            self.skipTest("The runner volume does not generate 8.3 names")
        self.assertEqual(observation_path(short), observation_path(long))

    def test_refuses_read_only_private_and_git_paths(self):
        other = self.root / "read-only"
        other.mkdir()
        from wippen.tools.workspace import WorkspaceRoot
        self.workspace.add_root(WorkspaceRoot.from_path(other))
        self.workspace.private_paths = (self.root / "credential",)
        for name in (".git/hooks/sample", ".git/config", ".wippen/config.json", ".env", "credential", "read-only/item"):
            with self.subTest(name=name):
                path = self.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("original")
                self.assertTrue(self._write(path).is_error)
                self.assertEqual(path.read_text(), "original")

    def test_compressed_file_is_a_reparse_point_the_tools_still_read_and_replace(self):
        # Single-file compression is a reparse point that keeps its name, like a OneDrive placeholder. Only links,
        # junctions and other name surrogates are refused.
        path = self.root / "compressed.txt"
        path.write_text("wippen compression fixture\n" * 4000)
        compact = subprocess.run(["compact.exe", "/c", "/exe:xpress4k", str(path)], capture_output=True, text=True)
        # os.lstat reopens a non-surrogate reparse point normally, and the compression filter then hides it. Ask the
        # way the workspace tools open a component: without following the reparse point.
        tag = _reparse_tag(path)
        if compact.returncode != 0 or tag is None:
            self.skipTest(f"no reparse point after compact (exit {compact.returncode})")
        self.assertEqual(tag, 0x80000017)  # IO_REPARSE_TAG_WOF
        read = self.registry.execute(ToolCall("read", "read_file", {"path": str(path)}),
                                     approve=lambda _: ToolApproval(True, "user"))
        self.assertFalse(read.is_error, read.text)
        self.assertTrue(read.text.startswith("wippen compression fixture"))
        self.assertFalse(self._write(path).is_error)
        self.assertEqual(path.read_text(), "updated")

    def test_junction_and_post_approval_replacement_are_refused(self):
        source = self.root / "project"
        target = self.root / "private"
        source.mkdir()
        target.mkdir()
        (source / "item.txt").write_text("original")
        (target / "item.txt").write_text("reference")
        self.workspace.private_paths = (target,)
        alias = self.root / "junction"
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(target)],
                       check=True, capture_output=True)
        self.assertTrue(self._write(alias / "item.txt").is_error)
        self.assertEqual((target / "item.txt").read_text(), "reference")

        def approve(_):
            path = source / "item.txt"
            path.rename(source / "original.txt")
            path.write_text("external change")
            return ToolApproval(True, "user")

        self.assertTrue(self._write(source / "item.txt", approve=approve).is_error)
        self.assertEqual((source / "item.txt").read_text(), "external change")

    def test_native_default_locations_and_credential_store(self):
        from wippen.credentials import _credential_store
        from wippen.paths import user_directory

        with patch.dict(os.environ, {"APPDATA": str(self.root / "roaming"), "LOCALAPPDATA": str(self.root / "local"),
                                     "XDG_CONFIG_HOME": "", "XDG_STATE_HOME": "", "XDG_CACHE_HOME": ""}):
            self.assertEqual(user_directory("config"), self.root / "roaming" / "wippen")
            self.assertEqual(user_directory("state"), self.root / "local" / "wippen")
        store = _credential_store()
        service = "wippen-ci-" + uuid4().hex
        store.set_password(service, "synthetic", "fixture-key")
        try:
            self.assertEqual(store.get_password(service, "synthetic"), "fixture-key")
        finally:
            store.delete_password(service, "synthetic")
