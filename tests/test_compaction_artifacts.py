import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from bench.compaction.fixture_cases import generate
from bench.compaction.runner import cuts_from, run_cut
from wippen.core.compaction_artifacts import build_artifact_index, render_artifacts, render_file_excerpts


class ArtifactIndexTests(TestCase):
    def test_completed_operations_and_current_todos_form_an_index(self):
        rows = []

        def event(kind, **data):
            rows.append({"event": kind, "time": "2026-12-06T00:00:00Z", "data": data})

        def tool(turn, name, arguments, text, **result):
            event("tool.started", turn=turn, call_id="same-across-turns", name=name, arguments=arguments)
            event("tool.finished", turn=turn, call_id="same-across-turns", status="completed", text=text, **result)

        event("session.started", workspace_instructions="Use the initial rules.")
        event("workspace.instructions_updated", instructions="Use the updated rules.")
        tool(1, "write_file", {"path": "src/a.py"}, "Wrote the file.", file_version={"operation": "created"})
        tool(2, "read_file", {"path": "src/a.py"}, "Current file")
        tool(3, "edit_file", {"path": "failed.py"}, "Denied", is_error=True)
        tool(4, "run_command", {"command": "pytest -q"}, "Exit code: 1\nOne regression failed.\n")
        tool(5, "run_command", {"command": "git commit -m update"}, "Exit code: 0\n[work aabbccd] update")
        event("subagent.linked", child_session_id="child")
        event("todo.updated", items=[{"status": "pending", "text": "Try again"}])
        index = build_artifact_index(rows)
        self.assertEqual(index.files, (("src/a.py", "Read"),))
        self.assertEqual(index.changed_files, ("src/a.py",))
        self.assertEqual(index.commits, ("aabbccd update",))
        self.assertEqual(index.workspace_update, "Use the updated rules.")
        rendered = render_artifacts(index, 160)
        self.assertIn("exit 1 · pytest -q · One regression failed.", rendered)
        self.assertIn("Read src/a.py (changed earlier)", rendered)
        self.assertIn("pending: Try again", rendered)
        self.assertLessEqual(len(rendered.encode()), 480)
        self.assertNotIn("failed.py", rendered)

    def test_file_excerpts_are_bounded_and_only_read_the_most_recent_files(self):
        paths = tuple(f"{i}.txt" for i in range(10))
        read_paths = []

        def read(path):
            read_paths.append(path)
            return "é" * 1000

        excerpts = render_file_excerpts(paths, read, 150)
        self.assertEqual(read_paths, list(paths[:5]))
        self.assertLessEqual(len(excerpts.encode()), 450)
        self.assertTrue(all(f"File: {path}" in excerpts for path in read_paths))

    def test_benchmark_recovers_artifact_facts_after_an_earlier_compaction(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "worker.jsonl"
            raw, metadata = generate("worker")
            path.write_bytes(raw)
            manifest = path.with_suffix(".json")
            manifest.write_text(json.dumps(metadata), encoding="utf-8")
            cut = cuts_from(manifest)[-1]
            result = run_cut(path, cut, "layer3", root, 90_000)
            self.assertEqual(result["status"], "ok")
            self.assertTrue(all(probe["correct"] for probe in result["probes"] if probe["category"] == "artifact"))
