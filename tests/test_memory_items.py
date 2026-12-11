"""Exercise the approval queue and cold replay with offline provider streams."""

import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest import TestCase
from unittest.mock import patch

import anthropic
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.plain_text import PlainTextOutput

from catalog_fixture import cli_main
from test_repl import MockAnthropic, sse
from wippen import cli
from wippen.core.dreaming import IDLE_SECONDS
from wippen.core.events import EventLog
from wippen.core.memory_items import LOADED_COUNT, LOADED_LIMIT, MEMORY_CONTEXT_HEADING, MemoryStore, project_key, saved_memory_context
from wippen.core.memory_items import MemoryItemError
from wippen.repl.session import Repl


class MemoryItemsTests(TestCase):
    def test_b5_memory_snapshot_uses_only_the_recorded_system_prompt(self):
        block = MEMORY_CONTEXT_HEADING + "- A recorded preference."
        fields = {"system": "Previous instructions." + block, "memory_loaded": ["recorded-id"]}
        self.assertEqual(saved_memory_context(fields), {"memory_loaded": ["recorded-id"], "memory_context": block})
        self.assertEqual(saved_memory_context({"system": fields["system"]}), {})
        self.assertEqual(saved_memory_context({**fields, "system": fields["system"] + block}), {})

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.work = self.root / "work"
        self.work.mkdir()
        self.config = self.root / "config" / "wippen"
        self.config.mkdir(parents=True)
        (self.config / "config.json").write_text('{"shell_sandbox":false}')
        self.logs = self.root / "logs"
        self.project = project_key(str(self.work))
        self.store = MemoryStore(self.config, ("fixture-secret-token",))

    def run_cli(self, *args, keys=None, replies=()):
        mock = MockAnthropic(*(replies or (sse("end_turn", text="Done."),)))
        stdout, stderr, shown = io.StringIO(), io.StringIO(), io.StringIO()
        with create_pipe_input() as keyboard:
            if keys is not None:
                keyboard.send_text(keys)
            with (
                patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config.parent),
                                       "ANTHROPIC_API_KEY": "fixture-secret-token"}, clear=True),
                patch.object(cli, "load_dotenv"), patch.object(anthropic, "Anthropic", return_value=mock.client),
                patch("wippen.repl.session.Repl", side_effect=lambda settings: Repl(
                    settings, input=keyboard, output=DummyOutput(), display_output=PlainTextOutput(shown))),
                redirect_stdout(stdout), redirect_stderr(stderr),
            ):
                code = cli_main(["--provider", "anthropic", "--workdir", str(self.work),
                                 "--log-dir", str(self.logs), *args])
        self.assertEqual(code, 0, stderr.getvalue())
        self.stderr = stderr.getvalue()
        return mock.requests, shown.getvalue(), stdout.getvalue()

    def starts(self):
        return [json.loads(path.read_text().splitlines()[0]) for path in self.logs.glob("*.jsonl")]

    def test_approve_edit_delete_and_project_scope(self):
        item = self.store.propose("Say fixture-secret-token in notes.", "all", self.project, "source", sequence=9)
        self.assertNotIn("fixture-secret-token", item.text)
        self.assertIsNone(self.store.propose(item.text.upper(), "all", "other", "other-source", sequence=1))
        self.assertEqual(self.store.loaded(self.project, "all"), ())
        self.store.change("edit", item.id, "Use small batches.")
        self.store.change("approve", item.id, "project")
        self.assertEqual(self.store.items("pending"), ())
        saved, = self.store.loaded(self.project, "project")
        self.assertEqual((saved.id, saved.text, saved.session_id, saved.sequence),
                         (item.id, "Use small batches.", "source", 9))
        self.assertEqual(self.store.loaded("other", "all"), ())
        self.assertEqual(self.store.loaded(self.project, "off"), ())
        self.store.change("delete", item.id)
        self.assertEqual(self.store.items("approved"), ())

    def test_an_unknown_scope_loads_in_no_project(self):
        import sqlite3
        from contextlib import closing

        item = self.store.propose("Only for one project.", "project", self.project, "source", sequence=1)
        self.store.change("approve", item.id)
        # A later version or a damaged store may hold a scope this version does not know.
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("UPDATE approved SET scope = 'workspace' WHERE id = ?", (item.id,))
        self.assertEqual(self.store.loaded("other", "all"), ())
        self.assertEqual(self.store.loaded(self.project, "all"), ())

    def test_a_store_file_without_tables_reads_as_empty(self):
        # A process can stop after creating the file and before its first commit.
        self.store.path.touch(mode=0o600)
        self.assertEqual(self.store.items("pending"), ())
        self.assertEqual(self.store.loaded(self.project, "all"), ())
        self.assertIsNotNone(self.store.propose("Recovered.", "project", self.project, "source", sequence=1))

    def test_store_versions_across_wippen_versions(self):
        import sqlite3
        from contextlib import closing

        from wippen.core.memory_items import SCHEMA_VERSION

        def version():
            with closing(sqlite3.connect(self.store.path)) as db:
                return db.execute("PRAGMA user_version").fetchone()[0]

        def set_version(value):
            with closing(sqlite3.connect(self.store.path)) as db, db:
                db.execute(f"PRAGMA user_version = {value}")

        # The first release of the store recorded no version. It is upgraded in place.
        first = self.store.propose("Written before versions.", "project", self.project, "source", sequence=1)
        set_version(0)
        self.store.propose("Written after the upgrade.", "project", self.project, "source", sequence=2)
        self.assertEqual(version(), SCHEMA_VERSION)
        self.assertIn(first, self.store.items("pending"))
        # A compatible later version may add a nullable column without a new version.
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("ALTER TABLE pending ADD COLUMN note TEXT")
            db.execute("ALTER TABLE approved ADD COLUMN note TEXT")
        added = self.store.propose("Written beside a new column.", "project", self.project, "source", sequence=3)
        self.store.change("approve", added.id)
        # A store from an incompatible later version is refused, not changed.
        set_version(SCHEMA_VERSION + 1)
        before = self.store.path.read_bytes()
        for action in (lambda: self.store.items("approved"), lambda: self.store.change("delete", added.id),
                       lambda: self.store.propose("Refused.", "project", self.project, "source", sequence=4)):
            with self.assertRaisesRegex(MemoryItemError, "newer version of Wippen"):
                action()
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_startup_names_why_the_store_was_not_read(self):
        import sqlite3
        from contextlib import closing

        self.store.propose("Unread.", "project", self.project, "source", sequence=1)
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("PRAGMA user_version = 99")
        sent, _, _ = self.run_cli("Run once.")
        self.assertIn("written by a newer version of Wippen", self.stderr)
        self.assertNotIn("Unread.", sent[0]["system"])
        _, shown, _ = self.run_cli(keys="/quit\r")
        self.assertEqual(shown.count("written by a newer version of Wippen"), 1)
        self.assertIn("Starting without approved memory.", shown)

    def test_loading_stays_within_the_caps(self):
        for index in range(22):
            item = self.store.propose(f"Fixture {index} " + "x" * 980, "all", self.project, "source", sequence=index + 1)
            self.store.change("approve", item.id)
        items = self.store.loaded(self.project, "all")
        self.assertLessEqual(len(items), LOADED_COUNT)
        self.assertLessEqual(sum(len(item.text) for item in items), LOADED_LIMIT)
        self.assertEqual(len(self.store.items("approved")), 22)

    def test_items_left_out_by_the_caps_are_named_at_start_and_in_the_list(self):
        for index in range(22):
            item = self.store.propose(f"Fixture {index} " + "x" * 980, "all", self.project, "source", sequence=index + 1)
            self.store.change("approve", item.id)
        warning = "12 of 22 items that apply here did not load"
        sent, _, _ = self.run_cli("Run once.")
        self.assertIn(warning, self.stderr)
        self.assertEqual(sent[0]["system"].count("- Fixture"), 10)
        _, shown, _ = self.run_cli(keys="/memory\r/quit\r")
        self.assertEqual(shown.count(warning), 2)
        self.assertEqual(shown.count("over the load caps"), 12)
        _, errors = self.memory_list()
        self.assertTrue(any(warning in error for error in errors))

    def test_caps_and_control_characters_apply_to_the_stored_text(self):
        store = MemoryStore(self.config, ("private",))
        with self.assertRaisesRegex(MemoryItemError, "1,000"):
            store.propose("x" * 992 + " private", "project", self.project, "source", sequence=1)
        item = store.propose("No control\x1b characters.", "project", self.project, "source", sequence=2)
        self.assertNotIn("\x1b", item.text)

    def test_common_credential_formats_are_removed_before_storage(self):
        # Assembled at runtime so that secret scanners do not flag the fixtures.
        value = "Fx7" * 20
        aws = "ASIA" + "FIXTURE0" * 2
        texts = (
            "sk_" + "live_" + value, "rk_" + "test_" + value, "glpat-" + value, "hf_" + value, "npm_" + value,
            "pypi-" + value, aws, f"eyJ{value}.eyJ{value}.{value}",
            f"postgres://admin:{value}@db.example/app", f"GITLAB_TOKEN={value}", f'{{"auth_token": "{value}"}}',
            f"passwd={value}", f"Authorization: Basic {value}",
        )
        for index, text in enumerate(texts):
            item = self.store.propose(f"Fixture {index}: {text}", "project", self.project, "source", sequence=index + 1)
            self.assertNotIn(value, item.text)
            self.assertNotIn(aws, item.text)
        kept = self.store.propose("Keep max_tokens: 4096 and token_budget=50000.", "project", self.project, "source",
                                  sequence=len(texts) + 1)
        self.assertEqual(kept.text, "Keep max_tokens: 4096 and token_budget=50000.")

    def test_scrubbing_a_long_hyphenated_run_takes_linear_time(self):
        from time import perf_counter

        from wippen.core.memory_privacy import redact_memory

        # Recall and dreaming scrub whole past records. A pasted base64url blob
        # or joined IDs once cost a scan to the end of the run at each hyphen.
        for run in ("a-" * 10_000, "eyJ-" * 20_000):
            started = perf_counter()
            scrubbed = redact_memory(run + " api_key=" + "Fx7" * 8)
            self.assertLess(perf_counter() - started, 1)
            self.assertNotIn("Fx7", scrubbed)

    def memory_list(self, read="all"):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from wippen.repl.memory_commands import connect_memory

        repl = Mock()
        connect_memory(repl, self.store, project=self.project, identity=str(self.work), read=read)
        command, = repl.add_command.call_args.args
        session = SimpleNamespace(memory_temporary=False, display=Mock(), settings=SimpleNamespace(log_dir=self.logs))
        command.run(session, "")
        errors = [call.args[0] for call in session.display.error.call_args_list]
        return [call.args[0] for call in session.display.notice.call_args_list], errors

    def test_review_list_shows_size_scope_project_and_what_loads_here(self):
        other = self.root / "other"
        other.mkdir()
        with EventLog(self.logs) as source:
            source.append("session.started", task=None, workdir=str(other), provider="anthropic",
                          model="claude-haiku-5-5", project_identity=str(other))
        mine = self.store.propose("Prefer uv here.", "project", self.project, "source", sequence=1)
        theirs = self.store.propose("Prefer pip there.", "project", project_key(str(other)), source.session_id,
                                    sequence=1)
        everywhere = self.store.propose("Answer briefly.", "all", self.project, "source", sequence=2)
        for item in (mine, theirs, everywhere):
            self.store.change("approve", item.id)
        rows, _ = self.memory_list()
        row = {item.id: next(line for line in rows if line.startswith(item.id)) for item in (mine, theirs, everywhere)}
        self.assertIn(f" · project {self.work} · 15 chars · loads here · ", row[mine.id])
        self.assertIn(f" · project {other} · 17 chars · not loaded: another project · ", row[theirs.id])
        self.assertIn(" · all · 15 chars · loads here · ", row[everywhere.id])
        self.assertIn("New sessions here load 2/20 items · 30/10,000 characters", rows)
        rows, _ = self.memory_list(read="project")
        self.assertIn("loads here", next(line for line in rows if line.startswith(everywhere.id)))
        self.assertIn("not loaded: another project", next(line for line in rows if line.startswith(theirs.id)))
        self.assertIn("New sessions here load 2/20 items · 30/10,000 characters", rows)
        self.assertEqual({item.id for item in self.store.loaded(self.project, "project")}, {mine.id, everywhere.id})
        self.assertEqual(self.store.loaded(self.project, "off"), ())

    def test_review_list_shows_each_item_on_one_line(self):
        # A candidate's own line breaks must not draw rows that look like other items.
        forged = "Use uv.\n    Approved memory · 1\n    0123456789ab · all · source · record 1 · Harmless."
        self.store.propose(forged, "project", self.project, "source", sequence=1)
        rows, _ = self.memory_list()
        self.assertEqual(len(rows), 4)
        self.assertFalse(any("\n" in row for row in rows))
        self.assertIn("Use uv.\\n    Approved memory · 1\\n", rows[1])

    def test_interactive_notice_review_and_cold_resume_keep_original_system(self):
        approved = self.store.propose("Keep the original instruction.", "project", self.project, "source", sequence=2)
        self.store.change("approve", approved.id)
        queued = self.store.propose("Review this candidate.", "project", self.project, "source", sequence=3)
        requests, shown, _ = self.run_cli(keys=f"/memory\r/memory reject {queued.id}\rStart.\r/quit\r")
        self.assertIn("1 memory candidates await approval", shown)
        self.assertIn("Review this candidate.", shown)
        self.assertNotIn("Review this candidate.", requests[0]["system"])
        self.assertIn("Keep the original instruction.", requests[0]["system"])
        first, = self.starts()
        self.assertEqual(first["data"]["memory_loaded"], [approved.id])
        self.store.change("edit", approved.id, "Changed for the next session.")
        resumed, _, _ = self.run_cli("--resume", first["session_id"], keys="Continue.\r/quit\r")
        self.assertEqual(resumed[0]["system"], requests[0]["system"])
        self.assertEqual(len(self.starts()), 1)

    def test_one_shot_and_temporary_sessions_do_not_prompt(self):
        approved = self.store.propose("Keep approved context.", "all", self.project, "source", sequence=2)
        self.store.change("approve", approved.id)
        self.store.propose("This awaits review.", "all", self.project, "source", sequence=3)
        ordinary, shown, _ = self.run_cli("Run once.")
        self.assertEqual(shown, "")
        self.assertIn("Keep approved context.", ordinary[0]["system"])
        self.assertIn("propose_memory", {tool["name"] for tool in ordinary[0]["tools"]})
        temporary, shown, _ = self.run_cli("--temporary", "Run privately.")
        self.assertEqual(shown, "")
        self.assertNotIn("Keep approved context.", temporary[0]["system"])
        start = next(row["data"] for row in self.starts() if row["data"]["task"] == "Run privately.")
        self.assertTrue(start["memory_temporary"])
        recall = next(tool for tool in temporary[0]["tools"] if tool["name"] == "recall")
        self.assertEqual(recall["input_schema"]["properties"]["scope"]["enum"], ["session"])
        self.assertNotIn("propose_memory", {tool["name"] for tool in temporary[0]["tools"]})

    def test_a_temporary_run_names_itself_when_a_resumed_session_asks_for_past_recall(self):
        import httpx2

        self.run_cli(keys="Start.\r/quit\r")
        first, = self.starts()
        call = sse("tool_use", tool=("past", {"query": "Start", "scope": "past"}))
        call = httpx2.Response(200, headers=call.headers, text=call.text.replace('"read_file"', '"recall"'))
        sent, _, _ = self.run_cli("--temporary", keys=f"/resume {first['session_id']}\rLook back.\r/quit\r",
                                  replies=(call, sse("end_turn", text="Done.")))
        result, = sent[1]["messages"][-1]["content"]
        self.assertTrue(result["is_error"])
        self.assertIn("temporary session", result["content"])
        self.assertNotIn("user settings", result["content"])

    def test_writing_can_be_disabled_without_disabling_reading(self):
        (self.config / "config.json").write_text('{"shell_sandbox":false,"memory":{"write":"off"}}')
        sent, _, _ = self.run_cli("Run without writing.")
        names = {tool["name"] for tool in sent[0]["tools"]}
        self.assertIn("recall", names)
        self.assertNotIn("propose_memory", names)

    def test_startup_dream_estimate_can_be_declined(self):
        from wippen.core.dreaming import DreamRun

        with EventLog(self.logs) as source:
            source.append("session.started", task="Remember to check the signed manifest.", workdir=str(self.work),
                          provider="anthropic", model="claude-haiku-5-5")
        os.utime(source.path, (time() - IDLE_SECONDS - 2,) * 2)
        with patch("wippen.repl.provider_dialog.confirm", return_value=False) as confirm, patch.object(DreamRun, "start") as start:
            self.run_cli(keys="Start.\r/quit\r")
        self.assertIn("Estimated cost $", confirm.call_args.args[1])
        self.assertIn("tokens", confirm.call_args.args[1])
        start.assert_not_called()
