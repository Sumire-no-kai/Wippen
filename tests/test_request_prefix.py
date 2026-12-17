"""Exercise the generation bodies that reached the four offline HTTP transports."""

from dataclasses import asdict, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import httpx2

import test_gemini_interactions as gemini
import test_tool_loading as loading
from bench.request_prefix import Capture, HISTORY, compare, reports
from wippen.core.events import EventLog
from wippen.core.messages import (
    Conversation, ModelError, ToolMessage, ToolResult, UserMessage, message_record, result_record,
)
from wippen.core.sessions import instructions_message, restore
from wippen.providers.gemini_interactions import GeminiSession


def response(protocol, load):
    name = loading.MCP_NAME
    args = {"name": name}
    if protocol == "anthropic":
        if load:
            return loading.messages_call("load", "load_tool", args)
        return loading.anthropic_stream({"type": "text", "text": ""}, "end_turn")
    if protocol == "openai":
        item = loading.response_call("load", "load_tool", args) if load else loading.ANSWER
        return loading.sse(loading.terminal([item]))
    if protocol == "chat-completions":
        delta = {"tool_calls": [loading.chat_call(0, "load", "load_tool", args)]} if load else {"content": "Done"}
        return loading.chat_stream(loading.chat_chunk(delta), loading.chat_chunk(finish="tool_calls" if load else "stop"),
                                   loading.chat_chunk(usage=loading.CHAT_USAGE))
    if load:
        return gemini.stream(gemini.start(0, "function_call", id="load", name=name, arguments={}),
                             gemini.delta(0, "arguments_delta", arguments='{"query":"example"}'),
                             gemini.stop(0), gemini.completed("requires_action"))
    return gemini.answer("Done")


def adapter(protocol, handler):
    transport = httpx2.MockTransport(handler)
    tools = (loading.MCP_TOOL,)
    if protocol == "gemini":
        client = httpx2.Client(transport=transport, base_url=gemini.BASE_URL)
        return client, GeminiSession(client, gemini.MODEL, "Stable instructions", 512, tools=tools)
    factories = loading.DeferredLoadingTests
    build = {"anthropic": factories.messages_session, "openai": factories.responses_session,
             "chat-completions": factories.kimi_session}[protocol]
    return build(httpx2.Client(transport=transport), tools)


class PrefixTests(TestCase):
    def test_transport_sequence(self):
        for protocol in HISTORY:
            with self.subTest(protocol=protocol), TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
                self.sequence(protocol, log)

    def sequence(self, protocol, log):
        sent = []

        def handle(request):
            sent.append(Capture(protocol, log.session_id, log.sequence, json.loads(request.content)))
            return response(protocol, len(sent) == 1)

        client, session = adapter(protocol, handle)
        self.addCleanup(client.close)

        def send(window, model=session):
            return model.prepare(window, allow_tools=True).send(lambda: None, lambda _: None).message

        task = "Original task"
        started = {"provider": protocol, "task": task, "model": session._model}
        log.append("session.started", **started)
        log.append("turn.started", turn=1, allow_tools=True)
        window = Conversation.start(task)
        call = send(window)
        result = ToolResult(call.calls[0].id, "Available")
        log.append("model.finished", message=message_record(call), tokens=2)
        log.append("tool.finished", **result_record(result))
        batch = ToolMessage((result,), (loading.MCP_TOOL,))
        if protocol == "gemini":
            # Gemini sends full schemas eagerly and refuses inline declarations.
            self.assertEqual(sent[0].body["tools"][0]["name"], loading.MCP_NAME)
            with self.assertRaises(ModelError):
                send(window.append(call).append(batch))
            batch = ToolMessage((result,))
        else:
            log.append("tool.loaded", turn=1, definitions=[asdict(loading.MCP_TOOL)])
        log.append("turn.finished", turn=1)
        window = window.append(call).append(batch)
        reply = send(window)
        loaded = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(compare(*sent, events=loaded).status, "append_only")
        if protocol != "gemini":
            without_event = compare(*sent)
            self.assertEqual(without_event.status, "unexpected_change")
            self.assertEqual(without_event.cause, "unrecorded tool declaration")
        log.append("turn.started", turn=2, allow_tools=True)
        log.append("model.finished", message=message_record(reply), tokens=2)
        log.append("turn.finished", turn=2)
        log.append("session.finished", answer=reply.text, tokens=4)

        window = window.append(reply)
        send(window)
        self.assertEqual(compare(*sent[-2:]).status, "append_only")
        log.append("workspace.instructions_updated", instructions="New guidance")
        window = window.append(instructions_message("New guidance"))
        send(window)
        self.assertEqual(compare(*sent[-2:]).status, "append_only")

        resumed = restore(log.path, started).conversation
        send(resumed)
        self.assertEqual(compare(*sent[-2:]).status, "identical")
        before = sent[-1]
        reminder = UserMessage("Summary", kind="compaction_resume")
        log.append("context.compacted", status="ok", trigger="automatic", window={
            "checkpoint": None, "messages": [message_record(reminder)]})
        send(Conversation(task, (reminder,)))
        after = sent[-1]
        events = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
        send(restore(log.path, started).conversation)
        replay = sent[-1].body
        self.assertEqual(compare(after, sent[-1]).status, "identical")
        self.assertEqual(compare(before, after).status, "unexpected_change")
        check = compare(before, after, events=events, replay=replay)
        self.assertEqual((check.status, check.cause), ("incomparable", "context.compacted"))
        self.assertEqual(compare(before, after, events=events, replay=before.body).status, "unexpected_change")
        self.assertEqual(compare(before, after, events=events[:-1], replay=replay).status, "unexpected_change")
        self.assertEqual(compare(after, replace(after, session_id="another")).status, "new_model_or_session")

        wrong_session = [{**events[-1], "session_id": "another"}]
        stale = [{**events[-1], "sequence": before.sequence}]
        failed = [{**events[-1], "data": {"status": "error"}}]
        for mismatch in (wrong_session, stale, failed):
            self.assertEqual(compare(before, after, events=mismatch, replay=replay).status, "unexpected_change")

        send(Conversation.start("Edited task"))
        self.assertEqual(compare(sent[0], sent[-1]).cause, "earlier message changed")
        # Use the eager tool path on every adapter to exercise native schema layouts.
        original = replace(loading.MCP_TOOL, source="builtin")
        for tool in (original, replace(original, name="renamed")):
            send(Conversation.start(task), type(session)(client, session._model, "Stable instructions", 512,
                                                         tools=(tool,)))
        self.assertEqual(compare(*sent[-2:]).cause, "tool renamed")
        send(Conversation.start("Different task"), type(session)(client, "alternative", "Stable instructions", 512))
        self.assertEqual(compare(after, sent[-1]).status, "new_model_or_session")

    def test_diagnostics_hide_content_and_dynamic_keys(self):
        secret = "private-input"
        for protocol, history in HISTORY.items():
            body = {"model": "a", "tools": [{"name": "original"}], history: [{"content": {secret: 1}}]}
            old = Capture(protocol, "one", 3, body)
            rename = replace(old, body={**body, "tools": [{"name": secret}]})
            report = compare(old, rename)
            self.assertEqual((report.path, report.cause), ("$.tools[0].name", "tool renamed"))
            self.assertEqual(report.history_lengths, (1, 1))
            self.assertEqual(report.value_bytes, (10, 15))
            edit = replace(old, body={**body, history: [{"content": {secret: secret}}]})
            report = compare(old, edit)
            self.assertEqual((report.path, report.cause), (f"$.{history}[0].content.*", "earlier message changed"))
            output = list(reports([json.dumps(asdict(c)) for c in (old, edit, rename)] + [secret]))
            self.assertEqual([r.status for r in output], ["unexpected_change", "unexpected_change", "incomparable"])
            self.assertNotIn(secret, str(output))
            self.assertEqual(compare(old, replace(old, body={})).status, "incomparable")
            self.assertEqual(compare(old, replace(old, protocol="unknown")).status, "incomparable")
