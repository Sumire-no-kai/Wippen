import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from bench.compaction.probes import Probe
from bench.compaction.runner import cases, cuts_from, run_cut, text_in
from wippen.core.sessions import ResumeError, restore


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
            for path, manifest in cases(None, None, scratch):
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
