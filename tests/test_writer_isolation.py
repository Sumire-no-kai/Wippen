"""Check every writer scenario and report fixture measurements on CI hosts."""

import json
import os
import sys
from unittest import TestCase

from bench.writer_isolation import BASE, CASES, digest, trial


class WriterIsolationTests(TestCase):
    def test_serial_and_isolated_preserve_every_append(self):
        for scenario in CASES:
            with self.subTest(scenario=scenario):
                serial, isolated = (trial(scenario, mode) for mode in (False, True))
                for result in (serial, isolated):
                    if os.environ.get("GITHUB_ACTIONS"):
                        print("writer-bench", sys.platform, json.dumps(result), flush=True)
                    self.assertEqual(result["base"], serial["base"])
                    self.assertEqual(result["final"], serial["final"])
                    before = BASE + (b"staged\nunstaged\n" if scenario == "dirty" else b"")
                    a = before + b"first\n" + (b"second\n" if scenario == "conflict" else b"")
                    self.assertEqual(result["final"]["a"], digest(a))
                    self.assertEqual(result["final"]["b"], digest(BASE if scenario == "conflict" else BASE + b"second\n"))
                    if scenario == "dirty":
                        self.assertEqual(result["final"]["local"], digest(b"untracked\n"))
                self.assertEqual(isolated["proposals"], [digest(BASE + line) for line in (b"first\n", b"second\n")])
                self.assertEqual(len(isolated["stops"]), int(scenario != "independent"))
                self.assertEqual(len(serial["stops"]), int(scenario == "interrupt"))
                if scenario in ("dirty", "checkout"):
                    self.assertEqual(isolated["stops"][0]["parent"], isolated["original"])
                if scenario in ("conflict", "interrupt"):
                    self.assertEqual(isolated["stops"][0]["parent"]["a"], digest(BASE + b"first\n"))
