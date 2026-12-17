"""Measure scripted MCP discovery on the same four transports as the prefix tests."""

from dataclasses import asdict, replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from bench.request_prefix import Capture, HISTORY, compare
from wippen.core.events import EventLog
from wippen.core.messages import Conversation, ToolMessage, ToolResult, message_record, result_record
from wippen.core.sessions import restore
from wippen.core.tool_registry import ToolDefinition
from wippen.tools.tool_loading import ToolLoading

# Reuse the actual SDK clients and scripted SSE responses from the offline suite.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_request_prefix import adapter, response, loading, gemini

PAGE = 6
SERVERS = ("books", "music", "video", "games")
MODES = ("full", "summary", "grouped")


def fixture(width):
    properties = {"query": {"type": "string"}}
    for i in range(width):
        properties[f"filter_{i}"] = {"type": "string", "description": "Optional filter for record selection."}
    return tuple(ToolDefinition(f"mcp__{server}__lookup_{i:02}", f"Find {server} records by index {i}.",
                                {"type": "object", "properties": properties, "required": ["query"]}, source="mcp")
                 for server in SERVERS for i in range(16))


def browse(tools, server, page=1, query=""):
    rows = [t for t in tools if t.name.split("__")[1] == server]
    term = query.casefold()
    found = [t for t in rows if term in (t.name + " " + t.description + " " + json.dumps(t.parameters)).casefold()]
    # A miss still exposes the entire server through a paged fallback.
    visible = found or rows
    start = (page - 1) * PAGE
    return dict(matches=len(found), total=len(rows), page=page, more=start + PAGE < len(visible),
                items={t.name: t.description for t in visible[start:start + PAGE]})


def configure(client, prototype, tools, mode):
    if mode == "full":
        # Use the same adapter encoding, marking fixtures eager for this run only.
        definitions = [replace(t, source="builtin") for t in tools]
    elif mode == "grouped":
        counts = {s: sum(t.name.split("__")[1] == s for t in tools) for s in SERVERS}
        directory = ToolDefinition("browse", "Browse MCP names and summaries. Server counts: " + json.dumps(counts),
                                   {"type": "object", "properties": {"server": {"type": "string"},
                                    "page": {"type": "integer"}, "query": {"type": "string"}},
                                    "required": ["server", "page"]})
        loader, = ToolLoading(tools, enabled=True).startup_tools
        definitions = [directory, replace(loader, description=loader.description.partition("Catalog:")[0])]
    else:
        definitions = tools
    session = type(prototype)(client, prototype._model, "Stable instructions", 512, tools=definitions)
    if mode == "grouped":
        session.tool_loading.restore_catalog(tools, inline=True)
    return session


def tool_reply(protocol, name, args):
    if protocol == "anthropic":
        return loading.messages_call(name, name, args)
    if protocol == "chat-completions":
        return loading.chat_stream(loading.chat_chunk({"tool_calls": [loading.chat_call(0, name, name, args)]}),
                                   loading.chat_chunk(finish="tool_calls"), loading.chat_chunk(usage=loading.CHAT_USAGE))
    if protocol == "openai":
        return loading.sse(loading.terminal([loading.response_call(name, name, args)]))
    return gemini.stream(gemini.start(0, "function_call", id=name, name=name, arguments={}),
                         gemini.delta(0, "arguments_delta", arguments=json.dumps(args)),
                         gemini.stop(0), gemini.completed("requires_action"))


def measure(protocol, width, strategy):
    tools = fixture(width)
    target = tools[-1].name
    mode = "full" if protocol == "gemini" else strategy
    requests, captures = [], []
    plan = []
    if mode == "grouped":
        plan.append(("browse", dict(server=SERVERS[-1], page=3)))
    if mode != "full":
        plan.append(("load_tool", dict(name=target)))
    plan.append((target, dict(query="records")))

    def handle(request):
        requests.append(request.content)
        captures.append(Capture(protocol, log.session_id, log.sequence, json.loads(request.content)))
        return tool_reply(protocol, name, args) if name else response(protocol, False)

    client, prototype = adapter(protocol, handle)
    with client, TemporaryDirectory() as tmp, EventLog(Path(tmp)) as log:
        session = configure(client, prototype, tools, mode)
        original = "Look up the last game record."
        start = dict(provider=protocol, model=session._model, task=original)
        log.append("session.started", **start)
        window = Conversation.start(original)
        sizes = {}
        available = set()
        for turn, (name, args) in enumerate(plan, 1):
            log.append("turn.started", turn=turn, allow_tools=True)
            message = session.prepare(window, allow_tools=True).send(lambda: None, lambda _: None).message
            sizes[name if name != target else "invoke"] = len(requests[-1])
            call, = message.calls
            assert (call.name, call.arguments) == (name, args)
            log.append("model.finished", message=message_record(message), tokens=1)
            added = ()
            if name == "browse":
                page = browse(tools, **call.arguments)
                assert target in page["items"]
                result = ToolResult(call.id, json.dumps(page))
            elif name == "load_tool":
                premature = replace(call, name=target, arguments={"query": "records"})
                assert session.tool_loading.resolve_call(premature, available)[0].is_error
                result, tool = session.tool_loading.resolve_call(call, available)
                assert tool == tools[-1]
                added = (tool,)
            else:
                assert session.tool_loading.resolve_call(call, available) == (None, None)
                result = ToolResult(call.id, "One record.")
            log.append("tool.finished", **result_record(result))
            if added:
                log.append("tool.loaded", turn=turn, definitions=[asdict(tool)])
                available.add(tool.name)
                assert session.tool_loading.resolve_call(call, available)[1] is None
            log.append("turn.finished", turn=turn)
            window = window.append(message).append(ToolMessage((result,), added))

        name = None
        session.prepare(window, allow_tools=True).send(lambda: None, lambda _: None)
        sizes["result"] = len(requests[-1])
        log.append("session.finished", answer="", tokens=len(plan))
        resumed = restore(log.path, start).conversation
        assert {t.name for t in resumed.loaded_tool_definitions()} == available
        fresh = configure(client, prototype, tools, mode)
        fresh.prepare(resumed, allow_tools=True).send(lambda: None, lambda _: None)
        assert requests[-1] == requests[-2]
        events = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
        for left, right in zip(captures, captures[1:]):
            report = compare(left, right, events=events)
            assert report.status == ("identical" if right is captures[-1] else "append_only"), report
        return dict(protocol=protocol, width=width, strategy=strategy, effective=mode,
                    first=len(requests[0]), **sizes, total=sum(sizes.values()))


if __name__ == "__main__":
    for provider in HISTORY:
        for extra in (0, 24):
            for label in MODES:
                print(json.dumps(measure(provider, extra, label)))
