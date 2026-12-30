"""Only artificial trial directories and trial identifiers."""

from contextlib import redirect_stdout, redirect_stderr
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from bench.harbor import final_run, report
from test_final_run import FAKE

MODEL = "openai/gpt-6.2-sol"
VERSION = "1.2.3"


def sample(task, reward, error=None):
    return dict(task=task, reward=reward, error_type=error, tokens=dict(n_input_tokens=5, n_cache_tokens=3),
                cost=dict(total_usd="0.25"), compactions=0)


class ComparisonReportTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(report.COHORTS, {"regular": {"A": ["x", "y"], "B": ["z"]},
                                                    "held-out": {"C": ["other"]}}))
        self.enterContext(patch.object(report, "DRAWS", 250))
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.job = self.directory / "row"
        self.ours = self.directory / "wippen"
        self.ids = self.directory / "ids"
        self.ids.write_text("a\nb\n")
        self.selected = [sample(t, 1) for t in "xyz" for _ in range(5)]

    def test_paired_pass_rates_error_precedence_and_credible_intervals(self):
        rows = list(self.selected)
        rows[1] = dict(sample("x", 1, "AgentTimeoutError"), compactions=1)
        rows[5] = sample("y", 0)
        rows[6] = dict(rows[6], compactions=None)
        result = report.compare("regular", MODEL, VERSION, rows, self.selected)
        a = result["categories"]["A"]["wippen"]
        self.assertEqual((a["errors"], a["timeouts"], a["pass@1"], a["pass^5"]), (1, 1, .8, 0))
        self.assertEqual(a["tokens"]["n_input_tokens"]["mean"], 5)
        self.assertEqual(a["tokens"]["n_output_tokens"]["missing"], 10)
        self.assertEqual(float(a["usd"]["mean"]), .25)
        self.assertEqual(result["overall"]["wippen"]["pass^5"], 1 / 3)
        self.assertEqual(result["compactions"]["unknown"], 1)
        self.assertEqual(result["compactions"]["compacted"], {"n": 1, "pass@1": 0})
        self.assertEqual(result["compactions"]["uncompacted"]["pass@1"], 12 / 13)
        self.assertEqual(result["tasks"]["x"]["wippen_minus_row"]["pass^5"]["observed"], -1)
        # Even identical perfect runs have finite sample uncertainty.
        for stat in result["tasks"]["z"]["wippen_minus_row"].values():
            lo, hi = stat["credible_95"]
            self.assertLess(lo, 0)
            self.assertGreater(hi, 0)
        self.assertEqual(result, report.compare("regular", MODEL, VERSION, rows, self.selected))

    def test_missing_price_does_not_remove_reward_or_imply_zero(self):
        rows = list(self.selected)
        rows[0] = dict(rows[0], cost={"total_usd": None, "known_usd": "0.1"})
        result = report.compare("regular", MODEL, VERSION, rows, self.selected[:-1])
        self.assertEqual(result["tasks"]["x"]["wippen"]["pass@1"], 1)
        self.assertIsNone(result["overall"]["wippen"]["usd"]["mean"])
        self.assertEqual(result["overall"]["wippen"]["usd"]["missing"], 1)
        self.assertIsNone(result["overall"]["wippen_minus_row"])
        self.assertEqual(result["overall"]["row"]["missing_rewards"], 1)
        self.assertIsNotNone(result["categories"]["A"]["wippen_minus_row"])
        self.assertIsNone(result["categories"]["B"]["row"]["pass^5"])
        self.assertIsNone(result["tasks"]["z"]["row"]["pass@1"])

    def test_reject_wrong_cohort_and_excess_trials(self):
        for extra in ("other", "x"):
            with self.assertRaises((KeyError, ValueError)):
                report.compare("regular", MODEL, VERSION, self.selected + [sample(extra, 1)], [])

    def write_trial(self, root, name, identifier):
        agent, release, job = report.ROWS[MODEL]
        if root == self.ours:
            agent, release = "wippen", VERSION
        trial = dict(task_name="terminal-bench/x", id=identifier, agent_info=dict(name=agent, version=release),
                     config=dict(job_id=job, agent=dict(model_name=MODEL, kwargs=dict(
                         reasoning_effort="max", wippen_version=VERSION))),
                     agent_result=dict(n_output_tokens=2, cost_usd=.5), verifier_result=dict(rewards=dict(reward=1)))
        directory = root / ("x__" + name)
        directory.mkdir(parents=True)
        result = directory / "result.json"
        result.write_text(json.dumps(trial))
        return result

    def cli(self, *source):
        out = io.StringIO()
        with patch.object(sys, "argv", ["report", "--part", "regular", "--model", MODEL, "--wippen-version",
                                       VERSION, "--row", str(self.job), "--row-ids", str(self.ids), *map(str, source)]), \
                redirect_stdout(out):
            report.main()
        return json.loads(out.getvalue())

    def test_read_selected_results_only_and_distinguish_two_ledgers(self):
        self.write_trial(self.job, "selected", "a")
        self.write_trial(self.job, "different", "not-in-row")
        trial = self.write_trial(self.ours, "one", "ours")
        # An unscored trial still contributes its known telemetry.
        raw = json.loads(trial.read_text())
        del raw["verifier_result"]
        trial.write_text(json.dumps(raw))
        outside = self.job / "other__skip"
        outside.mkdir()
        (outside / "result.json").write_text("invalid")
        result = self.cli("--wippen-job", self.ours)
        self.assertEqual(result["overall"]["row"]["observed"], 1)
        self.assertEqual(result["overall"]["row"]["usd"]["known_sum"], "0.5")
        self.assertEqual(result["overall"]["wippen"]["missing_rewards"], 15)
        self.assertEqual(result["overall"]["wippen"]["tokens"]["n_output_tokens"]["known_sum"], 2)
        self.assertEqual(result["overall"]["wippen"]["usd"]["missing"], 15)
        self.assertNotIn("other", result["tasks"])

    def test_checkpoint_and_row_identity(self):
        path = self.write_trial(self.job, "selected", "a")
        state = self.directory / "comparison.json"
        state.write_text(json.dumps({"pin": dict(model=MODEL, effort="max", dataset=report.TAG,
                                                 wippen_version=VERSION), "regular": self.selected,
                                     "lost": [dict(part="held-out", slot=1), dict(part="regular", slot=2)]}))
        result = self.cli("--checkpoint", state)
        self.assertEqual(result["overall"]["wippen"]["observed"], 15)
        self.assertEqual(result["wippen_lost_attempts"], 1)
        raw = json.loads(path.read_text())
        raw["config"]["agent"]["model_name"] = "private-fixture"
        path.write_text(json.dumps(raw))
        out = io.StringIO()
        with redirect_stderr(out), self.assertRaises(SystemExit):
            self.cli("--checkpoint", state)
        self.assertNotIn("private-fixture", out.getvalue())

    def test_unsettled_slots_are_missing_even_when_later_results_are_ready(self):
        self.write_trial(self.job, "selected", "a")
        path = self.directory / "comparison.json"
        snapshot = {"pin": dict(model=MODEL, effort="max", dataset=report.TAG, wippen_version=VERSION),
                    "regular": [None, sample("y", 1), sample("z", 0)], "lost": []}
        path.write_text(json.dumps(snapshot))
        result = self.cli("--checkpoint", path)
        self.assertEqual(result["overall"]["wippen"]["observed"], 2)
        self.assertEqual(result["tasks"]["x"]["wippen"]["observed"], 0)
        self.assertIsNone(result["overall"]["wippen_minus_row"])

    @unittest.skipUnless(os.name == "posix", "The runner needs a POSIX file lock")
    def test_checkpoint_matches_the_retained_jobs_without_pricing_the_reserve(self):
        self.write_trial(self.job, "selected", "a")
        executable = self.directory / "harbor"
        executable.write_text("#!/usr/bin/env python3\n" + FAKE)
        executable.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.directory) + os.pathsep + os.environ["PATH"],
                        OPENAI_API_KEY="fixture-secret", SCENARIO="unknown"), \
                patch.object(final_run, "checkout", return_value="a" * 40), \
                patch.dict(report.COHORTS, {"held-out": {"C": []}}), patch.object(final_run, "SAMPLES", 1):
            final_run.run(self.ours, "regular", VERSION, MODEL, Decimal(10),
                          concurrency=2, reserve=Decimal("0.50"))
        checkpoint = self.cli("--checkpoint", self.ours / "comparison.json")
        jobs = sorted((self.ours / "regular").glob("*/jobs/sample"))
        self.assertEqual(len(jobs), 3)
        source = [arg for directory in jobs for arg in ("--wippen-job", directory)]
        direct = self.cli(*source)
        self.assertEqual(checkpoint.pop("wippen_lost_attempts"), 0)
        self.assertIsNone(direct.pop("wippen_lost_attempts"))
        self.assertEqual(direct, checkpoint)
        self.assertEqual(direct["overall"]["wippen"]["observed"], 3)
        self.assertEqual(direct["overall"]["wippen"]["usd"], dict(missing=15, known_sum=None, mean=None))
        self.assertEqual(direct["compactions"]["compacted"]["n"], 3)
        self.assertNotIn("fixture-", str(direct))

    def test_duplicate_trial_and_mismatched_job_rejected(self):
        first = self.write_trial(self.job, "selected", "a")
        self.write_trial(self.job, "again", "a")
        with self.assertRaisesRegex(ValueError, "duplicate"):
            list(report.selected_results([self.job], "regular", MODEL, row_ids={"a"}))
        raw = json.loads(first.read_text())
        raw["id"] = "b"
        raw["config"]["job_id"] = "unrelated"
        first.write_text(json.dumps(raw))
        with self.assertRaisesRegex(ValueError, "different leaderboard"):
            list(report.selected_results([self.job], "regular", MODEL, row_ids={"b"}))

    def test_held_out_no_compaction_or_private_text(self):
        rows = [dict(sample("other", 1), note="private-fixture")] * 5
        result = report.compare("held-out", "anthropic/claude-haiku-5-5", VERSION, rows, rows)
        self.assertEqual(set(result["tasks"]), {"other"})
        self.assertIsNone(result["compactions"])
        self.assertNotIn("private-fixture", str(result))
        self.assertIn("clear_thinking", str(result["request_notes"]))
