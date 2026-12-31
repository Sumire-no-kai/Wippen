"""Search durable history and bounded saved output without a model request."""

from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import os
import re
import unittest
from unittest.mock import patch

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

    def test_sequence_pages_through_a_long_record(self):
        text = "漢" * TEXT_LIMIT + " Final requirement: keep 京都 offline."
        self.log.append("user.message", text=text)
        note = re.compile(r"\n\[Record exceeds the text limit\. Continue with offset=(\d+) \(next_offset\)\.\]$")
        pages, offset = [], 0
        while True:
            result = self.ask(sequence=2, **({"offset": offset} if offset else {}))
            self.assertLessEqual(len(result.encode()), TEXT_LIMIT)
            header, body = result.split("\n", 1)
            self.assertEqual(header, f"Sequence 2 from character {offset}" if offset else "Sequence 2")
            if (continuation := note.search(body)) is None:
                pages.append(body)
                break
            pages.append(body[:continuation.start()])
            offset = int(continuation.group(1))
        self.assertGreater(len(pages), 2)
        self.assertEqual("".join(pages), text)
        for arguments in ({"sequence": 2, "offset": len(text)}, {"query": "京都", "offset": 1}):
            result, = execute_tool_batch(
                (ToolCall("invalid", "recall", arguments),), self.registry, self.log, 1, available_tokens=None,
            ).results
            self.assertTrue(result.is_error, arguments)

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

    def test_schemas_are_plain_objects_and_recall_checks_its_arguments(self):
        # The Anthropic Messages API answers 400 to a tool whose input_schema
        # has oneOf, anyOf or allOf at the top level, which would fail every
        # request of a session that offers the tool.
        registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="project")
        for definition in registry.definitions:
            self.assertEqual(definition.parameters.get("type"), "object", definition.name)
            self.assertFalse({"oneOf", "anyOf", "allOf"} & definition.parameters.keys(), definition.name)
        self.log.append("user.message", text="Known detail")
        for arguments in ({}, {"query": "Known", "sequence": 2}, {"sequence": 2, "scope": "past"}):
            result, = execute_tool_batch(
                (ToolCall("invalid", "recall", arguments),), registry, self.log, 1, available_tokens=None,
            ).results
            self.assertTrue(result.is_error, arguments)
            self.assertNotIn("Known detail", result.text)

    def test_query_is_limited_in_lines_and_normalized_length(self):
        self.log.append("user.message", text="\n".join(f"step {n}" for n in range(30)))
        self.assertIn("Sequence 2", self.ask(query="\n".join(f"step {n}" for n in range(20))))
        # Each archive line is matched with the lines a query can span, and
        # NFKC can expand one character into many.
        for query in ("\n".join(f"step {n}" for n in range(21)), "\ufdfa" * 100):
            result, = execute_tool_batch(
                (ToolCall("long", "recall", {"query": query}),), self.registry, self.log, 1, available_tokens=None,
            ).results
            self.assertTrue(result.is_error)
            self.assertIn("1,000 characters and 20 lines", result.text)

    def test_match_is_literal_and_returns_exact_text(self):
        self.assertEqual(matching_excerpt("Straße", "strasse"), (0, "Straße"))
        self.assertIsNone(matching_excerpt("progress", "pro.*"))


    def older(self, *, workdir=None, child=False, marked=False, header=0, body=0, time="2020-01-01T00:00:00+00:00"):
        workdir = workdir or self.root
        with EventLog(self.log.path.parent) as log:
            previous = {"parent_session_id": "fixture-parent"} if child else {}
            if header:
                previous["system"] = "s" * header
            log.append("session.started", task=None, workdir=str(workdir), **previous)
            log.append("user.message", text=f"keyword {log.session_id}" + " b" * (body // 2))
            log.append("tool.finished", text="keyword tool-output-only")
            if marked:
                log.mark_untrusted("mcp-call", "mcp")
        rows = [json.loads(line) for line in log.path.read_text().splitlines()]
        for row in rows:
            row["time"] = time
        log.path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return log.session_id

    def after_start(self) -> str:
        """A time after this session started, as for a session opened before this one was resumed."""
        started = json.loads(self.log.path.read_text().splitlines()[0])["time"]
        return (datetime.fromisoformat(started) + timedelta(days=1)).isoformat()

    def test_past_gate_and_user_configuration(self):
        from wippen.config import ConfigError, load_config

        result, = execute_tool_batch(
            (ToolCall("disabled", "recall", {"scope": "past", "query": "keyword"}),),
            self.registry, self.log, 1, available_tokens=None,
        ).results
        self.assertTrue(result.is_error)
        directory = self.root / "user-config"
        directory.mkdir()
        (directory / "config.json").write_text('{"memory":{"recall_past_sessions":true}}')
        with patch("wippen.config._user_directory", return_value=directory):
            settings = load_config(self.root, {}).memory
            self.assertEqual((settings.read, settings.write), ("all", "all"))
            project = self.root / ".wippen"
            project.mkdir()
            (project / "config.json").write_text('{"memory":{"recall_past_sessions":true}}')
            with self.assertRaisesRegex(ConfigError, "user configuration"):
                load_config(self.root, {})

    def test_memory_defaults_and_explicit_legacy_opt_out(self):
        from wippen.config import load_config

        directory = self.root / "user-config"
        directory.mkdir()
        config = directory / "config.json"
        with patch("wippen.config._user_directory", return_value=directory):
            settings = load_config(self.root, {}).memory
            self.assertEqual((settings.read, settings.write), ("all", "all"))
            for value, expected in (
                ({"recall_past_sessions": False}, ("off", "off")),
                ({"recall_past_sessions": False, "write": "project"}, ("off", "project")),
                ({"recall_past_sessions": False, "read": "project"}, ("project", "off")),
                ({"recall_past_sessions": True, "read": "off", "write": "project"}, ("off", "project")),
                ({"read": "project", "write": "off"}, ("project", "off")),
            ):
                with self.subTest(memory=value):
                    config.write_text(json.dumps({"memory": value}), encoding="utf-8")
                    settings = load_config(self.root, {}).memory
                    self.assertEqual((settings.read, settings.write), expected)

    def test_all_projects_bm25_checks_the_original_record_and_latest_trust(self):
        import sqlite3

        other = self.root / "other"
        other.mkdir()
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="all")
        source = self.older(workdir=other)
        self.assertIn(f"Project {other}\nSession {source}, sequence 2", self.ask(query="keyword", scope="past"))
        self.assertFalse(self.log.untrusted)
        path = self.log.path.parent / f"{source}.jsonl"
        with path.open("a", encoding="utf-8") as log:
            log.write('{"event":"security.context_marked","data":')
        self.assertNotIn(source, self.ask(query="keyword", scope="past"))
        with path.open("a", encoding="utf-8") as log:
            log.write('{"source":"mcp","call_id":"external"},"sequence":4}\n')
        self.assertIn(source, self.ask(query="keyword", scope="past"))
        self.assertTrue(self.log.untrusted)
        path.unlink()
        self.assertNotIn(source, self.ask(query="keyword", scope="past"))
        with closing(sqlite3.connect(self.log.path.parent / "recall.sqlite3")) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sessions WHERE session_id = ?", (source,)).fetchone())

    def test_index_never_caches_or_returns_a_candidate_credential(self):
        import sqlite3

        secret = "fixture-value-that-must-stay-private"
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="all", memory_secrets=(secret,))
        with EventLog(self.log.path.parent) as older:
            older.append("session.started", task=None, workdir=str(self.root))
            older.append("user.message", text=f"Deployment detail {secret}. API_KEY=unknown-synthetic-value")
        result = self.ask(query="Deployment detail", scope="past")
        self.assertIn(older.session_id, result)
        self.assertNotIn(secret, result)
        self.assertNotIn("unknown-synthetic-value", result)
        with closing(sqlite3.connect(self.log.path.parent / "recall.sqlite3")) as db:
            cached, = db.execute("SELECT text FROM searchable").fetchone()
        from wippen.tools.recall_index import _characters

        self.assertIn(_characters("deployment detail"), cached)
        for value in (secret, "unknown-synthetic-value"):
            self.assertNotIn(value, cached)
            self.assertNotIn(_characters(value), cached)

    def test_index_uses_handle_revisions_when_path_ctime_differs(self):
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="all")
        source = self.older()
        original = Path.lstat

        def path_metadata(path):
            info = original(path)
            if path.stem == source:
                return SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev, st_ino=info.st_ino,
                                       st_size=info.st_size, st_mtime_ns=info.st_mtime_ns,
                                       st_ctime_ns=info.st_ctime_ns + 1)
            return info

        with patch.object(Path, "lstat", path_metadata):
            self.assertIn(f"Session {source}, sequence 2", self.ask(query="keyword", scope="past"))

    def test_past_counts_a_record_without_text_as_one_unreadable_log(self):
        # The CLI always configures the API key as a secret to scrub, and
        # scrubbing a damaged record's non-string text must not end the search.
        matching = self.older()
        with EventLog(self.log.path.parent) as damaged:
            damaged.append("session.started", task=None, workdir=str(self.root))
            damaged.append("user.message", text=5)
        for scope, unreadable in (("project", "1 logs could not be read"), ("all", "1 unreadable logs")):
            with self.subTest(scope=scope):
                self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope=scope,
                                                    memory_secrets=("fixture-credential",))
                result = self.ask(query="keyword", scope="past")
                self.assertIn(f"Session {matching}, sequence 2", result)
                self.assertIn(unreadable, result)

    def test_index_stores_all_of_a_log_or_none_of_it(self):
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="all")
        # Typed input decoded with surrogateescape can hold a lone surrogate,
        # which SQLite cannot store as UTF-8.
        with EventLog(self.log.path.parent) as escaped:
            escaped.append("session.started", task=None, workdir=str(self.root))
            for text in ("keyword alpha", "undecodable \udc80 input", "keyword omega"):
                escaped.append("user.message", text=text)
        damaged = self.older()
        path = self.log.path.parent / f"{damaged}.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[1]["sequence"] = [2]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        for _ in range(2):
            result = self.ask(query="keyword omega", scope="past")
            self.assertIn(f"Session {escaped.session_id}, sequence 4", result)
            self.assertIn("index candidates", result)
            self.assertIn("1 unreadable logs", result)

    def test_missing_fts5_support_falls_back_and_keeps_lifecycle_working(self):
        from wippen.core.memory_items import MemoryStore
        from wippen.core.session_lifecycle import archive, delete

        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="all")
        archived, deleted = self.older(), self.older()
        import sqlite3
        with patch("wippen.tools.recall_index._schema", side_effect=sqlite3.OperationalError("no such module: fts5")):
            result = self.ask(query="keyword", scope="past")
            self.assertIn(f"Session {archived}, sequence 2", result)
            self.assertIn("prior cross-project sessions", result)
            archive(self.log.path.parent / f"{archived}.jsonl")
            delete(self.log.path.parent / f"{deleted}.jsonl", MemoryStore(self.root / "memory"), (), frozenset())
        self.assertFalse((self.log.path.parent / f"{deleted}.jsonl").exists())

    def test_lifecycle_waits_for_an_index_refresh_and_reports_a_busy_index(self):
        import sqlite3
        import threading
        from wippen.core.session_lifecycle import LifecycleError, archive

        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="all")
        first, second = self.older(), self.older()
        self.ask(query="keyword", scope="past")
        holder = sqlite3.connect(self.log.path.parent / "recall.sqlite3", isolation_level=None,
                                 check_same_thread=False)
        self.addCleanup(holder.close)
        # A refresh in another session holds the write lock for its transaction.
        holder.execute("BEGIN IMMEDIATE")
        release = threading.Timer(0.5, holder.execute, ("COMMIT",))
        release.start()
        self.addCleanup(release.join)
        archive(self.log.path.parent / f"{first}.jsonl")
        release.join()
        holder.execute("BEGIN IMMEDIATE")
        with (patch("wippen.tools.recall_index.LIFECYCLE_WAIT", 0.2),
              self.assertRaisesRegex(LifecycleError, "updating the recall index")):
            archive(self.log.path.parent / f"{second}.jsonl")
        holder.execute("COMMIT")

    def test_delete_erases_the_session_text_from_the_index_file(self):
        from wippen.core.memory_items import MemoryStore
        from wippen.core.session_lifecycle import archive, delete

        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="all")
        from wippen.tools.recall_index import _characters

        # Distinct leading digits keep the first ASCII tokens visible in
        # FTS segments even with prefix compression.
        marks = {"archived": "\U000f1234\U000f1235", "deleted": "\U000e1234\U000e1235"}
        paths = {}
        for name, mark in marks.items():
            with EventLog(self.log.path.parent) as source:
                source.append("session.started", task=None, workdir=str(self.root))
                source.append("user.message", text=f"keyword {mark}")
            paths[name] = source.path
        self.ask(query="keyword", scope="past")
        # A later revision is indexed again, leaving the earlier rows behind.
        for path in paths.values():
            last = json.loads(path.read_text().splitlines()[-1])
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(last | {"sequence": 3, "data": {"text": "keyword again"}}) + "\n")
        self.ask(query="keyword", scope="past")
        index = self.log.path.parent / "recall.sqlite3"
        for mark in marks.values():
            self.assertIn(_characters(mark).encode(), index.read_bytes())
        archive(paths["archived"])
        store = MemoryStore(self.root / "memory")
        for path in paths.values():
            delete(path, store, (), frozenset())
        stored = index.read_bytes()
        for mark in marks.values():
            self.assertNotIn(_characters(mark).encode(), stored)
            self.assertNotIn(_characters(mark[0]).encode(), stored)

    def test_index_candidate_cap_does_not_report_a_hit_count(self):
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="all")
        # More candidates than the cap, and more checked hits than fit.
        for _ in range(31):
            self.older(body=1_000)
        with patch("wippen.tools.recall_index.MAX_CANDIDATES", 30):
            result = self.ask(query="keyword", scope="past")
        self.assertLessEqual(len(result.encode()), TEXT_LIMIT)
        self.assertIn("\nkeyword ", result)
        self.assertNotIn("additional hits omitted", result)
        self.assertIn("more hits were omitted. Narrow the query", result)

    def test_index_reports_only_skipped_logs_in_scope(self):
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="all")
        matching = self.older()
        child = self.older(child=True, body=4_000)
        large = self.older(body=4_000)
        delayed = self.older(body=1_800)
        # Newest first: the match leaves too little of the budget for a log
        # that a later refresh can index. The large log never fits.
        for age, identifier in enumerate((matching, delayed, child, large)):
            moment = 1_700_000_000_000_000_000 - age * 1_000_000_000
            os.utime(self.log.path.parent / f"{identifier}.jsonl", ns=(moment, moment))
        # Log sizes depend on the temporary path they record, so the budget is
        # the delayed log's own size: it fits alone, but not after the match.
        size = (self.log.path.parent / f"{delayed}.jsonl").stat().st_size
        self.assertGreater((self.log.path.parent / f"{large}.jsonl").stat().st_size, size)
        with patch("wippen.tools.recall_index.BUILD_BYTES", size):
            result = self.ask(query="keyword", scope="past")
            retried = self.ask(query="keyword", scope="past")
        self.assertIn(f"Session {matching}, sequence 2", result)
        self.assertIn("Skipped 1 over budget, 1 too large to index", result)
        self.assertIn("not yet indexed", result)
        self.assertIn(f"Session {delayed}, sequence 2", retried)
        self.assertIn("Skipped 0 over budget, 1 too large to index", retried)
        self.assertNotIn("not yet indexed", retried)

    def test_index_accepts_a_large_header_at_its_build_budget(self):
        from wippen.tools.recall_index import search_index

        identifier = self.older(header=9 * 1024**2)
        size = (self.log.path.parent / f"{identifier}.jsonl").stat().st_size
        with patch("wippen.tools.recall_index.BUILD_BYTES", size):
            result = search_index(self.log.path, "keyword", None, scrub=lambda text: text)
        if result is None:
            self.skipTest("SQLite build has no FTS5 index.")
        self.assertIn(f"Session {identifier}, sequence 2", result)
        self.assertIn("Refreshed 1 sessions", result)

    def test_index_retries_a_revision_whose_projection_expires(self):
        from wippen.tools.recall_index import search_index

        identifier = self.older()
        clock = [0.0]

        def slow_scrub(text):
            if text == str(self.root):
                clock[0] = 10.0
            return text

        with (patch("wippen.tools.recall_index.monotonic", lambda: clock[0]),
              patch("wippen.tools.recall_past.monotonic", lambda: clock[0])):
            expired = search_index(self.log.path, "keyword", None, scrub=slow_scrub)
            if expired is None:
                self.skipTest("SQLite build has no FTS5 index.")
            self.assertNotIn(identifier, expired)
            self.assertIn("not yet indexed", expired)
            self.assertIn("Refreshed 0 sessions", expired)
            retried = search_index(self.log.path, "keyword", None, scrub=lambda text: text)
        self.assertIn(identifier, retried)
        self.assertIn("Refreshed 1 sessions", retried)

    def test_index_reports_a_log_with_too_much_text_without_scrubbing_it(self):
        import sqlite3
        from wippen.tools.recall_index import search_index

        matching, grown = self.older(), self.older()
        scrubbed = []

        def scrub(text):
            scrubbed.append(text)
            return text

        if search_index(self.log.path, "keyword", None, scrub=scrub) is None:
            self.skipTest("SQLite build has no FTS5 index.")
        # One indexed log grows past the limit over several records. Another
        # has a single record over it, which the deadline could not interrupt.
        path = self.log.path.parent / f"{grown}.jsonl"
        last = json.loads(path.read_text().splitlines()[-1])
        with path.open("a", encoding="utf-8") as stream:
            for sequence in range(last["sequence"] + 1, last["sequence"] + 5):
                stream.write(json.dumps(last | {"sequence": sequence, "event": "user.message",
                                                "data": {"text": "keyword oversized " + "x" * 600}}) + "\n")
        with EventLog(self.log.path.parent) as huge:
            huge.append("session.started", task=None, workdir=str(self.root))
            huge.append("user.message", text="keyword oversized " + "x" * 3_000)
        scrubbed.clear()
        with patch("wippen.tools.recall_index.MAX_LOG_TEXT", 2_000):
            result = search_index(self.log.path, "keyword", None, scrub=scrub)
            # Logs only grow, so neither is read again until it changes.
            repeated = search_index(self.log.path, "keyword", None, scrub=scrub)
        self.assertIn(f"Session {matching}, sequence 2", result)
        self.assertNotIn(grown, result)
        self.assertNotIn(huge.session_id, result)
        self.assertIn("2 too large to index", result)
        self.assertNotIn("not yet indexed", result)
        self.assertIn("Refreshed 0 sessions, read 0 bytes", repeated)
        self.assertIn("2 too large to index", repeated)
        self.assertEqual([text for text in scrubbed if "oversized" in text], [])
        with closing(sqlite3.connect(self.log.path.parent / "recall.sqlite3")) as db:
            # The revision indexed before the log grew is gone as well.
            self.assertIsNone(db.execute("SELECT 1 FROM sessions WHERE session_id = ?", (grown,)).fetchone())

    def test_index_tries_a_log_that_ran_out_of_time_after_the_others(self):
        import sqlite3
        from wippen.tools.recall_index import search_index

        oldest, slow, newest = self.older(), self.older(), self.older()
        for age, identifier in enumerate((newest, slow, oldest)):
            moment = 1_700_000_000_000_000_000 - age * 1_000_000_000
            os.utime(self.log.path.parent / f"{identifier}.jsonl", ns=(moment, moment))
        clock = [0.0]

        def scrub(text):
            # Every refresh runs out of time on this log, as one with a few
            # MiB of text can on a slow or busy machine.
            if slow in text:
                clock[0] += 10.0
            return text

        with (patch("wippen.tools.recall_index.monotonic", lambda: clock[0]),
              patch("wippen.tools.recall_past.monotonic", lambda: clock[0])):
            first = search_index(self.log.path, "keyword", None, scrub=scrub)
            if first is None:
                self.skipTest("SQLite build has no FTS5 index.")
            second = search_index(self.log.path, "keyword", None, scrub=scrub)
        self.assertIn(newest, first)
        self.assertNotIn(oldest, first)
        self.assertIn("not yet indexed", first)
        self.assertIn(oldest, second)
        self.assertNotIn(slow, second)
        self.assertIn("not yet indexed", second)
        unindexed = "SELECT name, too_large_at FROM unindexed"
        with closing(sqlite3.connect(self.log.path.parent / "recall.sqlite3")) as db:
            self.assertEqual(db.execute(unindexed).fetchall(), [(f"{slow}.jsonl", None)])
        (self.log.path.parent / f"{slow}.jsonl").unlink()
        search_index(self.log.path, "keyword", None, scrub=scrub)
        with closing(sqlite3.connect(self.log.path.parent / "recall.sqlite3")) as db:
            self.assertEqual(db.execute(unindexed).fetchall(), [])

    def test_index_refresh_deletes_nothing_after_its_deadline(self):
        import sqlite3
        from wippen.tools.recall_index import search_index

        identifier = self.older()
        if search_index(self.log.path, "keyword", None, scrub=lambda text: text) is None:
            self.skipTest("SQLite build has no FTS5 index.")
        path = self.log.path.parent / f"{identifier}.jsonl"
        last = json.loads(path.read_text().splitlines()[-1])
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(last | {"sequence": last["sequence"] + 1, "event": "user.message",
                                            "data": {"text": "keyword appended"}}) + "\n")
        index = self.log.path.parent / "recall.sqlite3"
        stored = "SELECT character_revision FROM sessions WHERE session_id = ?"
        with closing(sqlite3.connect(index)) as db:
            before = db.execute(stored, (identifier,)).fetchone()
        clock = [0.0]

        def slow_scrub(text):
            # The project is scrubbed last, after the new revision is read.
            if text == str(self.root):
                clock[0] = 10.0
            return text

        with (patch("wippen.tools.recall_index.monotonic", lambda: clock[0]),
              patch("wippen.tools.recall_past.monotonic", lambda: clock[0])):
            expired = search_index(self.log.path, "keyword appended", None, scrub=slow_scrub)
        self.assertIn("not yet indexed", expired)
        # Removing the earlier revision scans the text table, which would
        # hold the write lock past the deadline.
        with closing(sqlite3.connect(index)) as db:
            self.assertEqual(db.execute(stored, (identifier,)).fetchone(), before)
        retried = search_index(self.log.path, "keyword appended", None, scrub=lambda text: text)
        self.assertIn(f"Session {identifier}, sequence {last['sequence'] + 1}", retried)

    def test_index_leaves_the_search_to_the_scan_when_this_log_reads_slowly(self):
        from wippen.tools.recall_past import _open_history

        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="all")
        matching = self.older()
        clock = [0.0]

        def slow_open(path):
            # Reading this session's first record takes past the deadline.
            if path.name == self.log.path.name:
                clock[0] = 10.0
            return _open_history(path)

        with (patch("wippen.tools.recall_index.monotonic", lambda: clock[0]),
              patch("wippen.tools.recall_past.monotonic", lambda: clock[0]),
              patch("wippen.tools.recall_index._open_history", slow_open)):
            result = self.ask(query="keyword", scope="past")
        self.assertIn(f"Session {matching}, sequence 2", result)
        self.assertIn("prior cross-project sessions", result)

    def test_scan_budget_stops_on_a_record_that_took_past_the_deadline(self):
        from io import BytesIO
        from wippen.tools.recall_past import ScanBudget, ScanStopped

        line = b'{"event": "user.message", "data": {}}\n'
        loads = json.loads
        clock = [0.0]

        class SlowStream(BytesIO):
            def readline(self, size=-1):
                clock[0] = 10.0
                return super().readline(size)

        def slow_loads(data):
            clock[0] = 10.0
            return loads(data)

        with patch("wippen.tools.recall_past.monotonic", lambda: clock[0]):
            # A line read after the deadline, which can be 64 MiB, is not parsed.
            with (patch("wippen.tools.recall_past.json.loads", side_effect=AssertionError("parsed")),
                  self.assertRaises(ScanStopped)):
                ScanBudget(1.0, 1_000).read_record(SlowStream(line))
            clock[0] = 0.0
            # A record parsed after the deadline is not returned.
            with patch("wippen.tools.recall_past.json.loads", slow_loads), self.assertRaises(ScanStopped):
                ScanBudget(1.0, 1_000).read_record(BytesIO(line))
            clock[0] = 0.0
            self.assertEqual(ScanBudget(1.0, 1_000).read_record(BytesIO(line))["event"], "user.message")

    def test_past_scopes_project_and_propagates_a_late_marker(self):
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="project")
        matching = self.older(marked=True)
        child = self.older(child=True)
        other = self.root / "other-project"
        other.mkdir()
        unrelated = self.older(workdir=other)
        result = self.ask(query="keyword", scope="past")
        self.assertIn(matching, result)
        self.assertNotIn(child, result)
        self.assertNotIn(unrelated, result)
        self.assertNotIn("tool-output-only", result)
        self.assertTrue(self.log.untrusted)
        records = [json.loads(line) for line in self.log.path.read_text().splitlines()]
        mark, = [entry for entry in records if entry["event"] == "security.context_marked"]
        self.assertEqual(mark["data"]["source"], "recall")

    def test_past_counts_a_non_object_record_as_one_unreadable_log(self):
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="project")
        matching = self.older()
        for name, first in (("array", "[]"), ("text-data", '{"event": "session.started", "data": "x"}')):
            (self.log.path.parent / f"{name}.jsonl").write_text(first + "\n", encoding="utf-8")
        result = self.ask(query="keyword", scope="past")
        self.assertIn(matching, result)
        self.assertIn("2 logs could not be read", result)

    def test_past_after_resume_finds_sessions_opened_since_this_one_started(self):
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="project")
        newer = self.older(time=self.after_start())
        self.log.append("session.resumed", after_sequence=self.log.sequence)
        self.assertIn(f"Session {newer}, sequence 2\nkeyword {newer}", self.ask(query="keyword", scope="past"))

    def test_past_never_returns_this_session_even_from_a_copy_of_its_log(self):
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="project")
        self.log.append("user.message", text="keyword in this session")
        os.link(self.log.path, self.log.path.parent / "linked.jsonl")
        (self.log.path.parent / "copied.jsonl").write_bytes(self.log.path.read_bytes())
        matching = self.older(time=self.after_start())
        result = self.ask(query="keyword", scope="past")
        self.assertIn(matching, result)
        self.assertNotIn(self.log.session_id, result)
        self.assertNotIn("in this session", result)
        self.assertIn("checked 3 logs", result)

    def test_past_withholds_a_log_another_process_is_still_writing(self):
        # A trailing partial record means the scan has not reached the end of
        # that log, so neither its matches nor its marker reach this session.
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="project")
        growing = self.older(marked=True, time=self.after_start())
        path = self.log.path.parent / f"{growing}.jsonl"
        record = json.dumps({"version": 4, "session_id": growing, "sequence": 5, "event": "user.message",
                             "time": self.after_start(), "data": {"text": "keyword appended later"}})
        with path.open("a", encoding="utf-8") as stream:
            stream.write(record[:-10])
        (self.log.path.parent / "opening.jsonl").write_text('{"version": 1, "session_id": "opening"', encoding="utf-8")
        result = self.ask(query="keyword", scope="past")
        self.assertNotIn(growing, result)
        self.assertIn("2 logs could not be read", result)
        self.assertFalse(self.log.untrusted)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(record[-10:] + "\n")
        result = self.ask(query="keyword", scope="past")
        self.assertIn(f"Session {growing}, sequence 5\nkeyword appended later", result)
        self.assertIn("1 logs could not be read", result)
        self.assertTrue(self.log.untrusted)

    def test_past_bytes_count_only_this_project_and_skip_large_logs(self):
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="project")
        other = self.root / "other-project"
        other.mkdir()
        matching = self.older()
        others = [self.older(workdir=other, header=1_500) for _ in range(4)]
        large = self.older(body=4_000)
        # Newest first: one large log of this project, other projects, then the match.
        for age, identifier in enumerate((large, *others, matching)):
            moment = 1_700_000_000_000_000_000 - age * 1_000_000_000
            os.utime(self.log.path.parent / f"{identifier}.jsonl", ns=(moment, moment))
        with patch("wippen.tools.recall_past.PAST_BYTES", 3_000):
            result = self.ask(query=matching, scope="past")
        self.assertIn(f"Session {matching}, sequence 2", result)
        self.assertIn("Searched 1 prior project sessions and skipped 1 ", result)
        self.assertNotIn("scan budget was reached", result)

    def test_past_budgets_discard_unfinished_session(self):
        self.registry, _ = builtin_registry(Workspace(self.root), self.log, recall_scope="project")
        matching = self.older(marked=True)
        with patch("wippen.tools.recall_past.PAST_BYTES", 500):
            result = self.ask(query="keyword", scope="past")
        self.assertIn("skipped 1 ", result)
        self.assertNotIn(matching, result)
        self.assertFalse(self.log.untrusted)
        clock = [0.0]

        def expire_after_match(text, query):
            found = matching_excerpt(text, query)
            if found is not None:
                clock[0] = 10.0
            return found

        # The time limit passes after the match but before the marker record.
        with (patch("wippen.tools.recall_past.monotonic", lambda: clock[0]),
              patch("wippen.tools.recall_past.matching_excerpt", expire_after_match)):
            result = self.ask(query="keyword", scope="past")
        self.assertIn("scan budget was reached", result)
        self.assertNotIn(matching, result)
        self.assertFalse(self.log.untrusted)
        with patch("wippen.tools.recall_past.PAST_SECONDS", 0):
            self.assertIn("scan budget was reached", self.ask(query="keyword", scope="past"))
