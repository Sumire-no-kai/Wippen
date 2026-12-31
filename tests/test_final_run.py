"""Synthetic Harbor subprocesses, no dataset or provider access."""

import contextlib
from decimal import Decimal
from functools import partial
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
    root = Path(option('--jobs-dir')).parent
    dest = root / 'jobs' / option('--job-name') / (task.split('/')[-1] + '__' + root.name)
    dest.mkdir(parents=True)
    (dest / 'agent.log').write_text('fixture-private')
    if case == 'no-result':
        sys.exit(1)
    if case in ('concurrent', 'partial'):
        # Rendezvous makes the overlap deterministic, even on a busy host.
        import time
        (root / 'ready').touch()
        deadline = time.monotonic() + 10
        def ready():
            if case == 'partial':
                return (root.parent / '0003/ready').exists()
            if root.name == '0002':
                return (root.parent / '0001/ready').exists()
            state = json.loads((root.parent.parent / 'comparison.json').read_bytes())
            return len(state['held-out']) == 2 and state['held-out'][1] is not None
        while not ready():
            if time.monotonic() >= deadline:
                sys.exit(1)
            time.sleep(.01)
        if case == 'partial' and root.name == '0001':
            sys.exit(1)
    unknown = case == 'unknown'
    cost = dict(currency='USD', priced_calls=1, unpriced_calls=int(unknown),
                known_usd='0.75', total_usd=None if unknown else '0.75',
                status='partial' if unknown else 'complete')
    result = dict(id='sample-' + root.name, task_name=task, agent_info=dict(name='wippen'),
        config=dict(agent=dict(model_name=option('-m'), kwargs=dict(
            reasoning_effort=option('--effort'), wippen_version=option('--ak').split('=')[1]))),
        agent_result=dict(metadata=dict(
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
        self.revision = self.enterContext(patch.object(runner, "checkout", return_value="a" * 40))
        self.enterContext(patch.dict(runner.COHORTS, {"held-out": {"A": ["x"]}, "regular": {"B": ["y"]}}))
        self.enterContext(patch.object(runner, "SAMPLES", 2))

    def invoke(self, part="held-out", limit="4", version="1.2.3", **options):
        # On macOS, a child that inherited the lock but failed to start can
        # keep it for some milliseconds after Popen reaped it. Wait for that
        # child only here. The runner refuses a held lock and needs Linux.
        if self.output.exists():
            import fcntl  # Windows has no such module.

            with (self.output / "lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
        runner.run(self.output, part, version, "openai/gpt-6.2-sol", Decimal(limit), **options)

    def test_second_supervisor_is_refused_while_the_first_holds_the_lock(self):
        import fcntl

        self.invoke()
        before = self.state.read_bytes()
        with (self.output / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                runner.run(self.output, "regular", "1.2.3", "openai/gpt-6.2-sol", Decimal("4"))
        self.assertEqual(self.state.read_bytes(), before)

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
        missing = partial(runner.start_run, harbor=str(self.root / "missing"))
        with patch.object(runner, "start_run", missing), self.assertRaises(FileNotFoundError):
            self.invoke()
        self.assertEqual(json.loads(self.state.read_text())["held-out"], [])
        self.assertEqual(list((self.output / "held-out").iterdir()), [])
        self.invoke()
        self.assertEqual(len(json.loads(self.state.read_text())["held-out"]), 2)

    def test_no_result_is_not_permission_to_replay(self):
        with patch.dict(os.environ, SCENARIO="no-result"), self.assertRaisesRegex(runner.Paused, "unique"):
            self.invoke()
        with self.assertRaisesRegex(runner.Paused, "unique"):
            self.invoke()
        # The console is the only trace of a launch that failed this early.
        log = self.output / "held-out/0001/harbor.log"
        self.assertEqual(log.read_text(), "fixture-private\n")
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_lost_trial_runs_again_on_request_and_its_charge_is_reserved(self):
        with patch.dict(os.environ, SCENARIO="no-result"), self.assertRaisesRegex(runner.Paused, "unique"):
            self.invoke()
        # The host can also stop while Harbor writes the result.
        torn = next((self.output / "held-out/0001/jobs/sample").iterdir()) / "result.json"
        torn.write_text('{"task_name": "terminal-b')
        with self.assertRaises(ValueError):
            self.invoke(rerun_lost=True)
        again = dict(reserve=Decimal("0.5"), rerun_lost=True)
        with self.assertRaisesRegex(runner.Paused, "limit"):
            self.invoke(limit="0.5", **again)
        # The slot is free now, but only the same request runs it.
        with self.assertRaisesRegex(runner.Paused, "unique"):
            self.invoke(reserve=Decimal("0.5"))
        missing = partial(runner.start_run, harbor=str(self.root / "missing"))
        with patch.object(runner, "start_run", missing), self.assertRaises(FileNotFoundError):
            self.invoke(**again)
        self.invoke(**again)
        state = json.loads(self.state.read_text())
        self.assertEqual(state["lost"], [{"part": "held-out", "slot": 1}])
        self.assertEqual([r["task"] for r in state["held-out"]], ["x", "x"])
        self.assertEqual(runner.spent(state, Decimal("0.5")), Decimal("2"))
        self.assertEqual(len(list((self.output / "held-out/0001.lost-1").glob("jobs/sample/*/agent.log"))), 1)
        with self.assertRaisesRegex(runner.Paused, "unpriced"):
            self.invoke("regular")

    def test_rerun_fills_only_the_lost_slot(self):
        with patch.dict(runner.COHORTS, {"held-out": {"A": ["x", "z"]}}):
            with patch.dict(os.environ, SCENARIO="partial"), patch.object(
                    runner, "settle", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                self.invoke(concurrency=3)
            with self.assertRaisesRegex(runner.Paused, "unique"):
                self.invoke()
            again = dict(reserve=Decimal("0.5"), rerun_lost=True, limit="100")
            before = json.loads(self.state.read_text())["held-out"]
            self.assertEqual([r and r["task"] for r in before], [None, "z", "x"])
            self.invoke(concurrency=2, **again)
            after = json.loads(self.state.read_text())["held-out"]
            self.assertEqual([r["task"] for r in after], ["x", "z", "x", "z"])
            self.assertEqual(after[1:3], before[1:])

    def test_regular_part_waits_for_a_released_slot(self):
        self.invoke()
        state = json.loads(self.state.read_text())
        state["held-out"][0] = None
        self.state.write_text(json.dumps(state))
        folder = self.output / "held-out/0001"
        result, = folder.glob("jobs/sample/*/result.json")
        again = dict(reserve=Decimal("0.5"), rerun_lost=True)
        # A readable outcome is never replaced by another attempt.
        result.write_text(json.dumps(dict(task_name="another")))
        with self.assertRaisesRegex(runner.Paused, "unique"):
            self.invoke(**again)
        self.assertTrue(folder.is_dir())
        result.unlink()
        with self.assertRaisesRegex(runner.Paused, "held-out"):
            self.invoke("regular", **again)
        self.invoke(**again)
        self.invoke("regular", reserve=Decimal("0.5"))

    def test_redaction_and_input_pipe(self):
        del os.environ["OPENAI_API_KEY"]
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("fixture-secret\n")), patch.dict(os.environ, SCENARIO="error"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.invoke(stdin_key=True)
        row = json.loads(self.state.read_text())["held-out"][0]
        self.assertEqual((row["reward"], row["error_type"]), (0, "OtherError"))
        self.assertFalse(list(self.root.glob("wippen-*")))
        for text in [out.getvalue(), self.state.read_text(), (self.output / "lock").read_text()]:
            self.assertNotIn("fixture-", text)
        for file in self.output.rglob("*"):
            if file.is_file():
                self.assertNotIn("fixture-secret", file.read_text())

    def test_unpriced_reserve_is_added_to_known_cost_only_for_admission(self):
        with patch.dict(os.environ, SCENARIO="unknown"), self.assertRaisesRegex(runner.Paused, "unpriced"):
            self.invoke()
        initial = self.state.read_bytes()
        with self.assertRaisesRegex(runner.Paused, "limit"):
            self.invoke(limit="1", reserve=Decimal("0.25"))
        self.assertEqual(self.state.read_bytes(), initial)
        with patch.dict(os.environ, SCENARIO="unknown"):
            self.invoke(limit="2", reserve=Decimal("0.25"))
        state = json.loads(self.state.read_text())
        self.assertEqual(runner.spent(state, Decimal("0.25")), Decimal("2"))
        self.assertEqual([r["cost"]["total_usd"] for r in state["held-out"]], [None, None])
        with self.assertRaisesRegex(runner.Paused, "unpriced"):
            self.invoke("regular")
        with self.assertRaisesRegex(runner.Paused, "limit"):
            self.invoke("regular", limit="2", reserve=Decimal("0.25"))

    def test_retained_evidence_is_private_and_not_replaced_on_resume(self):
        self.invoke()
        for index in (1, 2):
            folder = self.output / "held-out" / f"{index:04d}"
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
            self.assertEqual(folder.parent.stat().st_mode & 0o777, 0o700)
            log, = folder.glob("jobs/sample/*/agent.log")
            self.assertEqual(log.read_text(), "fixture-private")
            self.assertNotIn("fixture-private", self.state.read_text())
            before = log.stat()
            self.invoke()
            self.assertTrue(os.path.samestat(before, log.stat()))

    def test_concurrent_jobs_drain_at_the_limit_without_starting_another(self):
        with patch.dict(runner.COHORTS, {"held-out": {"A": ["x", "z"]}}):
            with patch.dict(os.environ, SCENARIO="concurrent"), self.assertRaisesRegex(runner.Paused, "limit"):
                self.invoke(limit="0.5", concurrency=2)
            rows = json.loads(self.state.read_text())["held-out"]
            self.assertEqual([row["task"] for row in rows], ["x", "z"])
            self.assertEqual(len(list(self.output.rglob("agent.log"))), 2)
            self.invoke()
            self.assertEqual(len(list(self.output.rglob("agent.log"))), 4)

    def test_restart_imports_every_finished_slot_even_after_an_unfinished_one(self):
        with patch.dict(runner.COHORTS, {"held-out": {"A": ["x", "z"]}}):
            with patch.dict(os.environ, SCENARIO="partial"), patch.object(
                    runner, "settle", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                self.invoke(concurrency=3)
            with self.assertRaisesRegex(runner.Paused, "unique"):
                self.invoke(concurrency=2)
            rows = json.loads(self.state.read_text())["held-out"]
            self.assertEqual([r and r["task"] for r in rows], [None, "z", "x"])
            self.assertEqual(len(list(self.output.rglob("agent.log"))), 3)
            # Restore the previously missing result from synthetic evidence.
            folder = self.output / "held-out"
            fixture, = (folder / "0003").glob("jobs/sample/*/result.json")
            missing, = (folder / "0001").glob("jobs/sample/*/agent.log")
            missing.with_name("result.json").write_bytes(fixture.read_bytes())
            self.invoke()
            self.assertEqual([r["task"] for r in json.loads(self.state.read_text())["held-out"]],
                             ["x", "z", "x", "z"])
            self.assertEqual(len(list(self.output.rglob("agent.log"))), 4)

    def test_reject_non_positive_options_before_launch(self):
        for options in (dict(concurrency=0), dict(concurrency=-1), dict(reserve=Decimal(0)),
                        dict(reserve=Decimal("-1"))):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.invoke(**options)
        self.assertFalse(self.state.exists())

    def test_reserve_does_not_authorize_an_inconsistent_ledger(self):
        with self.assertRaisesRegex(runner.Paused, "limit"):
            self.invoke(limit="0.1")
        state = json.loads(self.state.read_text())
        state["held-out"][0]["cost"].update(invalid_trials=1, total_usd=None)
        self.state.write_text(json.dumps(state))
        with self.assertRaisesRegex(runner.Paused, "inconsistent"):
            self.invoke(reserve=Decimal("0.1"))
        self.assertEqual(len(list(self.output.rglob("agent.log"))), 1)

    def test_refuse_exposed_directory_and_preserve_unexpected_evidence(self):
        folder = self.output / "held-out"
        self.output.mkdir(mode=0o700)
        folder.mkdir()
        folder.chmod(0o755)
        with self.assertRaisesRegex(runner.Paused, "private"):
            self.invoke()
        folder.chmod(0o700)
        (folder / "0001").mkdir()
        marker = folder / "0001" / "receipt"
        marker.write_text("keep")
        with self.assertRaisesRegex(runner.Paused, "exists"):
            self.invoke()
        self.assertEqual(marker.read_text(), "keep")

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
