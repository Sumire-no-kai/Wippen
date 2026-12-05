"""Find earlier sessions and rebuild their conversations from the versioned event log.

The rebuilt conversation must equal the one the loop held, so the next
request starts with what was sent before. Each step below mirrors where the
loop changes the conversation.
"""

import json
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from types import NoneType

from .attachments import AttachmentStore, ImageBlock, PdfBlock, decode_blocks
from .context import ContextMeter
from .cost import CostLedger, PriceCall, SessionCost
from .events import EventLog, LOG_VERSION, block_locations, event_log_version, log_in_use
from .messages import (
    AssistantMessage, Conversation, Message, NativeContent, ToolCall, ToolMessage, ToolResult, UserMessage, replace_tool_media,
)
from .tool_registry import ToolDefinition

# The request prefix is replayed from the log. Only the session identity
# has to match the command opening it.
MATCHING_FIELDS = ("workdir", "provider", "preset", "model")


class ResumeError(Exception):
    """A session cannot be resumed; the message says why."""


class SessionNotFound(ResumeError):
    """The explicit session ID has no selectable match."""


@dataclass(frozen=True)
class SessionSummary:
    """One earlier session, as shown in the list."""

    path: Path
    session_id: str
    updated: datetime
    title: str
    inputs: int
    workdir: str | None = None
    name: str | None = None
    git_branch: str | None = None
    cost: SessionCost = SessionCost()
    # The last process wrote no session.finished: it crashed or was killed.
    interrupted: bool = False
    # Why this session cannot continue with the current settings, or None.
    unavailable: str | None = None

    @property
    def label(self) -> str:
        """The name the user gave, otherwise the first line of the first message."""
        if self.name:
            return self.name
        lines = self.title.strip().splitlines()
        return lines[0] if lines else "(empty)"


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
    interrupted_batch: tuple[ToolResult, ...] | None = None
    workspace_instructions: str | None = None
    deferred_tools: tuple[ToolDefinition, ...] | None = None
    context_meter: ContextMeter = field(default_factory=ContextMeter)
    retained_tool_turn: int | None = None

    def record_recovery(self, log: EventLog) -> bool:
        """Commit the same interruption decision for startup and an in-process cancel."""
        if self.interrupted_batch is not None:
            log.append("tool.batch_recovered", turn=self.last_turn, results=[asdict(item) for item in self.interrupted_batch])
        elif self.retained_tool_turn is not None:
            log.append("input.tool_progress_retained", turn=self.retained_tool_turn)
        else:
            return False
        return True


def list_sessions(
    log_dir: Path, started: dict | None, *, exclude: str | None = None, other_routes: bool = False,
) -> list[SessionSummary]:
    """Sessions for the same directory, provider and model, newest first.

    Child sessions, sessions without any input and sessions that another
    process holds open are left out. With `other_routes`, sessions in the same
    directory that need another provider, preset or model are included too,
    with the reason in `unavailable`, so a picker can explain why they cannot
    be chosen instead of hiding them.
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
        unavailable = None
        if started is not None:
            differing = [field for field in MATCHING_FIELDS if first.get(field) != started.get(field)]
            if differing and (not other_routes or "workdir" in differing):
                continue
            if differing:
                route = "/".join(str(first[field]) for field in ("provider", "preset", "model") if first.get(field))
                unavailable = f"started with {route}"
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
        sessions.append(_summary(path, records, inputs, unavailable))
    return sorted(sessions, key=lambda session: session.updated, reverse=True)


def _summary(path: Path, records: list[dict], inputs: list[str], unavailable: str | None) -> SessionSummary:
    """Read what a picker row shows from the records alone, without replaying the conversation."""
    name = branch = None
    process_open = False
    costs = CostLedger()
    updated = records[0]["time"]
    for record in records:
        event, data = record["event"], record["data"]
        if event == "session.renamed":
            # A rename is metadata. It does not make the session newer in the list.
            if isinstance(data.get("name"), str) and data["name"]:
                name = data["name"]
            continue
        updated = record["time"]
        if event in ("session.started", "session.resumed"):
            process_open = True
            branch = data.get("git_branch")
        elif event == "session.finished":
            process_open = False
        # Recorded charges only: a listing does not price older calls again.
        costs, _ = costs.advance(event, data, record["time"])
    return SessionSummary(
        path, records[0]["session_id"], updated.astimezone(), inputs[0] if inputs else "[Withdrawn input]",
        len(inputs), records[0]["data"].get("workdir"), name=name, git_branch=branch if isinstance(branch, str) else None,
        cost=costs.cost, interrupted=process_open, unavailable=unavailable,
    )


def find_session(
    log_dir: Path, started: dict | None, reference: str, *, exclude: str | None = None,
    preferred_workdir: Path | None = None,
) -> SessionSummary:
    """The latest session for `reference="latest"`, or the one whose ID starts with `reference`."""
    sessions = list_sessions(log_dir, started, exclude=exclude)
    if reference == "latest":
        if not sessions:
            raise ResumeError("There is no earlier session for this directory and model.")
        return sessions[0]
    matches = [session for session in sessions if session.session_id.startswith(reference)]
    if not matches:
        raise SessionNotFound(f"No earlier session here starts with {reference}.")
    if len(matches) > 1 and preferred_workdir is not None:
        local = [match for match in matches if match.workdir == str(preferred_workdir)]
        if len(local) == 1:
            return local[0]
    if len(matches) != 1:
        raise ResumeError(f"More than one session starts with {reference}; give more characters.")
    return matches[0]


def session_start(path: Path) -> dict:
    """Return validated start metadata for choosing a startup workspace."""
    with path.open("rb") as stream:
        records = _records(stream.readline())
    if not records or records[0]["event"] != "session.started":
        raise ResumeError("The log does not begin with session.started.")
    data = records[0]["data"]
    _field(data, "workdir", str)
    _field(data, "provider", str)
    _field(data, "preset", str, NoneType, default=None)
    _field(data, "model", str)
    if not Path(data["workdir"]).is_absolute() or "\x00" in data["workdir"]:
        raise ResumeError("The saved working directory is invalid.")
    return data


def _interrupted_results(
    calls: tuple[ToolCall, ...], results: dict[str, ToolResult], started_calls: set[str],
) -> tuple[ToolResult, ...]:
    """Pair missing results without executing or claiming success for a call."""
    return tuple(ToolResult(
        call.id,
        "Interrupted: this call may or may not have run. Check before repeating it."
        if call.id in started_calls else "Interrupted: no result was recorded for this call.",
        True,
    ) for call in calls if call.id not in results)


def restore(path: Path, started: dict, *, price: PriceCall | None = None) -> RestoredSession:
    """Rebuild a session's conversation and check that it can continue with `started`."""
    raw = path.read_bytes()
    records = _records(raw, AttachmentStore(path))
    if not records or records[0]["event"] != "session.started":
        raise ResumeError("The log does not begin with session.started.")
    first = records[0]["data"]
    if "workspace_roots" in first:
        try:
            for root in _field(first, "workspace_roots", list):
                _workspace_root(root)
        except ResumeError as exc:
            raise ResumeError(f"Cannot resume at record 1: {exc}") from exc
    for field in MATCHING_FIELDS:
        if first.get(field) != started.get(field):
            name = "working directory" if field == "workdir" else field
            raise ResumeError(f"The {name} differs from the saved session. Restore it or start a new session.")
    try:
        instructions = _field(first, "workspace_instructions", str, NoneType, default=None)
        deferred_tools = tuple(_definition(item) for item in _field(first, "deferred_tools", list)) if "deferred_tools" in first else None
        for key, types in (
            ("system", (str,)), ("final_turn_prompt", (str,)), ("tools", (list,)),
            ("request_options", (dict,)), ("clear_old_at", (int, NoneType)), ("prompt_cache", (bool,)),
        ):
            if key in first or key in started and key in {"system", "tools", "final_turn_prompt"}:
                _field(first, key, *types)
        options = first.get("request_options", {})
        for key, types in (
            ("max_tokens", (int,)), ("max_output_tokens", (int,)), ("stream_options", (dict,)),
            ("reasoning", (dict,)), ("include", (list,)),
        ):
            if key in options:
                value = _field(options, key, *types)
                if key.startswith("max_") and value < 1:
                    raise ResumeError(f"Invalid output reservation '{key}'.")
        recorded_origin = _field(first, "configuration", dict, default={}).get("endpoint_origin")
        if recorded_origin is not None and recorded_origin != started.get("configuration", {}).get("endpoint_origin"):
            raise ResumeError("The API origin differs from the saved session. Restore it or start a new session.")
    except ResumeError as exc:
        raise ResumeError(f"Cannot resume at record 1: {exc}") from exc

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
    withdrawable = 1 if task is not None else None
    withdrawable_media = bool(first.get("task_blocks"))
    media_sequences: dict[str, int] = {}
    recovery = None
    completed_tool_turn = None
    # Historical logs keep the media correction and later finished tools,
    # but do not advance this boundary for a compaction or a final reply.
    legacy_recovery = None
    reply_tokens = 0
    retry_text = None
    exchanges: list[list[str]] = [[task, ""]] if task is not None else []
    tokens = 0
    answer = ""
    last_turn = 0
    allow_tools = True
    calls: tuple[ToolCall, ...] = ()
    results: dict[str, ToolResult] = {}
    started_calls: set[str] = set()
    loaded: tuple[ToolDefinition, ...] = ()
    costs = CostLedger(started=first, price=price)
    meter = ContextMeter()
    for record in records[1:]:
        event, data = record["event"], record["data"]
        try:
            costs, _ = costs.advance(event, data, record["time"])
            if event in {"model.finished", "subagent.linked", "context.compacted"} and data.get("trigger") != "user":
                reply_tokens += _field(data, "tokens", int, NoneType, default=None) or 0
            if event in {"reply.finished", "session.finished"} and "input_disposition" in data:
                expected = "reply.finished" if open_input else "session.finished" if one_shot_open else None
                if (event != expected or data["input_disposition"] != "withdrawn"
                        or data.get("stop_reason") not in {"input_refused", "context_limit"}
                        or data.get("stop_reason") == "input_refused" and not withdrawable_media
                        or withdrawable is None or data.get("input_sequence") != withdrawable or conversation is None):
                    raise ResumeError("Invalid input withdrawal.")
                retry_text = conversation.messages[-1].text or None
                conversation, pending = before
                tokens += _field(data, "tokens", int)
                exchanges.pop()
                withdrawable, open_input, one_shot_open = None, False, False
                recovery = legacy_recovery = None
                continue
            if event == "session.resumed" and (open_input or legacy_recovery is not None):
                # The first resume applied the end-of-log recovery below. Replay
                # that same boundary before consuming records from the new process.
                # Billed usage counts even when the input is rolled back, so
                # tokens and cost cover the same calls in every log version.
                tokens += reply_tokens
                if legacy_recovery is not None:
                    conversation = legacy_recovery
                else:
                    conversation, pending = before
                    exchanges.pop()
                open_input, recovery, withdrawable = False, None, None
                legacy_recovery = None
                calls, results, loaded = (), {}, ()
            elif event == "user.message":
                retry_text = None
                withdrawable = record["sequence"]
                withdrawable_media = bool(data.get("content_blocks"))
                reply_tokens, recovery, media_sequences = 0, None, {}
                completed_tool_turn, legacy_recovery = None, None
                before = (conversation, list(pending))
                text = data["text"]
                user = UserMessage(text, content_blocks=data.get("content_blocks", ()))
                if conversation is None:
                    conversation = Conversation(text, (*pending, user))
                    pending = []
                else:
                    conversation = conversation.append(user)
                exchanges.append([_field(data, "typed", str, default=text), ""])
                open_input = True
            elif event in {"workspace.directory_added", "workspace.instructions_updated"}:
                if event == "workspace.directory_added":
                    roots.append(_workspace_root(_field(data, "root", dict)))
                    message = _message(_field(data, "message", dict))
                else:
                    instructions = _field(data, "instructions", str)
                    message = instructions_message(instructions)
                if not isinstance(message, UserMessage):
                    raise ResumeError("Expected a user message for the added directory.")
                if conversation is None:
                    pending.append(message)
                else:
                    conversation = conversation.append(message)
            elif event == "todo.updated":
                todos = [_todo(item) for item in _field(data, "items", list)]
            elif event == "turn.started":
                last_turn, allow_tools = _field(data, "turn", int), _field(data, "allow_tools", bool)
                calls, results, loaded = (), {}, ()
                started_calls.clear()
            elif event == "context.compacted":
                if _field(data, "status", str) != "ok":
                    # A /compact that failed after billing; replies count their own compaction.
                    if data.get("trigger") == "user":
                        tokens += _field(data, "tokens", int, NoneType, default=None) or 0
                    continue
                if conversation is None:
                    raise ResumeError("A compacted window has no preceding input.")
                if data.get("trigger") == "user":
                    tokens += _field(data, "tokens", int)
                window = _field(data, "window", dict)
                conversation = Conversation(
                    conversation.task, tuple(_message(item) for item in _field(window, "messages", list)),
                    _native(_field(window, "checkpoint", dict, NoneType)),
                    tuple(_definition(item) for item in _field(window, "restored_tools", list, default=[])),
                )
                meter.compacted(conversation, _field(data, "input_tokens_after", int, NoneType, default=None))
                if recovery is not None:
                    recovery = conversation
            elif event == "model.finished":
                saved_message = _field(data, "message", dict, NoneType)
                if saved_message is None:
                    continue  # An incomplete model stream has no reply to append.
                withdrawable, media_sequences = None, {}
                if conversation is None:
                    raise ResumeError("A model reply has no preceding input.")
                meter.observe(conversation, _field(data, "input_tokens", int, NoneType, default=None))
                if not allow_tools:
                    # The loop keeps the last-turn note before the reply it preceded.
                    if not isinstance(first.get("final_turn_prompt"), str):
                        raise ResumeError("The log does not record the last-turn note it sent.")
                    conversation = conversation.append(UserMessage(first["final_turn_prompt"], kind="final_turn"))
                message = _message(saved_message)
                if not isinstance(message, AssistantMessage):
                    raise ResumeError("Expected an assistant message for a model reply.")
                conversation = conversation.append(message)
                calls = message.calls
            elif event == "tool.started":
                started_calls.add(_field(data, "call_id", str))
            elif event == "tool.finished":
                withdrawable = None
                result = ToolResult(
                    _field(data, "call_id", str), _field(data, "text", str), _field(data, "is_error", bool),
                    data.get("content_blocks", ()),
                )
                if data.get("content_blocks"):
                    media_sequences[result.call_id] = record["sequence"]
                results[result.call_id] = result
            elif event == "tool.loaded":
                loaded = tuple(_definition(item) for item in _field(data, "definitions", list))
            elif event == "tool.batch_recovered":
                recovered = tuple(
                    ToolResult(_field(item, "call_id", str), _field(item, "text", str), _field(item, "is_error", bool))
                    for item in _field(data, "results", list)
                )
                missing_ids = tuple(call.id for call in calls if call.id not in results)
                if (conversation is None or not calls or not (open_input or one_shot_open)
                        or _field(data, "turn", int) != last_turn
                        or tuple(item.call_id for item in recovered) != missing_ids):
                    raise ResumeError("Invalid interrupted tool batch.")
                results.update((item.call_id, item) for item in recovered)
                conversation = conversation.append(ToolMessage(tuple(results[call.id] for call in calls), loaded))
                tokens += reply_tokens
                open_input, one_shot_open, recovery, withdrawable = False, False, None, None
                legacy_recovery = None
                calls, results, loaded = (), {}, ()
            elif event == "turn.finished" and calls:
                if conversation is None or any(call.id not in results for call in calls):
                    raise ResumeError("A tool call in the log has no result.")
                conversation = conversation.append(ToolMessage(tuple(results[call.id] for call in calls), loaded))
                calls = ()
                recovery, completed_tool_turn = conversation, last_turn
                if legacy_recovery is not None:
                    legacy_recovery = conversation
            elif event == "tool.result_replaced":
                item = _field(data, "result", dict)
                call_id = _field(item, "call_id", str)
                batch = conversation.messages[-1] if conversation is not None else None
                if (not isinstance(batch, ToolMessage) or call_id not in media_sequences
                        or item.get("is_error") is not True or data.get("tool_sequence") != media_sequences[call_id]
                        or data.get("turn") != last_turn):
                    raise ResumeError("Invalid tool result replacement.")
                normalized = ToolResult(call_id, _field(item, "text", str), True, item.get("content_blocks", ()))
                original = next((result for result in batch.results if result.call_id == call_id), None)
                if original is None or not any(
                    replace_tool_media(original, index) == normalized
                    for index, part in enumerate(original.content_blocks) if isinstance(part, (ImageBlock, PdfBlock))
                ):
                    raise ResumeError("Replacement differs from the tool fallback.")
                replaced = tuple(normalized if result.call_id == call_id else result for result in batch.results)
                conversation = replace(conversation, messages=(*conversation.messages[:-1], replace(batch, results=replaced)))
                # Other parts of this unaccepted batch can still be individually refused.
                # A following crash may discard a partial answer, but paired calls and their
                # durable replacement must survive so they never need to execute again.
                recovery = conversation
                legacy_recovery = conversation
            elif event == "input.tool_progress_retained":
                if (not open_input or recovery is None or _field(data, "turn", int) != completed_tool_turn
                        or calls):
                    raise ResumeError("No matching completed tool batch to retain.")
                conversation = recovery
                tokens += reply_tokens
                open_input, recovery, withdrawable = False, None, None
                legacy_recovery = None
                calls, results, loaded = (), {}, ()
            elif event == "reply.finished":
                withdrawable = None
                if not exchanges:
                    raise ResumeError("A reply has no preceding input.")
                reply = _field(data, "answer", str, NoneType)
                spent = _field(data, "tokens", int, NoneType)
                if reply is None and spent is None:
                    # The REPL kept the conversation from before an interrupted message.
                    tokens += reply_tokens
                    if legacy_recovery is None:
                        conversation, pending = before
                        exchanges.pop()
                    else:
                        conversation = legacy_recovery
                else:
                    if spent is None:
                        raise ResumeError("Missing token count for the reply.")
                    tokens += spent
                    answer = reply or answer
                    exchanges[-1][1] = reply or ""
                open_input, recovery, legacy_recovery = False, None, None
            elif event == "session.finished" and one_shot_open:
                if not exchanges:
                    raise ResumeError("A session summary has no preceding input.")
                one_shot_open, withdrawable, recovery = False, None, None
                legacy_recovery = None
                tokens, answer = _field(data, "tokens", int), _field(data, "answer", str, NoneType) or ""
                exchanges[-1][1] = answer
        except ResumeError as exc:
            raise ResumeError(f"Cannot resume at record {record['sequence']}: {exc}") from exc
    interrupted_batch = None
    retained_tool_turn = None
    if calls and conversation is not None and (open_input or one_shot_open):
        interrupted_batch = _interrupted_results(calls, results, started_calls)
        results.update((item.call_id, item) for item in interrupted_batch)
        conversation = conversation.append(ToolMessage(tuple(results[call.id] for call in calls), loaded))
        tokens += reply_tokens
    elif open_input:
        tokens += reply_tokens
        if recovery is not None:
            conversation = recovery
            if recovery is not legacy_recovery:
                retained_tool_turn = completed_tool_turn
        else:
            conversation, pending = before
            exchanges.pop()
    elif legacy_recovery is not None and one_shot_open:
        conversation = legacy_recovery
        tokens += reply_tokens
    if conversation is not None:
        _check_pairs(conversation)
    return RestoredSession(
        path, records[0]["session_id"], first, conversation, last_turn, tokens, answer,
        tuple((user, reply) for user, reply in exchanges), records[-1]["sequence"], len(raw),
        tuple(todos), tuple(roots), tuple(pending), cost=costs.cost, version=records[-1]["version"], retry_text=retry_text,
        interrupted_batch=interrupted_batch, workspace_instructions=instructions, deferred_tools=deferred_tools,
        context_meter=meter,
        retained_tool_turn=retained_tool_turn,
    )


def instructions_message(instructions: str) -> UserMessage:
    """Append changed workspace instructions without invalidating the saved request prefix."""
    return UserMessage("Workspace instructions (AGENTS.md) have changed. Use these instructions going forward.\n\n"
                       + (instructions or "The workspace has no AGENTS.md instructions."))


def _records(raw: bytes, store: AttachmentStore | None = None) -> list[dict]:
    """Read one version progression and validate references before applying any recovery policy."""
    if raw and not raw.endswith(b"\n"):
        sequence = raw.count(b"\n") + 1
        raise ResumeError(f"The log ends with an incomplete record {sequence}.")
    records = []
    # A log only promotes at a record which requires a newer reader.
    version = LOG_VERSION
    for index, line in enumerate(raw.splitlines(), 1):
        try:
            record = json.loads(line.decode("utf-8"))
        except ValueError as exc:
            raise ResumeError(f"Cannot decode record {index}: invalid JSON.") from exc
        if not isinstance(record, dict):
            raise ResumeError(f"Cannot decode record {index}: expected a JSON object.")
        if (type(record.get("sequence")) is not int or record["sequence"] != index
                or not isinstance(record.get("session_id"), str)
                or (records and record["session_id"] != records[0]["session_id"])):
            raise ResumeError(f"The log is out of order or belongs to a different session at record {index}.")
        data = record.get("data")
        if not isinstance(data, dict) or not isinstance(record.get("event"), str):
            raise ResumeError(f"Cannot decode record {index}: invalid event or data.")
        if record["event"] in {"reply.finished", "session.finished"} and "input_disposition" in data:
            sequence = data.get("input_sequence")
            if (data["input_disposition"] != "withdrawn" or type(sequence) is not int
                    or not 1 <= sequence < index or type(data.get("tokens")) is not int or data["tokens"] < 0):
                raise ResumeError(f"Cannot decode record {index}: invalid input withdrawal.")
        try:
            locations = tuple(block_locations(record["event"], data))
        except (KeyError, TypeError, ValueError) as exc:
            raise ResumeError(f"Cannot decode record {index}: {exc}") from exc
        version = event_log_version(version, record["event"], bool(locations))
        recorded = record.get("version")
        if type(recorded) is not int or recorded != version:
            label = f" {recorded}" if type(recorded) is int else ""
            raise ResumeError(f"The log uses an unexpected format version{label} at record {index}.")
        if store is not None:
            try:
                if locations and record["session_id"] != store.log_path.stem:
                    raise ValueError("The media archive does not match the logged session ID.")
                for owner, field, projection in locations:
                    owner[field] = decode_blocks(owner[field], owner[projection], store)
            except (KeyError, TypeError, ValueError, OSError) as exc:
                raise ResumeError(f"Cannot decode record {index}: {exc}") from exc
        # Listing sessions reads these fields before the selected log is replayed.
        if record["event"] == "user.message" and not isinstance(data.get("text"), str):
            raise ResumeError(f"Cannot decode record {index}: missing or invalid user message text.")
        if record["event"] == "session.started" and data.get("task") is not None and not isinstance(data["task"], str):
            raise ResumeError(f"Cannot decode record {index}: invalid session task.")
        try:
            timestamp = datetime.fromisoformat(record["time"])
            timestamp.astimezone()  # The picker must also be able to display it in local time.
            record["time"] = timestamp
        except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
            raise ResumeError(f"Cannot decode record {index}: invalid timestamp.") from exc
        records.append(record)
    return records


_MISSING = object()


def _field(record: object, key: str, *types: type, default=_MISSING):
    """Decode fields consumed by replay. Unknown keys and opaque payloads stay untouched."""
    if not isinstance(record, dict):
        raise ResumeError("Expected a JSON object.")
    value = record.get(key, default)
    # Exact JSON types keep true and false out of integer fields.
    if value is _MISSING or (types and type(value) not in types):
        raise ResumeError(f"Missing or invalid field '{key}'.")
    return value


def _workspace_root(record: dict) -> dict:
    path = _field(record, "path", str)
    if not Path(path).is_absolute() or "\x00" in path:
        raise ResumeError("Invalid workspace directory path.")
    return {"path": path, "load_config": _field(record, "load_config", bool),
            "read_only": _field(record, "read_only", bool)}


def _todo(record: object) -> dict:
    text = _field(record, "text", str)
    status = _field(record, "status", str)
    if not text or status not in ("pending", "in_progress", "completed"):
        raise ResumeError("Invalid todo item.")
    return {"text": text, "status": status}


def _definition(record: object) -> ToolDefinition:
    return ToolDefinition(
        _field(record, "name", str), _field(record, "description", str), _field(record, "parameters", dict),
        source=_field(record, "source", str, default="builtin"), read_only=_field(record, "read_only", bool, default=True),
    )


def _message(record: object) -> Message:
    """Invert the known fields of messages.message_record."""
    role = _field(record, "role", str)
    if role == "user":
        return UserMessage(_field(record, "text", str), _field(record, "kind", str), record.get("content_blocks", ()))
    if role == "assistant":
        calls = tuple(
            ToolCall(_field(call, "id", str), _field(call, "name", str), _field(call, "arguments"))
            for call in _field(record, "calls", list)
        )
        return AssistantMessage(_field(record, "text", str), calls, _native(_field(record, "native", dict, NoneType)))
    if role == "tool":
        return ToolMessage(
            tuple(
                ToolResult(
                    _field(item, "call_id", str), _field(item, "text", str), _field(item, "is_error", bool, default=False),
                    item.get("content_blocks", ()),
                )
                for item in _field(record, "results", list)
            ),
            tuple(_definition(item) for item in _field(record, "loaded_tools", list, default=[])),
        )
    raise ResumeError(f"The log contains a message with an unknown role: {role!r}.")


def _native(record: dict | None) -> NativeContent | None:
    if record is None:
        return None
    items = _field(record, "items", list)
    if not all(isinstance(item, dict) for item in items):
        raise ResumeError("Invalid native replay items.")
    return NativeContent(_field(record, "protocol", str), tuple(items))


def _check_pairs(conversation: Conversation) -> None:
    """Every call needs a result right after it, or the protocols reject the next request."""
    messages = conversation.messages
    for index, message in enumerate(messages):
        if isinstance(message, AssistantMessage) and message.calls:
            following = messages[index + 1] if index + 1 < len(messages) else None
            ids = [result.call_id for result in following.results] if isinstance(following, ToolMessage) else []
            if ids != [call.id for call in message.calls]:
                raise ResumeError("The log stops in the middle of a tool batch.")
