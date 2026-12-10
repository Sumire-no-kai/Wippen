import importlib.util
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "measure_child_slots.py"
spec = importlib.util.spec_from_file_location("measure_child_slots", SCRIPT)
measure_child_slots = importlib.util.module_from_spec(spec)
spec.loader.exec_module(measure_child_slots)


class LogMetricsTests(unittest.TestCase):
    def test_an_interrupted_wait_is_not_counted_as_a_retry(self):
        rows = [
            {"event": "session.started", "time": "2026-12-10T00:00:00+00:00", "data": {}},
            {"event": "model.retry", "data": {"error_class": "rate_limit", "delay_seconds": 1.1}},
            {"event": "context.retry", "data": {"error_class": "rate_limit", "operation": "token_count",
                                                "delay_seconds": 0.4, "interrupted": True}},
        ]
        with TemporaryDirectory() as directory:
            Path(directory, "session.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
            metrics = measure_child_slots.log_metrics(Path(directory))
        self.assertEqual(metrics["rate_limit_retries"], 1)


if __name__ == "__main__":
    unittest.main()
