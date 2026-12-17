from unittest import TestCase

from bench.tool_catalogs import HISTORY, MODES, SERVERS, browse, fixture, measure
from wippen.core.messages import ToolCall
from wippen.tools.tool_loading import ToolLoading


class CatalogTests(TestCase):
    def test_every_page_reaches_the_original_definition_even_after_a_miss(self):
        for width in (0, 24):
            tools = fixture(width)
            loader = ToolLoading(tools, enabled=True)
            for query in ("", "查找记录", "absent phrase"):
                seen = {}
                for server in SERVERS:
                    for number in range(1, 4):
                        page = browse(tools, server, number, query)
                        self.assertEqual(page["matches"], 0 if query else 16)
                        self.assertEqual(page["more"], number < 3)
                        for name in page["items"]:
                            self.assertNotIn(name, seen)
                            call = ToolCall("load", "load_tool", {"name": name})
                            seen[name] = loader.resolve_call(call, set())[1]
                self.assertEqual(seen, {t.name: t for t in tools})
            self.assertEqual(browse(tools, "games", query=tools[-1].name)["matches"], 1)
            self.assertEqual(browse(tools, "books", query="lookup_15")["matches"], 1)
            self.assertEqual(browse(tools, "games", query="by index 15")["matches"], 1)
            self.assertEqual(browse(tools, "games", query="filter_23")["matches"], 16 if width else 0)
            self.assertTrue(loader.resolve_call(ToolCall("id", "load_tool", {"name": "lookup_15"}), set())[0].is_error)

    def test_transport_prefixes_and_eager_fallback(self):
        for protocol in HISTORY:
            for width in (0, 24):
                with self.subTest(protocol=protocol, width=width):
                    full, summary, group = [measure(protocol, width, mode) for mode in MODES]
                    if protocol == "gemini":
                        self.assertEqual([r["total"] for r in (summary, group)], [full["total"]] * 2)
                    else:
                        self.assertLess(group["first"], summary["first"])
                        self.assertLess(summary["first"], full["first"])
                        self.assertIn("load_tool", summary)
                        self.assertIn("browse", group)
