"""Find earlier sessions and rebuild their conversations from the v1 event log.

The rebuilt conversation must equal the one the loop held, so the next
request starts with what was sent before. Each step below mirrors where the
loop changes the conversation.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .cost import CostLedger, SessionCost
from .events import LOG_VERSION, log_in_use
from .messages import (
    AssistantMessage, Conversation, Message, NativeContent, ToolCall, ToolMessage, ToolResult, UserMessage,
)
from .tools import ToolDefinition

# A resumed session must send what the original one sent: the same model,
# protocol, instructions and tool list. Anything else changes the prefix.
MATCHING_FIELDS = ("workdir", "provider", "preset", "model")
PREFIX_FIELDS = ("system", "tools", "final_turn_prompt")


class ResumeError(Exception):
    """A session cannot be resumed; the message says why."""


@dataclass(frozen=True)
class SessionSummary:
    """One earlier session, as shown in the list."""

    path: Path
    session_id: str
    updated: datetime
    title: str
    inputs: int


@dataclass(frozen=True)
class RestoredSession:
    """A conversation rebuilt from a log, with what is needed to keep writing it."""

    path: Path
    session_id: str
    started: dict
    conversation: Conversation | None
    last_turn: int
    tokens: int
    answer: str
    exchanges: tuple[tuple[str, str], ...]
    sequence: int
    read_size: int
    todos: tuple[dict, ...] = ()
    added_roots: tuple[dict, ...] = ()
    # Messages recorded before the first input, such as an added directory.
    pending: tuple[UserMessage, ...] = ()
    cost: SessionCost = SessionCost()


def list_sessions(log_dir: Path, started: dict, *, exclude: str | None = None) -> list[SessionSummary]:
    """Sessions for the same directory, provider and model, newest first.

    Child sessions, sessions without any input and sessions that another
    process holds open are left out.
    """
    sessions = []
    for path in log_dir.glob("*.jsonl") if log_dir.is_dir() else ():
        try:
            records = _records(path.read_bytes())
        except ResumeError:
            continue
        first = records[0]["data"] if records and records[0]["event"] == "session.started" else None
        if first is None or "parent_session_id" in first or records[0]["session_id"] == exclude:
            continue
        if any(first.get(field) != started.get(field) for field in MATCHING_FIELDS):
            continue
        inputs = [record["data"]["text"] for record in records if record["event"] == "user.message"]
        if first.get("task") is not None:
            inputs.insert(0, first["task"])
        if not inputs or log_in_use(path):
            continue
        updated = datetime.fromisoformat(records[-1]["time"]).astimezone()
        sessions.append(SessionSummary(path, records[0]["session_id"], updated, inputs[0], len(inputs)))
    return sorted(sessions, key=lambda session: session.updated, reverse=True)


def find_session(log_dir: Path, started: dict, reference: str, *, exclude: str | None = None) -> SessionSummary:
    """The latest session for `reference="latest"`, or the one whose ID starts with `reference`."""
    sessions = list_sessions(log_dir, started, exclude=exclude)
    if reference == "latest":
        if not sessions:
            raise ResumeError("There is no earlier session for this directory and model.")
        return sessions[0]
    matches = [session for session in sessions if session.session_id.startswith(reference)]
    if len(matches) != 1:
        raise ResumeError(
            f"No earlier session here starts with {reference}." if not matches
            else f"More than one session starts with {reference}; give more characters."
        )
    return matches[0]


def _tools_by_name(tools: object) -> dict[str, dict]:
    """Index known native tool shapes for diagnostics. Resume compares the original lists."""
    definitions = {}
    if not isinstance(tools, list):
        return definitions
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function", tool)  # Chat nests the definition under function.
        if isinstance(function, dict) and isinstance(function.get("name"), str):
            definitions[function["name"]] = tool
    return definitions


def _resume_mismatch(field: str, saved: dict, current: dict) -> str:
    """Describe a rejected prefix without printing instructions, paths or tool schemas."""
    if field == "system":
        component = "system prompt"
        if ("workspace_roots" in saved and "workspace_roots" in current
                and saved["workspace_roots"] != current["workspace_roots"]):
            advice = ("The workspace directory settings also changed. "
                      "Restore the original --add-dir and --load-dir-config options")
        else:
            advice = "Check the original AGENTS.md files, workspace directory options and built-in instructions"
    elif field == "tools":
        old, new = _tools_by_name(saved.get(field)), _tools_by_name(current.get(field))
        changed = {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}
        sources = []
        if "use_skill" in changed:
            sources.append("skill catalog (SKILL.md names and descriptions)")
        if "load_tool" in changed or any(name.startswith("mcp__") for name in changed):
            sources.append("MCP tool catalog (server configuration, availability and --allow-project-mcp)")
        component = "tool list"
        advice = "Restore the original " + (" and ".join(sources) if sources else "tool definitions and their order")
    else:
        component = {"workdir": "working directory", "final_turn_prompt": "final-turn prompt"}.get(field, field)
        advice = f"Restore the original {component}"
    return f"The {component} differs from the saved session. {advice}, or start a new session."


def restore(path: Path, started: dict) -> RestoredSession:
    """Rebuild a session's conversation and check that it can continue with `started`."""
    raw = path.read_bytes()
    records = _records(raw)
    if not records or records[0]["event"] != "session.started":
        raise ResumeError("The log does not begin with session.started.")
    first = records[0]["data"]
    for field in (*MATCHING_FIELDS, *PREFIX_FIELDS):
        if first.get(field) != started.get(field):
            raise ResumeError(_resume_mismatch(field, first, started))

    task = first.get("task")
    conversation = Conversation.start(task) if task is not None else None
    pending: list[Message] = []
    before: tuple[Conversation | None, list[Message]] = (None, [])
    todos: list[dict] = []
    roots: list[dict] = []
    open_input = False
    exchanges: list[list[str]] = [[task, ""]] if task is not None else []
    tokens = 0
    answer = ""
    last_turn = 0
    allow_tools = True
    calls: tuple[ToolCall, ...] = ()
    results: dict[str, ToolResult] = {}
    loaded: tuple[ToolDefinition, ...] = ()
    costs = CostLedger(started=first)
    for record in records[1:]:
        event, data = record["event"], record["data"]
        try:
            recorded_at = datetime.fromisoformat(record["time"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ResumeError(f"Invalid timestamp at sequence {record['sequence']}.") from exc
        costs, _ = costs.advance(event, data, recorded_at)
        if event == "user.message":
            before = (conversation, list(pending))
            text = data["text"]
            if conversation is None:
                conversation = Conversation(text, (*pending, UserMessage(text)))
                pending = []
            else:
                conversation = conversation.append(UserMessage(text))
            exchanges.append([data.get("typed", text), ""])
            open_input = True
        elif event == "workspace.directory_added":
            roots.append(data["root"])
            message = _message(data["message"])
            if conversation is None:
                pending.append(message)
            else:
                conversation = conversation.append(message)
        elif event == "todo.updated":
            todos = data["items"]
        elif event == "turn.started":
            last_turn, allow_tools = data["turn"], data["allow_tools"]
            calls, results, loaded = (), {}, ()
        elif event == "context.compacted" and data.get("trigger") == "user" and data.get("status") != "ok":
            # A /compact that failed after billing; replies count their own compaction.
            tokens += data.get("tokens") or 0
        elif event == "context.compacted" and data.get("status") == "ok":
            if data.get("trigger") == "user":
                tokens += data["tokens"]
            window = data["window"]
            conversation = Conversation(
                conversation.task, tuple(_message(item) for item in window["messages"]),
                _native(window["checkpoint"]), tuple(ToolDefinition(**item) for item in window.get("restored_tools", ())),
            )
        elif event == "model.finished" and data.get("message") is not None:
            if not allow_tools:
                # The loop keeps the last-turn note before the reply it preceded.
                if not isinstance(first.get("final_turn_prompt"), str):
                    raise ResumeError("The log does not record the last-turn note it sent.")
                conversation = conversation.append(UserMessage(first["final_turn_prompt"], kind="final_turn"))
            message = _message(data["message"])
            conversation = conversation.append(message)
            calls = message.calls
        elif event == "tool.finished":
            results[data["call_id"]] = ToolResult(data["call_id"], data["text"], data["is_error"])
        elif event == "tool.loaded":
            loaded = tuple(ToolDefinition(**item) for item in data["definitions"])
        elif event == "turn.finished" and calls:
            if any(call.id not in results for call in calls):
                raise ResumeError("A tool call in the log has no result.")
            conversation = conversation.append(ToolMessage(tuple(results[call.id] for call in calls), loaded))
            calls = ()
        elif event == "reply.finished":
            if data["answer"] is None and data["tokens"] is None:
                # The REPL kept the conversation from before an interrupted message.
                conversation, pending = before
                exchanges.pop()
            else:
                tokens += data["tokens"]
                answer = data["answer"] or answer
                exchanges[-1][1] = data["answer"] or ""
            open_input = False
        elif event == "session.finished" and task is not None:
            tokens, answer = data["tokens"], data["answer"] or ""
            exchanges[-1][1] = answer
    if open_input:
        # The process stopped during this message, so it never joined the conversation.
        conversation, pending = before
        exchanges.pop()
    if conversation is not None:
        _check_pairs(conversation)
    return RestoredSession(
        path, records[0]["session_id"], first, conversation, last_turn, tokens, answer,
        tuple((user, reply) for user, reply in exchanges), records[-1]["sequence"], len(raw),
        tuple(todos), tuple(roots), tuple(pending), costs.cost,
    )


def _records(raw: bytes) -> list[dict]:
    """Complete, consecutive v1 records of one session, or an error saying what is wrong."""
    if raw and not raw.endswith(b"\n"):
        raise ResumeError("The log ends with an incomplete record.")
    try:
        records = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    except (UnicodeDecodeError, ValueError) as exc:
        raise ResumeError("The log contains a record that is not valid JSON.") from exc
    for index, record in enumerate(records, 1):
        if record.get("version") != LOG_VERSION:
            raise ResumeError(f"The log uses format version {record.get('version')}, not {LOG_VERSION}.")
        if record.get("sequence") != index or record.get("session_id") != records[0].get("session_id"):
            raise ResumeError("The log's records are out of order or belong to different sessions.")
    return records


def _message(record: dict) -> Message:
    """Invert `messages.message_record`."""
    role = record["role"]
    if role == "user":
        return UserMessage(record["text"], record["kind"])
    if role == "assistant":
        calls = tuple(ToolCall(call["id"], call["name"], call["arguments"]) for call in record["calls"])
        return AssistantMessage(record["text"], calls, _native(record["native"]))
    if role == "tool":
        return ToolMessage(
            tuple(ToolResult(**result) for result in record["results"]),
            tuple(ToolDefinition(**item) for item in record.get("loaded_tools", ())),
        )
    raise ResumeError(f"The log contains a message with an unknown role: {role}.")


def _native(record: dict | None) -> NativeContent | None:
    return None if record is None else NativeContent(record["protocol"], tuple(record["items"]))


def _check_pairs(conversation: Conversation) -> None:
    """Every call needs a result right after it, or the protocols reject the next request."""
    messages = conversation.messages
    for index, message in enumerate(messages):
        if isinstance(message, AssistantMessage) and message.calls:
            following = messages[index + 1] if index + 1 < len(messages) else None
            ids = [result.call_id for result in following.results] if isinstance(following, ToolMessage) else []
            if ids != [call.id for call in message.calls]:
                raise ResumeError("The log stops in the middle of a tool batch.")
