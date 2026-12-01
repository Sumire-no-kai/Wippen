"""Find earlier sessions and rebuild their conversations from the versioned event log.

The rebuilt conversation must equal the one the loop held, so the next
request starts with what was sent before. Each step below mirrors where the
loop changes the conversation.
"""

import json
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from .attachments import AttachmentStore, ImageBlock, PdfBlock, decode_blocks
from .cost import CostLedger, SessionCost
from .events import LOG_VERSION, block_locations, log_in_use
from .messages import (
    AssistantMessage, Conversation, Message, NativeContent, ToolCall, ToolMessage, ToolResult, UserMessage, replace_tool_media,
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
    version: int = LOG_VERSION
    retry_text: str | None = None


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
        withdrawn = {
            record["data"].get("input_sequence") for record in records
            if record["event"] in {"reply.finished", "session.finished"} and record["data"].get("input_disposition") == "withdrawn"
        }
        inputs = [record["data"]["text"] for record in records if record["event"] == "user.message"
                  and record["sequence"] not in withdrawn]
        if first.get("task") is not None and 1 not in withdrawn:
            inputs.insert(0, first["task"])
        if (not inputs and not withdrawn) or log_in_use(path):
            continue
        updated = datetime.fromisoformat(records[-1]["time"]).astimezone()
        sessions.append(SessionSummary(path, records[0]["session_id"], updated, inputs[0] if inputs else "[Withdrawn input]", len(inputs)))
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
    records = _records(raw, AttachmentStore(path))
    if not records or records[0]["event"] != "session.started":
        raise ResumeError("The log does not begin with session.started.")
    first = records[0]["data"]
    for field in (*MATCHING_FIELDS, *PREFIX_FIELDS):
        if first.get(field) != started.get(field):
            raise ResumeError(_resume_mismatch(field, first, started))

    task = first.get("task")
    conversation = None
    if task is not None:
        conversation = Conversation.start(UserMessage(task, content_blocks=first.get("task_blocks", ())))
    pending: list[Message] = []
    before: tuple[Conversation | None, list[Message]] = (None, [])
    todos: list[dict] = []
    roots: list[dict] = []
    open_input = False
    one_shot_open = task is not None
    withdrawable = 1 if first.get("task_blocks") else None
    media_sequences: dict[str, int] = {}
    recovery = None
    reply_tokens = 0
    retry_text = None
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
        if event in {"model.finished", "subagent.linked", "context.compacted"} and data.get("trigger") != "user":
            reply_tokens += data.get("tokens") or 0
        if event in {"reply.finished", "session.finished"} and "input_disposition" in data:
            expected = "reply.finished" if open_input else "session.finished" if one_shot_open else None
            if (event != expected or data["input_disposition"] != "withdrawn" or data.get("stop_reason") != "input_refused"
                    or withdrawable is None or type(data.get("input_sequence")) is not int
                    or data["input_sequence"] != withdrawable):
                raise ResumeError(f"Invalid input withdrawal at sequence {record['sequence']}.")
            retry_text = conversation.messages[-1].text or None
            conversation, pending = before
            tokens += data["tokens"]
            exchanges.pop()
            withdrawable, open_input, one_shot_open = None, False, False
            recovery = None
            continue
        if event == "session.resumed" and record["version"] == 2 and (open_input or recovery is not None):
            # The new process made its next request from the recovered prefix. Close
            # the abandoned input here as well when replaying a log that kept growing.
            if recovery is not None:
                conversation = recovery
                tokens += reply_tokens
            else:
                conversation, pending = before
                exchanges.pop()
            open_input, recovery, withdrawable = False, None, None
            calls, results, loaded = (), {}, ()
        elif event == "user.message":
            retry_text = None
            withdrawable = record["sequence"] if data.get("content_blocks") else None
            reply_tokens, recovery, media_sequences = 0, None, {}
            before = (conversation, list(pending))
            text = data["text"]
            user = UserMessage(text, content_blocks=data.get("content_blocks", ()))
            if conversation is None:
                conversation = Conversation(text, (*pending, user))
                pending = []
            else:
                conversation = conversation.append(user)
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
            withdrawable, media_sequences = None, {}
            if not allow_tools:
                # The loop keeps the last-turn note before the reply it preceded.
                if not isinstance(first.get("final_turn_prompt"), str):
                    raise ResumeError("The log does not record the last-turn note it sent.")
                conversation = conversation.append(UserMessage(first["final_turn_prompt"], kind="final_turn"))
            message = _message(data["message"])
            conversation = conversation.append(message)
            calls = message.calls
        elif event == "tool.finished":
            withdrawable = None
            if data.get("content_blocks"):
                media_sequences[data["call_id"]] = record["sequence"]
            results[data["call_id"]] = ToolResult(data["call_id"], data["text"], data["is_error"], data.get("content_blocks", ()))
        elif event == "tool.loaded":
            loaded = tuple(ToolDefinition(**item) for item in data["definitions"])
        elif event == "turn.finished" and calls:
            if any(call.id not in results for call in calls):
                raise ResumeError("A tool call in the log has no result.")
            conversation = conversation.append(ToolMessage(tuple(results[call.id] for call in calls), loaded))
            calls = ()
            if recovery is not None:
                recovery = conversation
        elif event == "tool.result_replaced":
            item = data.get("result")
            call_id = item.get("call_id") if isinstance(item, dict) else None
            batch = conversation.messages[-1] if conversation is not None else None
            if (not isinstance(batch, ToolMessage) or not isinstance(call_id, str) or call_id not in media_sequences
                    or item.get("is_error") is not True or type(data.get("tool_sequence")) is not int
                    or data.get("tool_sequence") != media_sequences[call_id] or data.get("turn") != last_turn):
                raise ResumeError(f"Invalid tool result replacement at sequence {record['sequence']}.")
            try:
                normalized = ToolResult(call_id, item["text"], item["is_error"], item.get("content_blocks", ()))
            except (KeyError, TypeError, ValueError) as exc:
                raise ResumeError(f"Invalid tool result at sequence {record['sequence']}.") from exc
            original = next((result for result in batch.results if result.call_id == call_id), None)
            if original is None or not any(
                replace_tool_media(original, index) == normalized
                for index, part in enumerate(original.content_blocks) if isinstance(part, (ImageBlock, PdfBlock))
            ):
                raise ResumeError(f"Replacement differs from the tool fallback at sequence {record['sequence']}.")
            replaced = tuple(normalized if result.call_id == call_id else result for result in batch.results)
            conversation = replace(conversation, messages=(*conversation.messages[:-1], replace(batch, results=replaced)))
            # Other parts of this unaccepted batch can still be individually refused.
            # A following crash may discard a partial answer, but paired calls and their
            # durable replacement must survive so they never need to execute again.
            recovery = conversation
        elif event == "reply.finished":
            withdrawable = None
            if data["answer"] is None and data["tokens"] is None:
                # The REPL kept the conversation from before an interrupted message.
                if recovery is None:
                    conversation, pending = before
                    exchanges.pop()
                else:
                    conversation = recovery
                    tokens += reply_tokens
            else:
                tokens += data["tokens"]
                answer = data["answer"] or answer
                exchanges[-1][1] = data["answer"] or ""
            open_input, recovery = False, None
        elif event == "session.finished" and one_shot_open:
            one_shot_open, withdrawable, recovery = False, None, None
            tokens, answer = data["tokens"], data["answer"] or ""
            exchanges[-1][1] = answer
    if recovery is not None:
        conversation = recovery
        tokens += reply_tokens
    elif open_input:
        # The process stopped during this message, so it never joined the conversation.
        conversation, pending = before
        exchanges.pop()
    if conversation is not None:
        _check_pairs(conversation)
    return RestoredSession(
        path, records[0]["session_id"], first, conversation, last_turn, tokens, answer,
        tuple((user, reply) for user, reply in exchanges), records[-1]["sequence"], len(raw),
        tuple(todos), tuple(roots), tuple(pending), cost=costs.cost, version=records[-1]["version"], retry_text=retry_text,
    )


def _records(raw: bytes, store: AttachmentStore | None = None) -> list[dict]:
    """Read one version progression and validate references before applying any recovery policy."""
    if raw and not raw.endswith(b"\n"):
        raise ResumeError("The log ends with an incomplete record.")
    try:
        records = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
    except (UnicodeDecodeError, ValueError) as exc:
        raise ResumeError("The log contains a record that is not valid JSON.") from exc
    version = LOG_VERSION
    for index, record in enumerate(records, 1):
        try:
            data = record["data"]
            if record["event"] in {"reply.finished", "session.finished"} and "input_disposition" in data:
                sequence = data.get("input_sequence")
                if (data["input_disposition"] != "withdrawn" or type(sequence) is not int
                        or not 1 <= sequence < index or type(data.get("tokens")) is not int or data["tokens"] < 0):
                    raise ValueError("Invalid input withdrawal.")
            locations = tuple(block_locations(record["event"], data))
            if locations:
                version = 2
            if type(record["version"]) is not int or record["version"] != version:
                raise ValueError("Unexpected log version for this record.")
            if store is not None:
                if version == 2 and record["session_id"] != store.log_path.stem:
                    raise ValueError("The media archive does not match the logged session ID.")
                for owner, field, projection in locations:
                    owner[field] = decode_blocks(owner[field], owner[projection], store)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise ResumeError(f"Invalid record at sequence {index}: {exc}") from exc
        if record.get("sequence") != index or record.get("session_id") != records[0].get("session_id"):
            raise ResumeError("The log's records are out of order or belong to different sessions.")
    return records


def _message(record: dict) -> Message:
    """Invert `messages.message_record`."""
    role = record["role"]
    if role == "user":
        return UserMessage(record["text"], record["kind"], record.get("content_blocks", ()))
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
