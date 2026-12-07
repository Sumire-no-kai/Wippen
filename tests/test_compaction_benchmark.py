import json
import os
from collections import Counter
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from bench.compaction.probes import Probe
from bench.compaction.runner import cases, cuts_from, recover_visible_outputs, run_cut, table, text_in
from wippen.core.messages import Conversation, ToolMessage, ToolResult
from wippen.core.saved_outputs import OutputStore, SavedOutput
from wippen.core.sessions import ResumeError, restore
from wippen.tools.workspace import TEXT_LIMIT


class CompactionBenchmarkTests(TestCase):
    def test_replay_boundaries_use_the_original_log(self):
        with TemporaryDirectory() as tmp:
            path, manifest = next(cases(None, None, Path(tmp)))
            cuts = cuts_from(manifest)
            original = path.read_bytes()
            started = json.loads(original.splitlines()[0])["data"]
            states = [restore(path, started, through_sequence=cut.sequence) for cut in cuts]
            self.assertEqual([state.sequence for state in states], [cut.sequence for cut in cuts])
            self.assertNotIn("One more check", text_in(states[0].conversation))
            self.assertIn("One more check", text_in(states[1].conversation))
            self.assertIn("Synthetic handoff.", text_in(states[2].conversation))
            self.assertTrue(all(state.untrusted for state in states))
            self.assertEqual(path.read_bytes(), original)
            with self.assertRaisesRegex(ResumeError, "ends before"):
                restore(path, started, through_sequence=states[2].sequence + 1)

    def test_exact_scoring_does_not_accept_a_qualified_permission(self):
        probe = Probe.from_record({
            "category": "constraint", "question": "May this run?", "answer": "DENY",
            "evidence": ["Never touch migrations/."],
        })
        self.assertTrue(probe.matches("DENY\n"))
        self.assertFalse(probe.matches("DENY unless convenient"))
        self.assertFalse(probe.available("Touch migrations/."))
        self.assertTrue(probe.available("The user said: Never touch migrations/."))

    def test_fake_pipeline_exercises_both_native_adapters(self):
        with TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            counts = Counter()
            for path, manifest in cases(None, None, scratch, selected=("cache", "parser", "worker")):
                cut = cuts_from(manifest)[0]
                raw = run_cut(path, cut, "uncompacted", scratch, 90_000)
                handoff = run_cut(path, cut, "handoff", scratch, 90_000)
                native = run_cut(path, cut, "native", scratch, 90_000)
                self.assertEqual(raw["compaction_calls"], 0)
                self.assertEqual(handoff["status"], "ok")
                self.assertEqual(handoff["compaction_calls"], 1)
                self.assertGreater(handoff["changed_earlier_messages"], 0)
                self.assertLess(handoff["window_tokens_estimated"], raw["window_tokens_estimated"])
                self.assertEqual(raw["probes"][-1]["retention"], "recoverable")
                if native is not None:
                    self.assertEqual(native["status"], "ok")
                    self.assertEqual(native["compaction_calls"], 1)
                    counts[path.stem] += 1
            self.assertEqual(counts, {"cache": 1, "parser": 1})

    def test_recovered_output_keeps_text_that_crosses_a_read_back_page(self):
        # The two bytes of "é" straddle the read-back tool's first page edge.
        data = ("x" * (TEXT_LIMIT - 1) + "éBOUNDARY_FACT\n").encode()
        saved = SavedOutput("a" * 32, len(data), sha256(data).hexdigest(), False)
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.jsonl"
            record = {"event": "tool.finished", "data": {"call_id": "call-1", "saved_output": {
                "id": saved.id, "size_bytes": saved.size_bytes, "sha256": saved.sha256, "capped": False,
            }}}
            log.write_text(json.dumps(record) + "\n", encoding="utf-8")
            archive = Path(tmp) / "session.outputs"
            archive.mkdir(mode=0o700)
            with os.fdopen(os.open(archive / saved.id, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(data)
            window = Conversation("task", (ToolMessage((ToolResult("call-1", saved.note(), saved_output=saved),)),))
            recovered = recover_visible_outputs(window, OutputStore(log))
        self.assertIn("éBOUNDARY_FACT", recovered)
        self.assertNotIn("\ufffd", recovered)

    def test_forced_offline_masking_is_labelled_hypothetical(self):
        with TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            path, manifest = next(cases(None, None, scratch))
            cut = cuts_from(manifest)[0]
            masked = run_cut(path, cut, "layer1", scratch, 90_000)
            baseline = run_cut(path, cut, "current", scratch, 90_000)
        self.assertEqual(masked["masking"], "hypothetical")
        self.assertIsNone(baseline["masking"])
        rendered = table([masked, baseline])
        self.assertIn("| layer1 (hypothetical masking) |", rendered)
        self.assertIn("| current |", rendered)


    def test_long_fixture_replays_four_compactions_per_strategy(self):
        from bench.compaction.runner import STRATEGIES

        with TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            path, manifest = next(cases(None, None, scratch, selected=("long-session",)))
            cuts = cuts_from(manifest)
            for strategy in STRATEGIES:
                with self.subTest(strategy=strategy):
                    chain = []
                    rows = [run_cut(path, cut, strategy, scratch, 90_000, chain=chain) for cut in cuts]
                    self.assertEqual([row["status"] for row in rows], ["ok"] * 4)
                    if strategy == "uncompacted":
                        self.assertEqual(chain, [])
                    else:
                        self.assertEqual(rows[-1]["chained_compactions"], 4)
                    if strategy == "handoff-layer3":
                        self.assertEqual(rows[-1]["verified_constraint_quotes"], 4)
                        recall, = [probe for probe in rows[-1]["probes"] if probe["category"] == "recall"]
                        self.assertEqual(recall["retention"], "recoverable")

    def test_worker_has_a_real_child_fixture_with_excluded_content(self):
        from bench.compaction.fixture_cases import CHILD_FILE, CHILD_INPUT

        with TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            path, manifest = next(cases(None, None, scratch, selected=("worker",)))
            child = (scratch / "synthetic-child.jsonl").read_text(encoding="utf-8")
            self.assertIn(CHILD_FILE, child)
            self.assertIn(CHILD_INPUT, child)
            cut = cuts_from(manifest)[-1]
            result = run_cut(path, cut, "layer3", scratch, 90_000)
            exclusions = [probe for probe, score in zip(cut.probes, result["probes"]) if probe.absent and score["correct"]]
            self.assertEqual(len(exclusions), 2)
