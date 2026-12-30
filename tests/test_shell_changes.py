import os
import shutil
import unittest

from bench.shell_changes import measure, predict


class ShellChangesTests(unittest.TestCase):
    def test_operands_do_not_expand_globs(self):
        self.assertEqual(predict("printf text >> 'quoted output'"), {"quoted output"})
        self.assertEqual(predict("format *.txt x.txt"), {"x.txt"})

    @unittest.skipUnless(os.name == "posix" and shutil.which("git"), "Requires /bin/sh and Git")
    def test_disposable_worktrees(self):
        results = {row["case"]: row for row in measure(1)["cases"]}
        self.assertEqual(results["append"]["changed"], ["b.txt"])
        self.assertEqual(results["unchanged"]["changed"], [])
        self.assertEqual(results["format"]["checks"]["operands"]["false"], ["same.txt"])
        self.assertEqual(results["glob"]["checks"]["operands"]["missed"], ["a.txt", "b.txt"])
        self.assertEqual(results["glob"]["checks"]["drift"]["missed"], ["b.txt"])
        self.assertEqual(results["generate"]["changed"], ["build/cache.bin", "summary.md"])
        for case, result in results.items():
            snapshots = result["checks"]["snapshots"]
            self.assertEqual(snapshots["missed"], [])
            self.assertEqual(snapshots["false"], ["other.txt"] if case == "unrelated" else [])
        self.assertEqual(results["unrelated"]["checks"]["drift"]["false"], ["other.txt"])
