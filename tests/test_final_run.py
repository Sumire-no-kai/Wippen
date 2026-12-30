"""Synthetic Harbor subprocesses, no dataset or provider access."""

import contextlib
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from bench.harbor import final_run as runner

FAKE = r"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
def option(key):
    return args[args.index(key) + 1]

if args == ['--version']:
    assert 'OPENAI_API_KEY' not in os.environ
    print(os.environ.get('TEST_VERSION', '0.28.0'))
elif args == ['version', 'show', 'terminal-bench/terminal-bench@4.1.0', '--json']:
    assert 'OPENAI_API_KEY' not in os.environ
    print(json.dumps(dict(package='terminal-bench/terminal-bench',
                          id='45601234-0000-0000-0000-000000000000',
                          content_hash='sha256:' + os.environ.get('TEST_DIGIT', 'c') * 64)))
else:
    assert args[0] == 'run'
    assert option('-d') == 'terminal-bench/terminal-bench@sha256:' + 'c' * 64
    assert option('-k') == option('-n') == '1'
    assert option('--effort') == 'max'
    assert option('--ak') == 'wippen_version=1.2.3'
    assert option('--ae') == 'OPENAI_API_KEY=$' + '{OPENAI_API_KEY}'
    assert not any('override' in arg or 'timeout' in arg for arg in args)
    assert os.environ.get('OPENAI_API_KEY') == 'fixture-secret'
    print('fixture-private', file=sys.stderr)
    task = option('-i')
    case = os.environ.get('SCENARIO')
    dest = Path(option('--jobs-dir')) / option('--job-name') / 'trial'
    dest.mkdir(parents=True)
    if case == 'no-result':
        sys.exit(1)
    unknown = case == 'unknown'
    cost = dict(currency='USD', priced_calls=1, unpriced_calls=int(unknown),
                known_usd='0.75', total_usd=None if unknown else '0.75',
                status='partial' if unknown else 'complete')
    result = dict(task_name=task, agent_result=dict(metadata=dict(
        wippen_cost=cost, wippen_compactions=2, note='fixture-private'),
        n_output_tokens=9, cost_usd=None if unknown else 0.75),
        verifier_result=dict(rewards=dict(reward=1)))
    if case == 'error':
        result.update(exception_info=dict(exception_type='fixture-private',
                                          exception_message='fixture-private'))
    (dest / 'result.json').write_text(json.dumps(result))
    sys.exit(2 if case == 'interrupted' else 0)
"""


class Cohorts(unittest.TestCase):
    def test_direct_launcher_still_requires_a_fresh_output_path(self):
        result = subprocess.run([sys.executable, "-m", "bench.harbor.launch"], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Usage:", result.stderr)

    def test_schedule_matches_runbook_and_separates_parts(self):
        text = (runner.ROOT / "bench/harbor/README.md").read_text()
        selected = []
        for part, groups, size in (("held-out", ["HELD_OUT"], 16),
                                   ("regular", ["SOFTWARE", "OPERATIONS", "SECURITY"], 32)):
            tasks = []
            for group in groups:
                tasks.extend(re.search(rf"^{group}=\(([^)]*)\)", text, re.M)[1].split())
            self.assertEqual(len(tasks), size)
            self.assertEqual(runner.schedule(part), tasks * 5)
            selected.extend(tasks)
        self.assertEqual(len(set(selected)), 48)


@unittest.skipUnless(os.name == "posix", "Linux supervisor needs a POSIX file lock")
class FinalRunTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.root / "out"
        self.state = self.output / "comparison.json"
        executable = self.root / "harbor"
        executable.write_text("#!/usr/bin/env python3\n" + FAKE)
        executable.chmod(0o700)
        self.enterContext(patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ['PATH'],
                                     OPENAI_API_KEY="fixture-secret"))
        self.enterContext(patch.object(runner, "RAM", self.root))
        self.revision = self.enterContext(patch.object(runner, "checkout", return_value="a" * 40))
        self.enterContext(patch.dict(runner.COHORTS, {"held-out": {"A": ["x"]}, "regular": {"B": ["y"]}}))
        self.enterContext(patch.object(runner, "SAMPLES", 2))

    def invoke(self, part="held-out", limit="4", version="1.2.3", **options):
        runner.run(self.output, part, version, "openai/gpt-6.2-sol", Decimal(limit), **options)

    def test_recover_result_before_next_dispatch(self):
        # A supervisor can die after Harbor has committed a result.
        with patch.object(runner, "settle", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.invoke()
        with self.assertRaisesRegex(runner.Paused, "limit"):
            self.invoke(limit="0.50")
        self.assertEqual(len(json.loads(self.state.read_text())["held-out"]), 1)
        self.invoke()
        self.invoke()
        self.invoke("regular")
        state = json.loads(self.state.read_text())
        self.assertEqual([r["task"] for r in state["held-out"]], ["x", "x"])
        self.assertEqual([r["compactions"] for r in state["regular"]], [2, 2])
        self.assertNotIn("compactions", state["held-out"][0])
        self.assertEqual(runner.spent(state), Decimal("3.00"))

    def test_nonzero_exit_keeps_finished_trial_and_does_not_advance_twice(self):
        with patch.dict(os.environ, SCENARIO="interrupted"), self.assertRaisesRegex(runner.Paused, "exited"):
            self.invoke()
        self.invoke()
        self.assertEqual(len(json.loads(self.state.read_text())["held-out"]), 2)

    def test_unknown_charge_blocks_both_parts_even_on_resume(self):
        with patch.dict(os.environ, SCENARIO="unknown"), self.assertRaisesRegex(runner.Paused, "unpriced"):
            self.invoke()
        with self.assertRaisesRegex(runner.Paused, "unpriced"):
            self.invoke(limit="999")
        cost = json.loads(self.state.read_text())["held-out"][0]["cost"]
        self.assertEqual(cost["known_usd"], "0.75")
        self.assertIsNone(cost["total_usd"])

    def test_failure_before_spawn_is_safe_to_resume(self):
        with patch.object(runner, "start_run", side_effect=FileNotFoundError), self.assertRaises(OSError):
            self.invoke()
        self.assertIsNone(json.loads(self.state.read_text())["pending"])
        self.invoke()
        self.assertEqual(len(json.loads(self.state.read_text())["held-out"]), 2)

    def test_no_result_is_not_permission_to_replay(self):
        with patch.dict(os.environ, SCENARIO="no-result"), self.assertRaisesRegex(runner.Paused, "unique"):
            self.invoke()
        with self.assertRaisesRegex(runner.Paused, "unique"):
            self.invoke()

    def test_redaction_and_input_pipe(self):
        del os.environ["OPENAI_API_KEY"]
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("fixture-secret\n")), patch.dict(os.environ, SCENARIO="error"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.invoke(stdin_key=True)
        row = json.loads(self.state.read_text())["held-out"][0]
        self.assertEqual((row["reward"], row["error_type"]), (0, "OtherError"))
        self.assertFalse(list(self.root.glob("wippen-*")))
        for text in [out.getvalue(), *(p.read_text() for p in self.output.rglob("*") if p.is_file())]:
            self.assertNotIn("fixture-", text)

    def test_freeze_all_inputs_and_enforce_order(self):
        with self.assertRaisesRegex(runner.Paused, "held-out"):
            self.invoke("regular")
        with self.assertRaisesRegex(runner.Paused, "limit"):
            self.invoke(limit="0")
        with self.assertRaisesRegex(runner.Paused, "identity"):
            self.invoke(version="1.2.4")
        with patch.dict(os.environ, TEST_DIGIT="a"), self.assertRaisesRegex(runner.Paused, "identity"):
            self.invoke()
        with patch.dict(os.environ, TEST_VERSION="0.29.0"), self.assertRaisesRegex(runner.Paused, "Harbor"):
            self.invoke()
        self.revision.return_value = "b" * 40
        with self.assertRaisesRegex(runner.Paused, "identity"):
            self.invoke()
        self.assertFalse(json.loads(self.state.read_text())["held-out"])
