import unittest
from unittest.mock import Mock

from wippen.core.messages import ToolCall
from wippen.core.tool_registry import Tool, ToolApproval, ToolDefinition, ToolError, ToolRegistry


SCHEMA = {
    "type": "object",
    "properties": {"name": {"type": "string"}},
    "required": ["name"],
    "additionalProperties": False,
}


class ToolRegistryTests(unittest.TestCase):
    def test_unknown_and_invalid_calls_retain_their_ids_without_running_handlers(self):
        handler = Mock(return_value="handled")
        registry = ToolRegistry((Tool(ToolDefinition("known", "A fixture tool", SCHEMA), handler),))
        for call in (ToolCall("unknown", "other", {}), ToolCall("bad", "known", {"name": 1})):
            with self.subTest(call=call):
                result = registry.execute(call)
                self.assertEqual(result.call_id, call.id)
                self.assertTrue(result.is_error)
        handler.assert_not_called()

    def test_safe_errors_preserve_guidance_and_unexpected_errors_do_not_echo_payloads(self):
        for error, expected in (
            (ToolError("Choose a different file."), "Choose a different file."),
            (RuntimeError("fixture private data"), "Tool known failed (RuntimeError)."),
        ):
            with self.subTest(error=error):
                handler = Mock(side_effect=error)
                registry = ToolRegistry((Tool(ToolDefinition("known", "A fixture tool", SCHEMA), handler),))
                result = registry.execute(ToolCall("call", "known", {"name": "a"}))
                self.assertEqual((result.call_id, result.text, result.is_error), ("call", expected, True))

    def test_schema_references_are_local_or_fail_closed(self):
        local = {**SCHEMA, "$defs": {"name": {"type": "string"}}, "properties": {"name": {"$ref": "#/$defs/name"}}}
        remote = {**SCHEMA, "properties": {"name": {"$ref": "https://fixture.invalid/schema"}}}
        handler = Mock(return_value="handled")
        registry = ToolRegistry((
            Tool(ToolDefinition("local", "Local reference", local), handler),
            Tool(ToolDefinition("remote", "External reference", remote), handler),
        ))
        self.assertFalse(registry.execute(ToolCall("first", "local", {"name": "a"})).is_error)
        unresolved = registry.execute(ToolCall("second", "remote", {"name": "a"}))
        self.assertTrue(unresolved.is_error)
        self.assertIn("could not be resolved", unresolved.text)
        handler.assert_called_once_with({"name": "a"})

    def test_approval_runs_after_validation_and_is_recorded_before_side_effect(self):
        sequence = []
        handler = Mock(side_effect=lambda _: sequence.append("handler") or "handled")
        callback = Mock(side_effect=lambda _: ToolApproval(True, "user"))
        registry = ToolRegistry((
            Tool(ToolDefinition("write", "A side-effect fixture", SCHEMA, read_only=False), handler),
        ))
        approved = registry.execute(ToolCall("a", "write", {"name": "b"}), approve=callback, on_approval=sequence.append)
        self.assertFalse(approved.is_error)
        self.assertEqual(sequence, [ToolApproval(True, "user"), "handler"])
        callback.reset_mock()
        self.assertTrue(registry.execute(ToolCall("bad", "write", {}), approve=callback).is_error)
        callback.assert_not_called()

    def test_declarations_are_sorted_and_independent_of_source_mutation(self):
        first_schema = {**SCHEMA, "required": ["name"]}
        registry = ToolRegistry((
            Tool(ToolDefinition("z", "Last", first_schema), Mock()),
            Tool(ToolDefinition("a", "First", SCHEMA), Mock()),
        ))
        self.assertEqual([item.name for item in registry.definitions], ["a", "z"])
        first_schema["required"].clear()
        registry.definitions[-1].parameters["required"].clear()
        self.assertEqual(registry.definitions[-1].parameters["required"], ["name"])

    def test_failed_or_mutating_approval_cannot_modify_the_validated_call(self):
        handler = Mock(return_value="saved")
        registry = ToolRegistry((
            Tool(ToolDefinition("write", "A side effect", SCHEMA, read_only=False), handler),
        ))
        call = ToolCall("call", "write", {"name": "original"})
        decisions = []
        denied = registry.execute(call, approve=Mock(side_effect=RuntimeError("secret detail")), on_approval=decisions.append)
        self.assertTrue(denied.is_error)
        handler.assert_not_called()
        # The denial says the prompt failed, without echoing the exception's message.
        failure = "The approval prompt failed (RuntimeError)."
        self.assertEqual(decisions, [ToolApproval(False, "policy", error=failure)])
        self.assertEqual(denied.text, f"Tool was not approved and was not executed. {failure}")

        def approve(copied_call):
            copied_call.arguments["name"] = "replacement"
            return ToolApproval(True, "user")

        self.assertFalse(registry.execute(call, approve=approve).is_error)
        handler.assert_called_once_with({"name": "original"})

    def test_an_invalid_approval_decision_is_denied_with_its_type(self):
        handler = Mock(return_value="saved")
        registry = ToolRegistry((
            Tool(ToolDefinition("write", "A side effect", SCHEMA, read_only=False), handler),
        ))
        for returned, name in (
            (None, "NoneType"),
            (True, "bool"),
            # Only the registry may decide by policy, even to allow.
            (ToolApproval(True, "policy"), "ToolApproval"),
            (ToolApproval(1, "user"), "ToolApproval"),
        ):
            with self.subTest(returned=returned):
                decisions = []
                denied = registry.execute(
                    ToolCall("call", "write", {"name": "a"}), approve=Mock(return_value=returned),
                    on_approval=decisions.append,
                )
                failure = f"The approval prompt returned an invalid decision ({name})."
                self.assertEqual(decisions, [ToolApproval(False, "policy", error=failure)])
                self.assertEqual(denied.text, f"Tool was not approved and was not executed. {failure}")
        handler.assert_not_called()

    def test_handler_cannot_modify_the_saved_tool_arguments(self):
        def modify(arguments):
            arguments["name"] = "modified"
            return "done"

        registry = ToolRegistry((Tool(ToolDefinition("known", "A fixture", SCHEMA), modify),))
        call = ToolCall("read", "known", {"name": "original"})
        self.assertFalse(registry.execute(call).is_error)
        self.assertEqual(call.arguments, {"name": "original"})
