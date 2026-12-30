import unittest

from bench.skill_budget import limit_descriptions, measure
from wippen.core.tool_registry import ToolDefinition


class SkillBudgetTests(unittest.TestCase):
    def test_budget_counts_utf8_bytes_and_keeps_name_order(self):
        desc = "Available skills:\n- alpha: 甲\n- beta: 解\n- gamma: x"
        definition = ToolDefinition("use_skill", desc, {"enum": ["alpha", "beta", "gamma"]})
        trimmed = limit_descriptions(definition, 4)
        self.assertEqual(trimmed.description, "Available skills:\n- alpha: 甲\n- beta\n- gamma")
        self.assertEqual(trimmed.parameters, definition.parameters)
        self.assertEqual(limit_descriptions(definition, 7), definition)

    def test_all_names_load_even_when_the_descriptions_do_not_fit(self):
        results = measure(50, repeats=1)
        full, limited = results["full"], results["limited"]
        self.assertLess(limited["bytes"], full["bytes"])
        self.assertEqual(full["described"], 50)
        self.assertEqual(full["extra_loads"], 0)
        for result in (full, limited):
            self.assertEqual(result["named"], 50)
            self.assertEqual(result["missing"], 0)
            self.assertEqual(result["unresolved"], 0)
        hidden = 50 - limited["described"]
        self.assertGreater(hidden, 1)
        self.assertEqual(limited["extra_loads"], hidden * (hidden - 1) // 2)
