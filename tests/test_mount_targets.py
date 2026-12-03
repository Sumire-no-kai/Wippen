"""Independent harness processes can lease the same host mount target."""

import multiprocessing
import os
from pathlib import Path
import tempfile
import unittest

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
