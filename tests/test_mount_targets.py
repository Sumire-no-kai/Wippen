"""Independent harness processes can lease the same host mount target."""

from contextlib import nullcontext
import multiprocessing
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if sys.platform == "win32":
    raise unittest.SkipTest("bubblewrap mount targets use POSIX descriptors and locks")

from wippen.core.tool_registry import ToolError
from wippen.safety.mount_targets import mount_target


def _hold(runtime, target, pipe):
    with mount_target(runtime, target):
        pipe.send("ready")
        pipe.recv()


class MountTargetTests(unittest.TestCase):
    def test_last_process_removes_only_its_unchanged_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp).resolve()
            target = runtime / "config.worktree"
            ctx = multiprocessing.get_context("spawn")
            parent, child = ctx.Pipe()
            with mount_target(runtime, target):
                process = ctx.Process(target=_hold, args=(runtime, target, child))
                process.start()
                child.close()
                self.addCleanup(parent.close)
                self.addCleanup(process.join, 5)
                try:
                    self.assertTrue(parent.poll(10))
                    self.assertEqual(parent.recv(), "ready")
                except BaseException:
                    process.terminate()
                    raise
            try:
                self.assertEqual(target.read_bytes(), b"")
            finally:
                parent.send("finish")
                process.join(10)
            self.assertEqual(process.exitcode, 0)
            self.assertFalse(target.exists())

    def test_git_pointer_publication_preserves_a_concurrent_real_pointer(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp).resolve()
            target = runtime / "commondir"
            publish = os.link

            def host_wins(src, dst, **kwargs):
                # Just before publication the prepared inode already contains
                # exactly one dot; the public name has never held an empty file.
                self.assertEqual((runtime / src).read_bytes(), b".")
                with target.open("xb") as stream:
                    stream.write(b"../..")
                return publish(src, dst, **kwargs)

            with patch("wippen.safety.mount_targets.os.link", side_effect=host_wins):
                with mount_target(runtime, target, git_self_pointer=True):
                    self.assertEqual(target.read_bytes(), b"../..")
            self.assertEqual(target.read_bytes(), b"../..")
            self.assertEqual(list(runtime.glob(".wippen-commondir-*")), [])

    def test_git_pointer_cleanup_checks_identity_and_exact_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp).resolve()
            target = runtime / "commondir"
            # Simulate a filesystem that reports the same timestamps for two
            # writes. A same-inode, same-size edit must still survive cleanup.
            with patch("wippen.safety.mount_targets._identity",
                       side_effect=lambda info: [info.st_dev, info.st_ino, info.st_size, 0, 0]):
                with mount_target(runtime, target, git_self_pointer=True):
                    self.assertEqual(target.read_bytes(), b".")
                    target.write_bytes(b"x")
            self.assertEqual(target.read_bytes(), b"x")
            target.unlink()
            with mount_target(runtime, target, git_self_pointer=True):
                replacement = runtime / "user-pointer"
                replacement.write_bytes(b".")
                original = target.stat().st_ino
                os.replace(replacement, target)
                self.assertNotEqual(target.stat().st_ino, original)
            self.assertEqual(target.read_bytes(), b".")
            target.unlink()
            with mount_target(runtime, target, git_self_pointer=True):
                with mount_target(runtime, target, git_self_pointer=True):
                    self.assertEqual(target.read_bytes(), b".")
                self.assertTrue(target.exists())
            self.assertFalse(target.exists())

    def test_host_pointers_installed_during_cleanup_are_preserved(self):
        for second_update in (False, True):
            with self.subTest(second_update=second_update), tempfile.TemporaryDirectory() as tmp:
                runtime = Path(tmp).resolve()
                target = runtime / "commondir"
                replacement = runtime / "host-update"
                replacement.write_bytes(b"../..")
                expected_inode = replacement.stat().st_ino
                rename = os.replace

                def host_updates_first(src, dst, **kwargs):
                    rename(replacement, target)
                    rename(src, dst, **kwargs)
                    if second_update:
                        target.write_bytes(b"newer")

                outcome = self.assertRaisesRegex(ToolError, "earlier pointer") if second_update else nullcontext()
                with patch("wippen.safety.mount_targets.os.replace", side_effect=host_updates_first), outcome:
                    with mount_target(runtime, target, git_self_pointer=True):
                        self.assertEqual(target.read_bytes(), b".")
                saved = list(runtime.glob(".wippen-retire-*"))
                if second_update:
                    self.assertEqual(target.read_bytes(), b"newer")
                    self.assertEqual(len(saved), 1)
                    earlier = saved[0]
                else:
                    self.assertEqual(saved, [])
                    earlier = target
                self.assertEqual(earlier.read_bytes(), b"../..")
                self.assertEqual(earlier.stat().st_ino, expected_inode)

    def test_preexisting_edited_and_replaced_targets_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp).resolve()
            target = runtime / "config.worktree"
            target.touch()
            with mount_target(runtime, target):
                pass
            self.assertTrue(target.is_file())
            target.unlink()
            with mount_target(runtime, target):
                target.write_text("user change")
            self.assertEqual(target.read_text(), "user change")
            target.unlink()
            with mount_target(runtime, target):
                replacement = runtime / "replacement"
                replacement.touch()
                os.replace(replacement, target)
            self.assertTrue(target.is_file())
