"""Search durable history and bounded saved output without a model request."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from wippen.core.events import EventLog
from wippen.core.messages import ToolCall
from wippen.core.saved_outputs import OutputStore
from wippen.core.tool_batches import execute_tool_batch
from wippen.tools.builtins import builtin_registry
from wippen.tools.recall import matching_excerpt
from wippen.tools.workspace import TEXT_LIMIT, Workspace


class RecallTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.log = self.enterContext(EventLog(self.root / "logs"))
        self.registry, _ = builtin_registry(Workspace(self.root), self.log)
        self.log.append("session.started", task=None, workdir=str(self.root))

    def ask(self, **arguments):
        result, = execute_tool_batch(
            (ToolCall("query", "recall", arguments),), self.registry, self.log, 1, available_tokens=None,
        ).results
        self.assertFalse(result.is_error, result.text)
        return result.text

    def test_matches_typed_text_removed_from_model_window(self):
        self.log.append("user.message", text="expanded reference", typed="Check 京都大学 and Ｓtraße.")
        self.log.append("context.compacted", window={"messages": [
            {"role": "user", "kind": "compaction_resume", "text": "A new handoff"},
        ]})
        self.assertIn("Sequence 2\nCheck 京都大学 and Ｓtraße.", self.ask(query="京都"))
        self.assertIn("Check 京都大学 and Ｓtraße.", self.ask(query="STRASSE"))
        self.assertIn("A new handoff", self.ask(query="handoff"))
        self.assertNotIn("Sequence 2", self.ask(query="expanded reference"))
        self.assertFalse(self.log.untrusted)

    def test_saved_output_contains_unseen_text_and_byte_offset(self):
        store = OutputStore(self.log.path)
        before = ("日本語\n" * 10_000).encode()
        with store.capture() as capture:
            capture.add(before)
            capture.add("Exact 中段診断\nSecond line\n".encode())
            capture.add(before)
            output = capture.finish()
        self.log.append("tool.finished", text="Preview only", saved_output=output.__dict__)
        result = self.ask(query="中段診断\nSECOND")
        self.assertIn(f"Saved output {output.id}, byte ", result)
        self.assertIn("Exact 中段診断", result)
        offset = int(result.split(", byte ")[1].split(" ")[0])
        self.assertLessEqual(offset, len(before))
        self.assertIn("中段診断".encode(), store.read_output(output)[offset:offset + 100])

    def test_results_and_sequence_stay_inside_byte_limit(self):
        self.log.append("user.message", text="漢" * (TEXT_LIMIT + 1))
        result = self.ask(sequence=2)
        self.assertTrue(result.startswith("Sequence 2\n"))
        self.assertIn("Record exceeds", result)
        self.assertLessEqual(len(result.encode()), TEXT_LIMIT)
        for _ in range(50):
            self.log.append("user.message", text="漢" * 350)
        result = self.ask(query="漢")
        self.assertIn("additional hits omitted", result)
        self.assertLessEqual(len(result.encode()), TEXT_LIMIT)

    def test_parallel_reads_have_the_owning_history(self):
        self.log.append("user.message", text="Known detail")
        calls = tuple(ToolCall(str(index), "recall", {"query": "Known"}) for index in range(2))
        self.assertTrue(self.registry.can_run_concurrently("recall"))
        batch = execute_tool_batch(calls, self.registry, self.log, 1, available_tokens=None)
        self.assertEqual([item.is_error for item in batch.results], [False, False])
        self.assertTrue(all("Known detail" in item.text for item in batch.results))

    def test_match_is_literal_and_returns_exact_text(self):
        self.assertEqual(matching_excerpt("Straße", "strasse"), (0, "Straße"))
        self.assertIsNone(matching_excerpt("progress", "pro.*"))
