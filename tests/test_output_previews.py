from unittest import TestCase

from bench.output_previews import BUDGET, CASES, measure, outline


class PreviewTests(TestCase):
    def test_read_back_only_available_evidence(self):
        digest = measure("complete")[0]["digest"]
        self.assertIsNotNone(digest)
        for case in CASES:
            with self.subTest(case=case):
                row, current, preview = measure(case)
                available = case in {"complete", "cap-after", "invalid"}
                self.assertNotIn("Record mismatch", current)
                self.assertIn("omitted", current)
                self.assertIn("Incomplete preview", preview)
                self.assertEqual(row["digest"], digest if available else None)
                self.assertEqual("Read error excerpt" in preview, available)
                if available:
                    self.assertLess(row["offset"], row["stored"])
                if case.startswith("cap"):
                    self.assertIn("Partial archive", preview)
                if case == "cap-inside":
                    self.assertGreater(row["stored"], measure("complete")[0]["offset"])
                    self.assertIsNone(row["offset"])
                if case == "unavailable":
                    self.assertIn("No read-back", preview)
                    self.assertNotIn("Saved ", preview)
                if case == "invalid":
                    self.assertIn("Invalid JSON", preview)
                else:
                    self.assertIn("Record mismatch", preview)
                    self.assertIn("[120]", preview)
                    self.assertIn("241 items", preview)
                    self.assertIn("values omitted", preview)
                    self.assertIn("summary cut", preview)
                self.assertLessEqual(row["candidate"], BUDGET)

    def test_long_keys_and_multibyte_fallback_stay_bounded(self):
        long_key = '{"' + 'k' * BUDGET + '":1}'
        self.assertIn("Additional paths", outline(long_key, None, None))
        fallback = outline("字" * 9000, None, None)
        self.assertNotIn("\ufffd", fallback)
        self.assertLessEqual(len(fallback.encode()), BUDGET)
