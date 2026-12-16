"""Check bounded waiting without sleeping or making model requests."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from wippen.core.messages import ToolCall
from wippen.core.tool_registry import ToolContext, ToolInterrupted, ToolRegistry
from wippen.tools.builtins import Wait


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.registry = ToolRegistry((Wait(),))
        self.call = ToolCall("wait-id", "wait", {"seconds": 600})

    @patch("wippen.tools.builtins.time")
    def test_single_wait_uses_monotonic_deadline_and_claims_no_success(self, clock):
        clock.monotonic.side_effect = [0, 0, 599.875, 600]
        result = self.registry.execute(self.call, context=ToolContext("parent", 1, lambda: False, Mock()))
        self.assertFalse(result.is_error)
        self.assertIn("600 seconds", result.text)
        self.assertIn("No external status", result.text)
        self.assertEqual(clock.sleep.call_args.args, (0.125,))

    @patch("wippen.tools.builtins.time.sleep")
    def test_stop_for_cancellation_or_actionable_message(self, sleep):
        context = ToolContext("parent", 1, Mock(side_effect=[False, True]), Mock())
        with self.assertRaises(ToolInterrupted):
            self.registry.execute(self.call, context=context)
        sleep.assert_called_once()
        agents = Mock()
        agents.needs_owner.return_value = False
        agents.log.inbox.pending.side_effect = [[SimpleNamespace(kind="queue")], [SimpleNamespace(kind="message")]]
        context = ToolContext("parent", 1, lambda: False, Mock(), agents=agents)
        self.assertIn("early", self.registry.execute(self.call, context=context).text)
        self.assertEqual(sleep.call_count, 2)

    @patch("wippen.tools.builtins.time.sleep")
    def test_missing_session_and_invalid_durations_fail_without_sleeping(self, sleep):
        self.assertTrue(self.registry.execute(self.call).is_error)
        for invalid in (0, -1, 3601, 0.5, True):
            result = self.registry.execute(ToolCall("bad", "wait", {"seconds": invalid}),
                                           context=ToolContext("parent", 1, lambda: False, Mock()))
            self.assertTrue(result.is_error)
        sleep.assert_not_called()
