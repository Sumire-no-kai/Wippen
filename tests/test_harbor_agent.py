"""Validate the pinned adapter's routing and artifacts without starting Harbor."""

import json
import os
import shlex
import sys
import unittest
from argparse import Namespace
from contextlib import chdir
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bench.harbor.launch import start_run
from bench.harbor.results import job_spend, measured_tokens, post_run_fields, trial_metrics
from bench.harbor.wiring import context_flags, install_command, install_requirement, model_flags, run_command
from wippen.cli import _resolve_endpoint
from wippen.core.events import EventLog
from wippen.core.cost import SessionCost
from wippen.repl.audit import audit_rows


class HarborWiringTests(unittest.TestCase):
    def test_job_spend_counts_each_ledger_once_and_preserves_gaps(self):
        def trial(cost):
            return {"cost_usd": None if cost.unpriced_calls else float(cost.known_usd),
                    "metadata": {"wippen_cost": cost.record()}}

        complete = trial(SessionCost(Decimal("1.12"), 1))
        partial = trial(SessionCost(Decimal("0.002"), 2, 1))
        free = trial(SessionCost())
        self.assertEqual(job_spend([complete, free])["total_usd"], "1.12")
        self.assertEqual(job_spend([complete, partial, free]), {
            "known_usd": "1.122", "complete_usd": "1.12", "total_usd": None,
            "unpriced_calls": 1, "invalid_trials": 0,
        })
        tracked = trial(SessionCost(Decimal("1.12"), 1).attributed("primary"))
        self.assertEqual(job_spend([tracked, tracked])["breakdown"]["primary"]["known_usd"], "2.24")
        self.assertNotIn("breakdown", job_spend([tracked, complete]))
        missing = job_spend([None, {}, {"metadata": {"wippen_cost": {"currency": "EUR"}}},
                             {**complete, "cost_usd": 9}, trial(SessionCost(unpriced_calls=2))])
        self.assertEqual(missing["invalid_trials"], 4)
        self.assertEqual(missing["known_usd"], "1.12")
        self.assertEqual(missing["unpriced_calls"], 2)
        self.assertIsNone(missing["total_usd"])

    def run_launcher_fixture(self, output, body):
        # With Python as the executable, the launcher's "run" subcommand
        # names a script on both Windows and POSIX, without a shell.
        script = output.parent / "run"
        script.write_text("from pathlib import Path\nimport sys\n"
                          "if sys.argv[1] != '--jobs-dir': raise SystemExit(2)\n"
                          "jobs = Path(sys.argv[2])\n" + body, encoding="utf-8")
        with chdir(output.parent), start_run(output, [], harbor=sys.executable) as process:
            self.assertEqual(process.wait(timeout=30), 0, (output / "harbor.log").read_text()[-400:])

    def test_supervisor_mask_does_not_leak_to_harbor_or_expose_logs(self):
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "private run"
            before = os.umask(0o077) if os.name == "posix" else None
            try:
                self.run_launcher_fixture(output, "(jobs / 'nested').mkdir()\nprint('done')\n")
            finally:
                if before is not None:
                    self.assertEqual(os.umask(before), 0o077)
            self.assertTrue((output / "jobs/nested").is_dir())
            self.assertEqual((output / "harbor.log").read_text().strip(), "done")
            if os.name == "posix":
                for path, mode in [(output, 0o700), (output / "harbor.log", 0o600),
                                   (output / "jobs", 0o700), (output / "jobs/nested", 0o755)]:
                    self.assertEqual(path.stat().st_mode & 0o777, mode)
            with self.assertRaises(FileExistsError):
                start_run(output, [], harbor=sys.executable)
            with self.assertRaises(ValueError):
                start_run(output, ["--jobs-dir=elsewhere"], harbor=sys.executable)

    @unittest.skipUnless(find_spec("harbor"), "Requires the pinned Harbor runner")
    def test_harbor_tar_transfer_preserves_nested_content_for_non_owner(self):
        with TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            (src / "pkg").mkdir(parents=True)
            fixture = src / "pkg/item"
            fixture.write_bytes(b"identical\n")
            fixture.chmod(0o644)
            output = Path(tmp) / "transfer"
            self.run_launcher_fixture(output, "from harbor.environments.tar_transfer import copy_via_tar\n"
                                              "copy_via_tar(Path('src').resolve(), jobs)\n")
            target = output / "jobs/src/pkg/item"
            self.assertEqual(target.read_bytes(), fixture.read_bytes())
            if os.name == "posix":
                self.assertTrue(target.stat().st_mode & 0o004)
                for parent in (target.parent, target.parent.parent):
                    self.assertTrue(parent.stat().st_mode & 0o001)

    def test_accepts_only_pinned_distribution_sources(self):
        self.assertEqual(install_requirement("0.1.0b4", None), "wippen==0.1.0b4")
        self.assertTrue(install_requirement(None, "a" * 40).endswith("@" + "a" * 40))
        for version, commit in ((None, None), ("latest", None), (None, "master"), ("0.1.0", "a" * 40)):
            with self.assertRaises(ValueError):
                install_requirement(version, commit)
        self.assertIn("uv python install 3.13", install_command("wippen==0.1.0b4"))

    def test_routes_provider_model_and_quotes_task(self):
        self.assertEqual(model_flags("openai/gpt-6.2-sol", "max"),
                         ("--provider", "openai", "--model", "gpt-6.2-sol", "--reasoning-effort", "max"))
        for route, flag, name in (
            ("anthropic/claude-haiku-5-5", "--provider", "anthropic"),
            ("google/gemini-3.8-flash", "--provider", "gemini"),
            ("deepseek/deepseek-flash", "--preset", "deepseek"),
            ("moonshot/kimi-k3.1-pro", "--preset", "kimi"),
            ("chat-completions/org/model", "--provider", "chat-completions"),
        ):
            with self.subTest(route=route):
                self.assertEqual(model_flags(route)[:2], (flag, name))
        for invalid in ("bad", "other/model", "openai/", "openai/oops with spaces"):
            with self.assertRaises(ValueError):
                model_flags(invalid)
        with self.assertRaises(ValueError):
            model_flags("deepseek/deepseek-flash", "max")
        instruction = "--look here: 'quoted'\nand another line"
        cmd = run_command(("--fake",), instruction, PurePosixPath("/logs/agent"))
        self.assertIn(f" -- {shlex.quote(instruction)} </dev/null", cmd)
        # Every command the agent runs inherits this shell. A umask here would
        # make the files it creates in the task unreadable to other users.
        self.assertNotIn("umask", cmd)

    def test_context_options_pass_through_only_when_set(self):
        self.assertEqual(context_flags(None, None), ())
        self.assertEqual(context_flags(None, 80000), ("--compact-at", "80000"))
        self.assertEqual(context_flags(200000, 80000),
                         ("--context-window", "200000", "--compact-at", "80000"))
        for window, threshold in ((0, None), (None, 0), (None, -1)):
            with self.subTest(window=window, threshold=threshold), self.assertRaises(ValueError):
                context_flags(window, threshold)

    def test_gemini_effort_matches_verified_rows(self):
        for provider in ("gemini", "google"):
            for model, effort in (("gemini-4-carbon", "high"), ("gemini-4-hydrogen", "high"),
                                  ("gemini-4-argon", "high"), ("gemini-4-neon", "xhigh")):
                self.assertEqual(model_flags(f"{provider}/{model}", effort),
                                 ("--provider", "gemini", "--model", model, "--reasoning-effort", effort))
        for model, effort in (("gemini-4-carbon", "xhigh"), ("gemini-4-neon", "max"),
                              ("gemini-3.8-flash", "high")):
            with self.assertRaisesRegex(ValueError, "does not support reasoning effort"):
                model_flags(f"gemini/{model}", effort)

    def test_openrouter_kimi_requires_the_verified_model_and_effort(self):
        self.assertEqual(model_flags("openrouter/moonshotai/kimi-k3.1-pro", "max"),
                         ("--provider", "anthropic", "--base-url", "https://openrouter.ai/api", "--model",
                          "moonshotai/kimi-k3.1-pro", "--reasoning-effort", "max"))
        for name, effort in (("openrouter/moonshotai/kimi-k3.1-pro", "high"),
                             ("openrouter/moonshotai/kimi-k3.1-pro", None),
                             ("openrouter/moonshotai/kimi-k3", "max"),
                             ("kimi/kimi-k3.1-pro", "max")):
            with self.subTest(name=name, effort=effort), self.assertRaises(ValueError):
                model_flags(name, effort)

    def test_openrouter_deepseek_requires_the_exact_messages_model_and_effort(self):
        model = "deepseek-v4.1-flash-1017"
        name = f"openrouter/deepseek/{model}"
        self.assertEqual(model_flags(name, "max"),
                         ("--provider", "anthropic", "--base-url", "https://openrouter.ai/api", "--model",
                          f"deepseek/{model}", "--reasoning-effort", "max"))
        self.assertEqual(model_flags(f"deepseek/{model}"), ("--preset", "deepseek", "--model", model))
        for route, effort in ((name, "xhigh"), ("openrouter/deepseek/deepseek-v4.1-flash", "max"),
                              (f"deepseek/{model}", "max")):
            with self.subTest(name=route, effort=effort), self.assertRaises(ValueError):
                model_flags(route, effort)

    def test_every_provider_accepts_an_environment_base_url(self):
        config = SimpleNamespace(sources={"base_url": "default"})
        for provider, preset, key in (
            ("openai", None, "OPENAI_BASE_URL"), ("anthropic", None, "ANTHROPIC_BASE_URL"),
            ("gemini", None, "GEMINI_BASE_URL"), ("chat-completions", "deepseek", "DEEPSEEK_BASE_URL"),
            ("chat-completions", "kimi", "MOONSHOT_BASE_URL"), ("chat-completions", None, "WIPPEN_CHAT_BASE_URL"),
        ):
            args = Namespace(base_url=None, preset=preset, provider=provider)
            url = "https://fixture.invalid/v1"
            with self.subTest(key=key), patch.dict(os.environ, {key: url}, clear=True):
                self.assertEqual(_resolve_endpoint(args, config)[1], url)

    def test_usage_parsing_includes_cache_and_reasoning(self):
        self.assertEqual(measured_tokens("anthropic", {"iterations": [
            {"input_tokens": 10, "cache_read_input_tokens": 4, "cache_creation_input_tokens": 3, "output_tokens": 9},
            {"input_tokens": 8, "output_tokens": 12},
        ]}), (25, 4, 21))
        self.assertEqual(measured_tokens("gemini", {"total_input_tokens": 4, "total_cached_tokens": 2,
                                                   "total_output_tokens": 5, "total_thought_tokens": 1}), (4, 2, 6))

    def test_trial_results_use_complete_prefix_and_linked_children_once(self):
        def price(*_args, **_kw):
            from decimal import Decimal
            return Decimal("0.01")

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with EventLog(root, price=price) as main, EventLog(root, price=price) as child, \
                 EventLog(root, price=price) as interrupted, EventLog(root, price=price) as unrelated:
                main.append("session.started", provider="openai", container_trusted="docker")
                main.append("tool.started", name="run_subagent", call_id="linked", turn=1)
                main.append("tool.started", name="run_subagent", call_id="interrupted", turn=1)
                for event_log, call in ((child, "linked"), (interrupted, "interrupted"), (unrelated, "missing")):
                    event_log.append("session.started", provider="openai", parent_session_id=main.session_id,
                                     parent_call_id=call, parent_turn=1)
                for event_log in (main, child, interrupted, unrelated):
                    event_log.append("model.started")
                    event_log.append("model.finished", usage={"input_tokens": 20, "output_tokens": 8,
                                                            "input_tokens_details": {"cached_tokens": 6}})
                for event_log in (main, main, child, unrelated):
                    event_log.append("context.compacted", trigger="automatic", status="ok",
                                     window={"checkpoint": None, "messages": []}, cost={"currency": "USD", "known_usd": "0", "priced_calls": 1, "unpriced_calls": 0},
                                     usage={"input_tokens": 0, "output_tokens": 0})
                for event_log in (main, child):
                    event_log.append("context.compacted", trigger="automatic", status="compaction_error",
                                     billing="http_rejected")
                main.append("subagent.linked", child_session_id=child.session_id, cost=child.cost.record())
            with main.path.open("ab") as stream:
                stream.write(b'{"partial":')
            path, result = trial_metrics(root)
            self.assertEqual(path, main.path)
            self.assertEqual((result["n_input_tokens"], result["n_cache_tokens"], result["n_output_tokens"],
                              result["cost_usd"]), (60, 18, 24, .03))
            self.assertEqual(result["metadata"]["wippen_compactions"], {"primary": 2, "children": 1})
            parts = result["metadata"]["wippen_cost"]["breakdown"]
            self.assertEqual(parts["children"]["known_usd"], "0.02")
            self.assertEqual(parts["primary"]["known_usd"], "0.01")
            self.assertEqual(parts["compaction"]["priced_calls"], 5)
            self.assertIn("container-trusted mode (docker)", audit_rows(path, limit=None, allow_partial=True)[0])

    def test_interrupted_trial_keeps_known_usage_without_claiming_totals(self):
        from decimal import Decimal

        def price(*_args, **_kwargs):
            return Decimal("0.04")

        with TemporaryDirectory() as tmp:
            logs = Path(tmp)
            with EventLog(logs / "wippen", price=price) as log:
                log.append("session.started", provider="openai")
                log.append("model.started")
                log.append("model.finished", usage={"input_tokens": 20, "output_tokens": 8,
                                                    "input_tokens_details": {"cached_tokens": 6},
                                                    "output_tokens_details": {"reasoning_tokens": 5}})
                log.append("model.started")
            with log.path.open("ab") as stream:
                stream.write(b'{"partial":')
            fields = post_run_fields(logs)
            for name in ("n_input_tokens", "n_cache_tokens", "n_output_tokens", "cost_usd"):
                self.assertIsNone(fields[name])
            self.assertEqual(fields["metadata"]["wippen_known_tokens"], {
                "n_input_tokens": 20, "n_cache_tokens": 6, "n_output_tokens": 8,
            })
            self.assertEqual(fields["metadata"]["wippen_cost"]["known_usd"], "0.04")
            self.assertEqual(fields["metadata"]["wippen_cost"]["unpriced_calls"], 1)

    def test_unreadable_logs_never_block_the_verifier(self):
        # Harbor runs the post-run hook before its verifier, so a log this
        # host cannot read must cost only the metrics, never the reward.
        with TemporaryDirectory() as tmp:
            logs = Path(tmp)
            with EventLog(logs / "wippen") as first, EventLog(logs / "wippen") as second:
                first.append("session.started", provider="openai")
                second.append("session.started", provider="openai")
            fields = post_run_fields(logs)
            self.assertIn("Expected one primary", fields["metadata"]["wippen_metrics_error"])
            self.assertFalse((logs / "wippen.audit.txt").exists())

        with TemporaryDirectory() as tmp:
            logs = Path(tmp)
            with EventLog(logs / "wippen") as log:
                log.append("session.started", provider="openai", container_trusted="docker")
                log.append("model.started")
                log.append("model.finished", usage={"input_tokens": 20, "output_tokens": 8,
                                                    "input_tokens_details": {"cached_tokens": 6}})
            fields = post_run_fields(logs)
            self.assertEqual(fields["n_input_tokens"], 20)
            self.assertIn("container-trusted mode (docker)", (logs / "wippen.audit.txt").read_text(encoding="utf-8"))
            self.assertNotIn("wippen_audit_error", fields["metadata"])
            # A newer Wippen in the container can write a record this host's
            # reader does not accept. Its usage still counts.
            record = {"version": 999, "session_id": log.session_id, "sequence": 4, "event": "tool.started",
                      "time": "2026-12-08T00:00:00+00:00", "data": {"turn": 1, "call_id": "x", "name": "read_file"}}
            with log.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record) + "\n")
            fields = post_run_fields(logs)
            self.assertEqual(fields["n_input_tokens"], 20)
            self.assertIn("unexpected format version 999", fields["metadata"]["wippen_audit_error"])

    @unittest.skipUnless(find_spec("harbor"), "requires the pinned Harbor package")
    def test_harbor_subclass_only_dispatches_as_agent(self):
        import asyncio
        from bench.harbor.agent import WippenAgent

        with TemporaryDirectory() as tmp:
            agent = WippenAgent(Path(tmp), model_name="openai/gpt-6.2-sol",
                                wippen_commit="a" * 40, reasoning_effort="max", compact_at=80000)
            environment = object()
            with patch.object(agent, "exec_as_agent", new_callable=AsyncMock) as execute:
                asyncio.run(agent.run("Check fixture.", environment, None))
            self.assertIn("--container-trusted", execute.call_args.kwargs["command"])
            self.assertIn("--reasoning-effort max", execute.call_args.kwargs["command"])
            self.assertIn("--compact-at 80000", execute.call_args.kwargs["command"])

    @unittest.skipUnless(find_spec("harbor"), "requires the pinned Harbor package")
    def test_task_extensions_reach_wippen_as_individual_arguments(self):
        from harbor.models.task.config import MCPServerConfig
        from bench.harbor.agent import WippenAgent, extension_flags
        from wippen.config import cli_overrides

        self.assertTrue(WippenAgent.capabilities.skills)
        self.assertTrue(WippenAgent.capabilities.mcp_servers)
        self.assertEqual(extension_flags(None, []), ())
        servers = [
            MCPServerConfig(name="local", transport="stdio", command="demo", args=["two words"]),
            MCPServerConfig(name="one", transport="sse", url="http://service-one:1234/events"),
            MCPServerConfig(name="two", transport="streamable-http", url="http://service-two:4321/mcp"),
        ]
        flags = extension_flags("/work/agent's skills", servers)
        command = run_command(flags, "Task", PurePosixPath("/logs"))
        args = shlex.split(command.split("exec wippen ", 1)[1])
        self.assertEqual(args[1:1 + len(flags)], list(flags))
        self.assertEqual(flags[:2], ("--skill-dir", "/work/agent's skills"))
        config = cli_overrides({}, flags[3::2])["mcp_servers"]
        self.assertEqual(config["local"], {"transport": "stdio", "command": "demo", "args": ["two words"]})
        for server in servers[1:]:
            entry = config[server.name]
            self.assertEqual(entry["transport"], "stdio")
            self.assertEqual(entry["args"][-2:], [server.transport, server.url])
            self.assertNotIn(server.url, entry["args"][1])

    @unittest.skipUnless(find_spec("harbor"), "requires the pinned Harbor package")
    def test_bridge_rejects_unsupported_destinations_and_headers(self):
        from harbor.models.task.config import MCPServerConfig
        from bench.harbor.agent import extension_flags

        for url in ("http://example.org:8080/events", "http://user@service:8080/events",
                    "http://service:8080/events?token=value", "http://127.0.0.1:8080/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                extension_flags(None, [MCPServerConfig(name="demo", transport="sse", url=url)])
        with self.assertRaisesRegex(ValueError, "headers"):
            extension_flags(None, [MCPServerConfig(name="demo", transport="sse", url="http://service:8080/",
                                                   headers={"X-Example": "value"})])
