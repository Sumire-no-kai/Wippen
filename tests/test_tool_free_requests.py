"""Leave tool fields out of tool-free requests and keep tool-bearing requests byte for byte."""

import json
from types import SimpleNamespace
from unittest import TestCase

from wippen.core.messages import Conversation, UserMessage
from wippen.core.tool_registry import ToolDefinition
from wippen.providers.anthropic_messages import AnthropicSession
from wippen.providers.chat_completions import ChatCompletionsSession
from wippen.providers.gemini_interactions import GeminiSession
from wippen.providers.openai_responses import ResponsesSession

SESSIONS = {
    "anthropic": AnthropicSession, "responses": ResponsesSession,
    "gemini": GeminiSession, "chat": ChatCompletionsSession,
}
TOOL = ToolDefinition("look", "Look up a fixture.",
                      {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]})
# Requests serialized before tool-free requests changed, for a session with one tool.
WITH_TOOLS = {
    'anthropic-True': (
        '{"model": "fixture-model", "system": "System.", "tools": [{"name": "look", "description": "Look up a fixture.", "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}], "tool_choice": {"type": "auto"}, "messages": [{"role": "user", "content": "Hello."}]}'
    ),
    'anthropic-False': (
        '{"model": "fixture-model", "system": "System.", "tools": [{"name": "look", "description": "Look up a fixture.", "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}], "tool_choice": {"type": "none"}, "messages": [{"role": "user", "content": "Hello."}, {"role": "system", "content": "This is the last turn. Use the information you have, and say what is still missing."}]}'
    ),
    'responses-True': (
        '{"model": "fixture-model", "input": [{"role": "user", "content": "Hello."}], "tools": [{"type": "function", "name": "look", "description": "Look up a fixture.", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}, "strict": false}], "tool_choice": "auto", "reasoning": {"effort": "medium", "context": "all_turns"}, "instructions": "System."}'
    ),
    'responses-False': (
        '{"model": "fixture-model", "input": [{"role": "user", "content": "Hello."}, {"role": "developer", "content": "This is the last turn. Use the information you have, and say what is still missing."}], "tools": [{"type": "function", "name": "look", "description": "Look up a fixture.", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}, "strict": false}], "tool_choice": "none", "reasoning": {"effort": "medium", "context": "all_turns"}, "instructions": "System."}'
    ),
    'gemini-True': (
        '{"store": false, "stream": true, "model": "fixture-model", "system_instruction": "System.", "input": [{"type": "user_input", "content": [{"type": "text", "text": "Hello."}]}], "tools": [{"type": "function", "name": "look", "description": "Look up a fixture.", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}], "generation_config": {"max_output_tokens": 256, "tool_choice": "auto"}}'
    ),
    'gemini-False': (
        '{"store": false, "stream": true, "model": "fixture-model", "system_instruction": "System.", "input": [{"type": "user_input", "content": [{"type": "text", "text": "Hello."}]}, {"type": "user_input", "content": [{"type": "text", "text": "This is the last turn. Use the information you have, and say what is still missing."}]}], "tools": [{"type": "function", "name": "look", "description": "Look up a fixture.", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}], "generation_config": {"max_output_tokens": 256, "tool_choice": "none"}}'
    ),
    'chat-True': (
        '{"stream": true, "stream_options": {"include_usage": true}, "model": "fixture-model", "max_tokens": 256, "messages": [{"role": "system", "content": "System."}, {"role": "user", "content": "Hello."}], "tools": [{"type": "function", "function": {"name": "look", "description": "Look up a fixture.", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}}], "tool_choice": "auto"}'
    ),
    'chat-False': (
        '{"stream": true, "stream_options": {"include_usage": true}, "model": "fixture-model", "max_tokens": 256, "messages": [{"role": "system", "content": "System."}, {"role": "user", "content": "Hello."}, {"role": "user", "content": "This is the last turn. Use the information you have, and say what is still missing."}], "tools": [{"type": "function", "function": {"name": "look", "description": "Look up a fixture.", "parameters": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}}}], "tool_choice": "none"}'
    ),
}


def request(protocol, tools, *, allow_tools):
    session = SESSIONS[protocol](SimpleNamespace(base_url="https://fixture.invalid"), "fixture-model", "System.", 256,
                                 tools=tools)
    return session.prepare(Conversation.start(UserMessage("Hello.")), allow_tools=allow_tools).send.args[0]


class ToolFreeRequestTests(TestCase):
    def test_requests_with_tools_are_unchanged(self):
        for key, expected in WITH_TOOLS.items():
            protocol, allow = key.split("-")
            with self.subTest(key):
                self.assertEqual(json.dumps(request(protocol, (TOOL,), allow_tools=allow == "True")), expected)

    def test_requests_without_tools_omit_tools_and_tool_choice(self):
        for protocol in SESSIONS:
            for allow in (True, False):
                with self.subTest(protocol, allow_tools=allow):
                    sent = request(protocol, (), allow_tools=allow)
                    self.assertNotIn("tools", sent)
                    self.assertNotIn("tool_choice", sent)
                    self.assertNotIn("tool_choice", sent.get("generation_config", {}))
