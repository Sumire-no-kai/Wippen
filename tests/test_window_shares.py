from copy import deepcopy
import unittest

from bench.window_shares import MEMORY_CONTEXT_HEADING, PARTS, RULES, SKILLS, estimate, first_request


class WindowShareTests(unittest.TestCase):
    def setUp(self):
        workspace = "\n\nWorkspace rules:\nKeep snapshots."
        rules = RULES + "All projects:\n- [rule1] Use English."
        memory = MEMORY_CONTEXT_HEADING + "The examples use Python."
        self.started = dict(
            system="Base" + workspace + rules + memory, workspace_instructions=workspace, task="Check the tests.",
            memory_loaded=["m1"], memory_context=memory, rules={"all": {"ids": ["rule1"]}},
            tools=[dict(name="use_skill", description="Load. " + SKILLS + "- lint: Review files.",
                        parameters={"properties": {"name": {"type": "string", "enum": ["lint"]}}})],
        )
        self.checked = sum(estimate(self.started).values())

    def run_report(self, total, **changes):
        started = self.started | changes
        rows = [
            dict(event="session.started", data=started),
            dict(event="turn.started", data=dict(allow_tools=True)),
            dict(event="context.checked", data=dict(source="estimate", input_tokens=self.checked)),
            dict(event="model.finished", data=dict(attempt=1, turn=1, input_tokens=total)),
        ]
        return first_request(rows)

    def test_all_six_sections_leaving_a_residual(self):
        before = deepcopy(self.started)
        result = self.run_report(self.checked + 1)
        self.assertEqual(self.started, before)
        self.assertEqual(result["within_ten_percent"], 1)
        self.assertEqual(result["unallocated"], 1)
        estimates = [result["estimated_" + key] for key in PARTS]
        self.assertTrue(all(value > 0 for value in estimates))
        self.assertEqual(sum(estimates), self.checked)

    def test_damaged_boundaries_never_look_like_zero_usage(self):
        tools = deepcopy(self.started["tools"])
        tools[0]["description"] = tools[0]["description"].replace("lint:", "read:")
        for changes in (
            dict(system=self.started["system"].replace(RULES, RULES.upper())),
            dict(memory_context=self.started["memory_context"].upper()),
            dict(workspace_instructions="wrong"),
            dict(tools=tools),
            dict(task="A task with a larger token estimate than the original input."),
            dict(draft_attachment_count=1),
        ):
            with self.subTest(changes=changes):
                result = self.run_report(self.checked, **changes)
                self.assertEqual(result["unallocated"], self.checked)
                self.assertEqual(result["unsupported"], 1)
                self.assertNotIn("estimated_system", result)

    def test_missing_total_or_large_error(self):
        self.assertEqual(self.run_report(None), {"missing": 1})
        self.assertEqual(first_request([]), {"missing": 1})
        for total in (self.checked // 2, self.checked * 2):
            result = self.run_report(total)
            self.assertEqual(result["unallocated"], total)
            self.assertEqual(result["excess"], max(0, self.checked - total))
            self.assertEqual(result["within_ten_percent"], 0)
