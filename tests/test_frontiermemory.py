"""Check the FrontierMemory command and ATIF projection without Harbor execution."""

import shlex
from decimal import Decimal
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from unittest import TestCase

from bench.frontiermemory.trajectory import trajectory
from bench.frontiermemory.wiring import configure_command, generation_command
from wippen.core.events import EventLog


class FrontierMemoryTests(TestCase):
    def test_passes_unchanged_instruction_and_pins_the_memory_environment(self):
        instruction = "Read prior attempts, including 'quoted text'.\nWrite the new index."
        command = generation_command(instruction, PurePosixPath("/logs with spaces"), Decimal("0.12"))
        argv = shlex.split(command.split("; exec ", 1)[1].split(" </dev/null", 1)[0])
        self.assertEqual(argv[-2:], ["--", instruction])
        self.assertEqual(argv[argv.index("--workdir") + 1], "/memory")
        self.assertEqual(argv[argv.index("--add-dir") + 1], "/evidence/inputs")
        self.assertEqual(argv[argv.index("--model") + 1], "claude-haiku-5-5")
        self.assertEqual(argv[argv.index("--reasoning-effort") + 1], "max")
        self.assertEqual(argv[argv.index("--max-cost") + 1], "0.12")
        self.assertIn("--temporary", argv)
        self.assertIn("--container-trusted", argv)
        self.assertIn("unset ANTHROPIC_BASE_URL ANTHROPIC_AUTH_TOKEN", command)
        config = configure_command(PurePosixPath("/logs with spaces"))
        self.assertIn('"model_catalog_refresh": false', config)
        self.assertIn('"effect": "deny"', config)

    def test_projects_a_paid_call_and_tool_result_in_order(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        with EventLog(directory) as log:
            log.append("session.started", system="Keep the output local.", task="Read corpus.",
                       model="claude-haiku-5-5", provider="anthropic",
                       request_options={"output_config": {"effort": "max"}})
            log.append("model.started", turn=1, attempt=1)
            log.append("model.finished", turn=1, attempt=1, stop_reason="tool_use",
                       message={"text": "", "calls": [{"id": "a", "name": "read_file", "arguments": {"path": "in.txt"}}]},
                       usage={"input_tokens": 20, "output_tokens": 6, "cache_read_input_tokens": 2})
            log.append("tool.finished", call_id="a", text="Evidence.", name="read_file")
        value = trajectory(log.path, "test", {"n_input_tokens": 22, "n_cache_tokens": 2, "n_output_tokens": 6})
        self.assertEqual([step["source"] for step in value["steps"]], ["system", "user", "agent"])
        step = value["steps"][-1]
        self.assertEqual(step["reasoning_effort"], "max")
        self.assertEqual(step["tool_calls"][0]["arguments"], {"path": "in.txt"})
        self.assertEqual(step["observation"]["results"][0]["content"], "Evidence.")
        self.assertEqual(step["metrics"], {"prompt_tokens": 22, "cached_tokens": 2, "completion_tokens": 6})
        # Normal Wippen tests do not install Harbor. When validating the
        # adapter itself, the pinned Harbor schema is available separately.
        try:
            from harbor.models.trajectories.trajectory import Trajectory
        except ModuleNotFoundError:
            return
        self.assertEqual(Trajectory.model_validate(value).final_metrics.total_steps, 3)

    def test_import_and_options_with_pinned_harbor(self):
        try:
            installed = version("harbor")
        except PackageNotFoundError:
            self.skipTest("Requires the optional Harbor package.")
        if installed != "0.24.0":
            self.skipTest("Requires Harbor 0.24.0.")
        from bench.frontiermemory.agent import WippenMemoryAgent

        directory = Path(self.enterContext(TemporaryDirectory()))
        agent = WippenMemoryAgent(logs_dir=directory, model_name="anthropic/claude-haiku-5-5",
                                  reasoning_effort="max", wippen_commit="a" * 40)
        self.assertEqual(agent.version(), "a" * 40)
        self.assertTrue(agent.capabilities.atif)
        with self.assertRaisesRegex(ValueError, "max effort"):
            WippenMemoryAgent(logs_dir=directory, model_name="anthropic/claude-haiku-5-5",
                              reasoning_effort="high", wippen_commit="a" * 40)
