import json
import os
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from wippen.core.context import ContextLimits, ContextMeter
from wippen.core.messages import Conversation, NativeContent, ToolMessage, ToolResult, UserMessage
from wippen.core.tool_registry import ToolDefinition
from wippen.tools.workspace import TEXT_LIMIT, ReadError, read_text


class ContextTests(unittest.TestCase):
    def test_input_budget_honors_both_limit_types(self):
        self.assertEqual(ContextLimits(100, 90).allowed_input(5), 90)
        self.assertEqual(ContextLimits(100, 90).allowed_input(20), 80)
        self.assertEqual(ContextLimits(100).allowed_input(20), 80)

    def test_smaller_local_window_keeps_native_compaction_ceiling(self):
        limits = ContextLimits(100, 990, native_window_tokens=1000)
        self.assertEqual(limits.allowed_input(20), 80)
        self.assertEqual(limits.hard_input_limit(), 990)

    def test_loaded_definitions_count_once_wherever_a_request_carries_them(self):
        schema = {"type": "object", "properties": {f"option_{i}": {"type": "string"} for i in range(200)}}
        tool = ToolDefinition("mcp__records__find", "Find a record.", schema, source="mcp")
        size = len(json.dumps(schema)) // 3
        base = Conversation("Start", (UserMessage("Start"),))
        result = ToolMessage((ToolResult("load", "ready"),))
        loaded = ToolMessage(result.results, (tool,))
        carried = {"type": "compaction", "tool_changes": [{"tool": {"definition": {
            "name": tool.name, "input_schema": dict(reversed(schema.items()))}}}]}

        def estimate(window, meter=None):
            return (meter or ContextMeter()).estimate(window, (), "Stable instructions")

        def added(before, after, meter=None):
            return estimate(after, meter) - estimate(before, meter)

        opaque = {"type": "compaction", "data": "opaque"}
        kept = {"type": "additional_tools", "tools": [{"name": tool.name, "parameters": schema}]}
        summary, retained = (replace(base, checkpoint=NativeContent("openai", items)) for items in ((opaque,), (kept, opaque)))
        anchored = ContextMeter()
        anchored.observe(base, 1000)
        for name, before, after, meter in (
            ("whole window", base.append(result), base.append(loaded), None),
            ("after a provider count", base.append(result), base.append(loaded), anchored),
            ("handoff window", base, replace(base, restored_tools=(tool,)), None),
            ("declared after a checkpoint", summary, replace(summary, restored_tools=(tool,)), None),
            ("declared again after a checkpoint that kept it", retained, replace(retained, restored_tools=(tool,)), None),
        ):
            with self.subTest(name):
                self.assertTrue(size <= added(before, after, meter) <= size + 100)
        checkpoint = replace(base, checkpoint=NativeContent("anthropic", (carried,)))
        self.assertEqual(added(checkpoint, replace(checkpoint, restored_tools=(tool,))), 0)
        # A provider count of the window already includes the definition.
        counted = ContextMeter()
        counted.observe(base.append(loaded), 5000)
        self.assertEqual(estimate(base.append(loaded), counted), 5000)

    def test_workspace_resolves_directory_and_blocks_environment_names_case_insensitively(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            (root / "alias").symlink_to(workspace, target_is_directory=True)
            (workspace / "file.txt").write_text("fixture")
            (workspace / ".ENV").write_text("fixture")
            if os.name == "nt":
                with self.assertRaises(ReadError):
                    read_text(root / "alias", "file.txt")
                access_path = workspace
            else:
                access_path = root / "alias"
            self.assertEqual(read_text(access_path, "file.txt"), "fixture")
            with self.assertRaisesRegex(ReadError, "Environment files are private"):
                read_text(access_path, ".ENV")

    def test_pages_use_character_offsets_for_utf8_and_long_lines(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            prefix = "雪" * TEXT_LIMIT
            (root / "large.txt").write_text(prefix + "🎹end", encoding="utf-8")
            first = read_text(root, "large.txt")
            self.assertTrue(first.startswith(prefix))
            self.assertIn(f"offset={TEXT_LIMIT}", first)
            self.assertEqual(read_text(root, "large.txt", TEXT_LIMIT), "🎹end")
            self.assertEqual(read_text(root, "large.txt", TEXT_LIMIT + 100), "")
            with self.assertRaisesRegex(ReadError, "nonnegative integer"):
                read_text(root, "large.txt", -1)
