"""Find earlier sessions and rebuild their conversations from the versioned event log.

The rebuilt conversation must equal the one the loop held, so the next
request starts with what was sent before. Each step below mirrors where the
loop changes the conversation.
"""

import json
import os
import re
from copy import copy
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from itertools import islice
from pathlib import Path
from types import NoneType
from typing import BinaryIO

from .attachments import AttachmentStore, ImageBlock, PdfBlock, decode_blocks
from .context import ContextMeter
from .cost import CostLedger, PriceCall, SessionCost, TaskBaseline
from .rule_items import Item, RuleError, chat_items
from .input_draft import InputDraft, input_draft
from .media_submission import pending_tool_batch, replace_batch_result
from .inbox import Instructions, Receipts, decode, rendered, starts_task
from .events import UNTRUSTED_SOURCES, EventLog, LOG_VERSION, TornLogTail, block_locations, event_log_version, log_in_use
from .session_visibility import deletion_marker, is_archived, is_hidden
from .file_versions import UNREAD_VERSION, FileVersion, earlier_file_versions
from .messages import (
    AssistantMessage, Conversation, Message, NativeContent, ToolCall, ToolMessage, ToolResult, UserMessage, replace_tool_media,
    valid_text,
)
from .output_masking import OutputMask, apply_masks
from .saved_outputs import SavedOutput
from .tool_registry import MCP_TOOL_PREFIX, ToolDefinition, call_identity

# The request prefix is replayed from the log. Only the session identity
# has to match the command opening it.
MATCHING_FIELDS = ("workdir", "provider", "preset", "model")


class ResumeError(Exception):
    """A session cannot be resumed; the message says why."""


@dataclass
class HistoryTrust:
    """Apply explicit markers and infer provenance for older tool records."""

    untrusted: bool = False
    marked: bool = False
    external_calls: set[str] = field(default_factory=set)
    refused_calls: set[str] = field(default_factory=set)

    def advance(self, event: str, data: dict) -> None:
        call_id = data.get("call_id") if isinstance(data, dict) else None
        if event == "security.context_marked":
            _field(data, "call_id", str)
            if self.marked or _field(data, "source", str) not in UNTRUSTED_SOURCES:
                raise ResumeError("Invalid security context marker.")
            self.untrusted = self.marked = True
        elif isinstance(call_id, str):
            # A field an older writer left out only means nothing is
            # inferred. Replay validates tool.finished itself below.
            if event == "tool.started" and str(data.get("name")).startswith(MCP_TOOL_PREFIX):
                self.external_calls.add(call_id)
            elif event == "network.connection" and data.get("outcome") == "allowed":
                self.external_calls.add(call_id)
            elif event == "tool.approval" and data.get("approved") is False:
                self.refused_calls.add(call_id)
            elif event == "tool.finished" and data.get("status") == "completed":
                self.untrusted = self.untrusted or call_id in self.external_calls - self.refused_calls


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
    forked_from: str | None = None
    name: str | None = None
    git_branch: str | None = None
    cost: SessionCost = SessionCost()
    # The last process wrote no session.finished: it crashed or was killed.
    interrupted: bool = False
    # Why this session cannot continue with the current settings, or None.
    unavailable: str | None = None
    selected_state: os.stat_result | None = field(default=None, repr=False, compare=False)

    def still_selectable(self) -> bool:
        """Reuse an explicit startup selection only while its log is unchanged."""
        previous = self.selected_state
        if previous is None:
            return False
        try:
            # Compare two open handles. On Windows a path stat and fstat
            # can report different file identities for the same log.
            with self.path.open("rb") as stream:
                current = os.fstat(stream.fileno())
            return (os.path.samestat(previous, current) and current.st_size == previous.st_size
                    and current.st_mtime_ns == previous.st_mtime_ns and current.st_ctime_ns == previous.st_ctime_ns
                    and not is_hidden(self.path, self.session_id) and not log_in_use(self.path))
        except OSError:
            return False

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
    draft: InputDraft | None = None
    interrupted_batch: tuple[ToolResult, ...] | None = None
    workspace_instructions: str | None = None
    rules: dict | None = None
    chat_rules: tuple[Item, ...] = ()
    deferred_tools: tuple[ToolDefinition, ...] | None = None
    context_meter: ContextMeter = field(default_factory=ContextMeter)
    retained_tool_turn: int | None = None
    file_versions: dict[str, str | None] = field(default_factory=dict)
    untrusted: bool = False
    torn_tail: TornLogTail | None = None
    # Calls whose outcome is unknown, by call_identity. Not part of the window.
    unknown_outcomes: frozenset[tuple[str, str]] = frozenset()

    receipts: Receipts = field(default_factory=Receipts)
    finished_reason: str | None = None
    task_baseline: TaskBaseline = TaskBaseline()
    # An input was still open at the end of the log: the process stopped during a run.
    interrupted: bool = False

    def record_recovery(self, log: EventLog) -> bool:
        """Commit the same interruption decision for startup and an in-process cancel."""
        if self.interrupted and not self.receipts.paused and log.inbox.used:
            # A hard stop writes no pause, so hold automatic delivery as Ctrl+C
            # does. Pause first: a stop during the repair still keeps the hold.
            log.append("inbox.paused")
        if self.interrupted_batch is not None:
            log.append("tool.batch_recovered", turn=self.last_turn, results=[asdict(item) for item in self.interrupted_batch])
        elif self.retained_tool_turn is not None:
            log.append("input.tool_progress_retained", turn=self.retained_tool_turn)
        else:
            return False
        return True


@dataclass(frozen=True)
class InputBoundary:
    """State that participates in conversation rewind, excluding metered use and trust."""

    conversation: Conversation | None
    pending: tuple[UserMessage, ...]
    exchanges: tuple[tuple[str, str], ...]
    answer: str
    meter: ContextMeter
    todos: tuple[dict, ...]
    roots: tuple[dict, ...]
    instructions: str | None
    rules: dict | None
    chat: tuple[Item, ...]
    draft: InputDraft
    file_versions: dict[str, str | None]
    request: Instructions = Instructions()


def _complete_lines(stream: BinaryIO, through_sequence: int | None = None,
                    tail: list[int] | None = None) -> Iterator[bytes]:
    """Yield complete writes. A final unterminated write is outside the log."""
    for line in islice(stream, through_sequence):
        if not line.endswith(b"\n"):
            if tail is not None:
                tail.append(stream.tell() - len(line))
            break
        yield line


def _rewind_targets(stream: BinaryIO, through_sequence: int | None) -> set[int]:
    # Read the positions first so replay retains only the historical windows
    # actually named by a rewind, including earlier compaction checkpoints.
    targets = {
        _field(row["data"], "input_sequence", int)
        for row in _records(_complete_lines(stream, through_sequence))
        if row["event"] == "conversation.rewound"
    }
    stream.seek(0)
    return targets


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
    sessions = [summary for path in log_dir.glob("*.jsonl")
                if (summary := _session_summary(path, started, exclude, other_routes=other_routes)) is not None]
    return sorted(sessions, key=lambda session: session.updated, reverse=True)


def _other_route(first: dict, started: dict | None) -> str | None:
    """Why a log cannot continue with the current settings: "" for another directory."""
    differing = [field for field in MATCHING_FIELDS if started is not None and first.get(field) != started.get(field)]
    if not differing:
        return None
    if "workdir" in differing:
        return ""
    return "started with " + "/".join(str(first[field]) for field in ("provider", "preset", "model") if first.get(field))


def archived_summary(path: Path, started: dict, exclude: str | None) -> SessionSummary | None:
    """Only for the archive view. Never resolve a resume reference here."""
    return _session_summary(path, started, exclude, other_routes=True, archived=True)


def _session_summary(path: Path, started: dict | None, exclude: str | None,
                     reference: str = "", *, other_routes: bool = False, archived: bool = False) -> SessionSummary | None:
    """Read what a list row shows, without replaying the conversation or decoding stored media."""
    try:
        if not path.is_file() or (not archived and is_hidden(path)):
            return None
        with path.open("rb") as stream:
            selected_state = os.fstat(stream.fileno()) if reference else None
            records = _records(_complete_lines(stream))
            opening = next(records, None)
            if (opening is None or opening["event"] != "session.started" or opening["session_id"] == exclude
                    or (not archived and is_hidden(path, opening["session_id"]))
                    or (archived and (opening["session_id"] != path.stem or not is_archived(path)
                                      or os.path.lexists(deletion_marker(path))))
                    or not opening["session_id"].startswith(reference)):
                return None
            first = opening["data"]
            unavailable = _other_route(first, started)
            if "parent_session_id" in first or first.get("memory_dream") or (
                    unavailable is not None and not (other_routes and unavailable)):
                return None
            task = first.get("task")
            title, count = (task, 1) if task is not None else (None, 0)
            forked_from, fork_sequence, forked_input = _fork_record(first)
            name, git_branch, updated = None, first.get("git_branch"), opening["time"]
            # A branch starts with its source's records, which say nothing
            # about how the branch's own processes ended.
            process_open = forked_from is None
            # Recorded charges only: a listing does not price older calls again.
            costs, _ = CostLedger().advance("session.started", first, updated)
            before_input = {1: (None, 0)} if task is not None else {}
            pending = None
            active = 1 if task is not None else None
            withdrawn = calls = recovery = legacy = False
            for record in records:
                event, data = record["event"], record["data"]
                if event == "session.renamed":
                    # A label does not make the session newer in the list.
                    name = data["name"] if isinstance(data.get("name"), str) and data["name"] else name
                    continue
                updated = record["time"]
                costs, _ = costs.advance(event, data, updated)
                if event == "session.resumed":
                    git_branch = data.get("git_branch")
                if event in {"session.resumed", "session.finished"} and record["sequence"] >= (fork_sequence or 0):
                    process_open = event == "session.resumed"
                if event == "user.message":
                    active = record["sequence"]
                    pending = before_input[active] = (title, count)
                    title = _field(data, "typed", str, default=data["text"]) if count == 0 else title
                    count += 1
                    calls = False
                    recovery = legacy = "inbox" in data
                elif event == "conversation.rewound":
                    target = _field(data, "input_sequence", int)
                    if target not in before_input:
                        raise ResumeError("Invalid conversation rewind boundary.")
                    title, count = before_input[target]
                    withdrawn, active, pending = True, None, None
                    calls = recovery = legacy = False
                elif event in {"reply.finished", "session.finished"} and data.get("input_disposition") == "withdrawn":
                    if data["input_sequence"] != active:
                        raise ResumeError("Invalid input withdrawal.")
                    title, count = before_input[active]
                    withdrawn, active, pending = True, None, None
                    calls = recovery = legacy = False
                elif event == "turn.started":
                    calls = False
                elif event == "model.finished":
                    message = data.get("message")
                    calls = bool(isinstance(message, dict) and message.get("calls"))
                elif event == "turn.finished" and calls:
                    calls, recovery = False, True
                elif event in {"tool.result_replaced", "inbox.delivered"}:
                    recovery = legacy = True
                elif event in {"tool.batch_recovered", "input.tool_progress_retained"}:
                    pending, active = None, None
                    calls = recovery = legacy = False
                elif event in {"reply.finished", "session.resumed"}:
                    if pending is not None and not legacy and (
                            event == "session.resumed" or data.get("answer") is None and data.get("tokens") is None):
                        title, count = pending
                    pending, active = None, None
                    calls = recovery = legacy = False
            if pending is not None and not (calls or recovery):
                title, count = pending
        if (not before_input and forked_from is None) or log_in_use(path):
            return None
    except (OSError, ResumeError):
        return None
    fallback = (forked_input or {}).get("typed") or (
        "[Branch]" if forked_from else "[Withdrawn input]" if withdrawn else "[Interrupted input]"
    )
    return SessionSummary(path, opening["session_id"], updated.astimezone(),
                          fallback if title is None else title, count, first.get("workdir"), forked_from,
                          name=name, git_branch=git_branch if isinstance(git_branch, str) else None,
                          cost=costs.cost, interrupted=process_open, unavailable=unavailable,
                          selected_state=selected_state)


def find_session(
    log_dir: Path, started: dict | None, reference: str, *, exclude: str | None = None,
    preferred_workdir: Path | None = None,
) -> SessionSummary:
    """The latest session for `reference="latest"`, or the one whose ID starts with `reference`."""
    if reference == "latest":
        sessions = list_sessions(log_dir, started, exclude=exclude)
        if not sessions:
            raise ResumeError("There is no earlier session for this directory and model.")
        return sessions[0]
    if re.fullmatch(r"[0-9a-f]{32}", reference):
        exact = _session_summary(log_dir / f"{reference}.jsonl", started, exclude, reference)
        if exact is not None and exact.session_id == reference:
            return exact
    matches = [summary for path in log_dir.glob("*.jsonl")
               if (summary := _session_summary(path, started, exclude, reference)) is not None]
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
        record = next(_records(stream), None)
    if record is None or record["event"] != "session.started":
        raise ResumeError("The log does not begin with session.started.")
    data = record["data"]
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


def _unconfirmed_mcp_calls(
    calls: tuple[ToolCall, ...], results: dict[str, ToolResult], started_calls: set[str],
) -> set[tuple[str, str]]:
    """MCP calls that started and have no logged result, because the process stopped first.

    Their outcome is unknown. Wippen keeps no MCP read-only annotations, so
    every MCP tool counts.
    """
    return {call_identity(call) for call in calls
            if call.id in started_calls and call.id not in results and call.name.startswith(MCP_TOOL_PREFIX)}


def restore_child(directory: Path, parent_id: str, child_id: str, started: dict,
                  *, price: PriceCall | None = None) -> RestoredSession:
    """Verify a durable parent link before reading a finished child's history."""
    if not re.fullmatch(r"[0-9a-f]{32}", parent_id) or not re.fullmatch(r"[0-9a-f]{32}", child_id):
        raise ResumeError("The child session ID is invalid.")
    parent = directory / f"{parent_id}.jsonl"
    linked = False
    with parent.open("rb") as stream:
        for record in _records(stream):
            if (record["session_id"] == parent_id and record["event"] == "subagent.linked"
                    and record["data"].get("child_session_id") == child_id):
                linked = True
    if not linked:
        raise ResumeError("This session did not start that child.")
    child = directory / f"{child_id}.jsonl"
    if log_in_use(child):
        raise ResumeError("The child session is still running.")
    restored = restore(child, started, price=price, require_finished=True)
    if restored.session_id != child_id or restored.started.get("parent_session_id") != parent_id:
        raise ResumeError("This session did not start that child.")
    return restored


def restore(path: Path, started: dict, *, price: PriceCall | None = None,
            require_finished: bool = False, through_sequence: int | None = None,
            track_task_budget: bool = False) -> RestoredSession:
    """Replay through an inclusive boundary. Bounded interactive callers also request the task baseline."""
    if through_sequence is not None and (type(through_sequence) is not int or through_sequence < 1):
        raise ValueError("through_sequence must be a positive sequence number.")
    with path.open("rb") as stream:
        result = _restore(path, stream, started, price=price, require_finished=require_finished,
                          through_sequence=through_sequence, track_task_budget=track_task_budget)
    if through_sequence is not None and result.sequence != through_sequence:
        raise ResumeError(f"The log ends before record {through_sequence}.")
    return result


def _restore(path: Path, stream: BinaryIO, started: dict, *, price: PriceCall | None,
             require_finished: bool, track_task_budget: bool, through_sequence: int | None = None) -> RestoredSession:
    # Replay in order so only data still needed by the conversation stays live.
    observed = os.fstat(stream.fileno())
    targets = _rewind_targets(stream, through_sequence)
    tail: list[int] = []
    records = _records(_complete_lines(stream, through_sequence, tail), AttachmentStore(path))
    record = next(records, None)
    if record is None or record["event"] != "session.started":
        raise ResumeError("The log does not begin with session.started.")
    first = record["data"]
    _, fork_sequence, forked_input = _fork_record(first)
    fork_prefix = max(1, fork_sequence - 1) if fork_sequence else 0
    forked_draft = _input_draft(forked_input) if forked_input is not None else None
    boundaries: dict[int, InputBoundary] = {}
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
        rules = _field(first, "rules", dict, NoneType, default=None)
        chat = chat_items(_field(first, "chat_rules", list, default=[]))
        deferred_tools = tuple(_definition(item) for item in _field(first, "deferred_tools", list)) if "deferred_tools" in first else None
        for key, types in (
            ("system", (str,)), ("final_turn_prompt", (str,)), ("tools", (list,)),
            ("request_options", (dict,)), ("clear_old_at", (int, NoneType)), ("prompt_cache", (bool,)), ("protect_clear_tools", (bool,)),
            ("memory_loaded", (list,)), ("memory_temporary", (bool,)),
        ):
            if key in first or key in started and key in {"system", "tools", "final_turn_prompt"}:
                _field(first, key, *types)
        options = first.get("request_options", {})
        for key, types in (
            ("max_tokens", (int,)), ("max_output_tokens", (int,)), ("stream_options", (dict,)),
            ("reasoning", (dict,)), ("include", (list,)), ("output_config", (dict,)), ("generation_config", (dict,)),
            ("thinking", (dict,)), ("context_management", (dict,)),
        ):
            if key in options:
                value = _field(options, key, *types)
                if key.startswith("max_") and value < 1:
                    raise ResumeError(f"Invalid output reservation '{key}'.")
        generation = options.get("generation_config", {})
        if "thinking_level" in generation:
            _field(generation, "thinking_level", str)
        recorded_origin = _field(first, "configuration", dict, default={}).get("endpoint_origin")
        if recorded_origin is not None and recorded_origin != started.get("configuration", {}).get("endpoint_origin"):
            raise ResumeError("The API origin differs from the saved session. Restore it or start a new session.")
    except (ResumeError, RuleError) as exc:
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
    input_data = first
    media_sequences: dict[str, int] = {}
    file_versions: dict[str, str | None] = {}
    if fork_sequence:
        # The source's later history read or wrote these. The branch must read them again.
        unread = _field(first, "forked_unread_files", list, default=[])
        if not all(isinstance(item, str) and Path(item).is_absolute() for item in unread):
            raise ResumeError("Cannot resume at record 1: invalid unread branch files.")
        file_versions.update(dict.fromkeys(unread, UNREAD_VERSION))
    recovery = None
    completed_tool_turn = None
    # Keep a media-corrected batch until the log commits later progress.
    legacy_recovery = None
    reply_tokens = 0
    one_shot_answer = ""
    media_retry_answer: str | None = None
    draft = None
    exchanges: list[list[str]] = [[task, ""]] if task is not None else []
    tokens = 0
    answer = ""
    last_turn = 0
    allow_tools = True
    calls: tuple[ToolCall, ...] = ()
    results: dict[str, ToolResult] = {}
    started_calls: set[str] = set()
    unknown_outcomes: set[tuple[str, str]] = set()
    loaded: tuple[ToolDefinition, ...] = ()
    costs = CostLedger(started=first, price=price)
    task_baseline = TaskBaseline()
    meter = ContextMeter()
    trust = HistoryTrust()
    receipts = Receipts()
    before_request = receipts.instructions
    receipts.advance("session.started", first, 1, record["version"])
    delivered_input = False
    delivery = None
    if task is not None and 1 in targets:
        boundaries[1] = InputBoundary(None, (), (), "", copy(meter), (), (), instructions, rules, chat,
                                     _input_draft(first, task=True), dict(file_versions))
    for record in records:
        event, data = record["event"], record["data"]
        try:
            if record["sequence"] == fork_prefix + 1:
                draft = forked_draft
            if track_task_budget and event == "session.resumed" and costs.began is not None:
                task_baseline = replace(task_baseline, tokens=None)
            costs, charge = costs.advance(event, data, record["time"])
            if track_task_budget and charge is not None and event != "session.finished":
                task_baseline = task_baseline.after_charge(event, data, charge)
            trust.advance(event, data)
            if event == "inbox.delivered" or event == "user.message" and "inbox" in data:
                items = [decode(row) for row in _field(data, "inbox", list)]
                if rendered(items) != data.get("text") or any(row.untrusted for row in items) and not trust.untrusted:
                    raise ResumeError("Invalid delivery text or provenance.")
            if event == "user.message":
                before_request = receipts.instructions
                # Automatic replies have their own user.message too. Only an
                # explicit task resets the baseline, even across repeated resumes.
                if track_task_budget and starts_task(items if "inbox" in data else None):
                    task_baseline = TaskBaseline(tokens, costs.cost)
            if record["sequence"] > fork_prefix or event in {"user.message", "inbox.delivered"}:
                receipts.advance(event, data, record["sequence"], record["version"])
            if event == "subagent.linked" and data.get("recovered") and not (open_input or one_shot_open):
                tokens += _field(data, "tokens", int)
            if event in {"model.finished", "subagent.linked", "context.compacted"} and data.get("trigger") != "user":
                reply_tokens += _field(data, "tokens", int, NoneType, default=None) or 0
            if event in {"reply.finished", "session.finished"} and "input_disposition" in data:
                expected = "reply.finished" if open_input else "session.finished" if one_shot_open else None
                if (event != expected or data["input_disposition"] != "withdrawn"
                        or data.get("stop_reason") not in {"input_refused", "context_limit"}
                        or data.get("stop_reason") == "input_refused" and not withdrawable_media
                        or withdrawable is None or data.get("input_sequence") != withdrawable or conversation is None):
                    raise ResumeError("Invalid input withdrawal.")
                draft = _input_draft(input_data, task=event == "session.finished")
                conversation, pending = before
                tokens += _field(data, "tokens", int)
                receipts.instructions = before_request
                exchanges.pop()
                withdrawable, open_input, one_shot_open = None, False, False
                recovery = legacy_recovery = None
                continue
            if event == "conversation.rewound":
                target = _field(data, "input_sequence", int)
                boundary = boundaries.get(target)
                if boundary is None or target >= record["sequence"] or open_input or calls:
                    raise ResumeError("Invalid conversation rewind boundary.")
                receipts.instructions = boundary.request
                conversation, pending = boundary.conversation, list(boundary.pending)
                exchanges = [list(exchange) for exchange in boundary.exchanges]
                todos, roots = list(boundary.todos), list(boundary.roots)
                answer, meter, draft = boundary.answer, copy(boundary.meter), boundary.draft
                instructions, rules, chat = boundary.instructions, boundary.rules, boundary.chat
                file_versions = earlier_file_versions(file_versions, boundary.file_versions)
                withdrawable = recovery = legacy_recovery = completed_tool_turn = None
                one_shot_open = False
                reply_tokens = 0
            elif event == "file.written":
                observed = FileVersion.from_record(data)
                file_versions[observed.path] = observed.sha256
            elif event == "session.resumed" and one_shot_open:
                if legacy_recovery is not None:
                    conversation = legacy_recovery
                tokens += reply_tokens
                answer = exchanges[-1][1] = one_shot_answer
                one_shot_open, withdrawable, recovery, legacy_recovery = False, None, None, None
            elif event == "session.resumed" and (open_input or legacy_recovery is not None):
                # The first resume applied the end-of-log recovery below. Replay
                # that same boundary before consuming records from the new process.
                # Billed usage counts even when the input is rolled back, so
                # tokens and cost cover the same calls in every log version.
                tokens += reply_tokens
                if legacy_recovery is not None:
                    conversation = legacy_recovery
                else:
                    receipts.instructions = before_request
                    conversation, pending = before
                    exchanges.pop()
                open_input, recovery, withdrawable = False, None, None
                legacy_recovery = None
                calls, results, loaded = (), {}, ()
            elif event == "user.message":
                sequence = record["sequence"]
                if sequence in targets:
                    boundaries[sequence] = InputBoundary(
                        conversation, tuple(pending), tuple((user, reply) for user, reply in exchanges),
                        answer, copy(meter), tuple(todos), tuple(roots), instructions, rules, chat, _input_draft(data),
                        dict(file_versions), before_request,
                    )
                draft = None
                input_data = data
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
                delivered_input = "inbox" in data
                delivery = None
                if delivered_input:
                    recovery = legacy_recovery = conversation
            elif event == "inbox.delivered":
                if calls or conversation is None or not (open_input or one_shot_open):
                    raise ResumeError("Delivery outside an active request boundary.")
                delivery = UserMessage(data["text"])
                conversation = conversation.append(delivery)
                delivered_input = True
                recovery = legacy_recovery = conversation
            elif event in {"workspace.directory_added", "workspace.instructions_updated", "rules.changed"}:
                if event == "workspace.directory_added":
                    roots.append(_workspace_root(_field(data, "root", dict)))
                    message = _message(_field(data, "message", dict))
                elif event == "rules.changed":
                    rules = _field(data, "rules", dict)
                    if "chat_rules" in data:
                        chat = chat_items(_field(data, "chat_rules", list))
                    message = UserMessage(_field(data, "message", str))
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
                media_retry_answer = None
                started_calls.clear()
            elif event == "context.outputs_masked":
                if conversation is None:
                    raise ResumeError("Masked tool output has no preceding input.")
                try:
                    masks = tuple(OutputMask(**valid_text(item)) for item in _field(data, "masks", list))
                    if not masks:
                        raise ValueError("A masking batch must replace at least one result.")
                    conversation = apply_masks(conversation, masks)
                except (TypeError, ValueError) as exc:
                    raise ResumeError("Invalid saved tool-output masking boundary.") from exc
                meter.observe(conversation, _field(data, "input_tokens_after", int, NoneType, default=None))
                # Masking is new in v5, so no historical boundary skips it. Move
                # both recovery points, or a crash after a media replacement drops it.
                if recovery is not None:
                    recovery = conversation
                if legacy_recovery is not None:
                    legacy_recovery = conversation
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
                    tuple(_quoted_constraint(item) for item in _field(window, "constraints", list, default=[])),
                )
                meter.compacted(conversation, _field(data, "input_tokens_after", int, NoneType, default=None))
                if recovery is not None:
                    recovery = conversation
                # A journaled input survives a resume without an extra recovery
                # marker. Legacy media replacements still follow their old boundary.
                if delivered_input and legacy_recovery is not None:
                    legacy_recovery = conversation
            elif event == "model.finished":
                saved_message = _field(data, "message", dict, NoneType)
                if saved_message is None:
                    # As in the loop, the text of a complete reply that cannot be
                    # sent back is the answer. A failed attempt, which records
                    # its `error` in every log version, leaves the answer as it was.
                    if one_shot_open and legacy_recovery is None and "error" not in data:
                        one_shot_answer = _field(data, "partial_text", str, NoneType, default=None) or one_shot_answer
                    continue  # This model attempt supplied no replayable reply.
                withdrawable, media_sequences = None, {}
                delivery = None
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
                if one_shot_open:
                    if legacy_recovery is None:
                        one_shot_answer = message.text or one_shot_answer
                    elif not message.calls and data.get("normalized_stop_reason") in {"end_turn", "max_tokens", "refusal"}:
                        media_retry_answer = message.text
                conversation = conversation.append(message)
                calls = message.calls
            elif event == "tool.started":
                started_calls.add(valid_text(_field(data, "call_id", str)))
            elif event == "tool.finished":
                withdrawable = None
                result = ToolResult(
                    _field(data, "call_id", str), _field(data, "text", str), _field(data, "is_error", bool),
                    data.get("content_blocks", ()), _saved_output(data),
                )
                if "file_version" in data:
                    try:
                        observed = FileVersion.from_record(data["file_version"])
                    except ValueError as exc:
                        raise ResumeError(str(exc)) from exc
                    if not result.is_error or observed.sha256 is None:
                        file_versions[observed.path] = observed.sha256
                if data.get("content_blocks"):
                    media_sequences[result.call_id] = record["sequence"]
                results[result.call_id] = result
                if data.get("outcome") == "unknown":
                    unknown_outcomes.update(call_identity(call) for call in calls if call.id == result.call_id)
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
                unknown_outcomes.update(_unconfirmed_mcp_calls(calls, results, started_calls))
                results.update((item.call_id, item) for item in recovered)
                conversation = conversation.append(ToolMessage(tuple(results[call.id] for call in calls), loaded))
                tokens += reply_tokens
                if one_shot_open:
                    answer = exchanges[-1][1] = one_shot_answer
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
            elif event == "turn.finished" and media_retry_answer is not None and data.get("turn") == last_turn:
                one_shot_answer = media_retry_answer or one_shot_answer
                media_retry_answer = None
                legacy_recovery = None
            elif event == "tool.result_replaced":
                item = _field(data, "result", dict)
                call_id = valid_text(_field(item, "call_id", str))
                target = pending_tool_batch(conversation, delivery) if conversation is not None else None
                if (target is None or call_id not in media_sequences
                        or item.get("is_error") is not True or data.get("tool_sequence") != media_sequences[call_id]
                        or data.get("turn") != last_turn):
                    raise ResumeError("Invalid tool result replacement.")
                _, batch = target
                normalized = ToolResult(call_id, _field(item, "text", str), True, item.get("content_blocks", ()))
                original = next((result for result in batch.results if result.call_id == call_id), None)
                if original is None or not any(
                    replace_tool_media(original, index) == normalized
                    for index, part in enumerate(original.content_blocks) if isinstance(part, (ImageBlock, PdfBlock))
                ):
                    raise ResumeError("Replacement differs from the tool fallback.")
                conversation = replace_batch_result(conversation, target, normalized)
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
                        receipts.instructions = before_request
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
        except (ResumeError, RuleError, ValueError) as exc:
            raise ResumeError(f"Cannot resume at record {record['sequence']}: {exc}") from exc
    if record["sequence"] == fork_prefix:
        draft = forked_draft
    if require_finished and record["event"] != "session.finished":
        raise ResumeError("The child session has not finished.")
    interrupted_batch = None
    retained_tool_turn = None
    interrupted = open_input or one_shot_open
    if calls and conversation is not None and (open_input or one_shot_open):
        unknown_outcomes.update(_unconfirmed_mcp_calls(calls, results, started_calls))
        interrupted_batch = _interrupted_results(calls, results, started_calls)
        results.update((item.call_id, item) for item in interrupted_batch)
        conversation = conversation.append(ToolMessage(tuple(results[call.id] for call in calls), loaded))
        if open_input:
            tokens += reply_tokens
    elif open_input:
        tokens += reply_tokens
        if recovery is not None:
            conversation = recovery
            if recovery is not legacy_recovery:
                retained_tool_turn = completed_tool_turn
        else:
            receipts.instructions = before_request
            conversation, pending = before
            exchanges.pop()
    elif legacy_recovery is not None and one_shot_open:
        conversation = legacy_recovery
    if one_shot_open:
        tokens += reply_tokens
        answer = exchanges[-1][1] = one_shot_answer
    if conversation is not None:
        _check_pairs(conversation)
    return RestoredSession(
        path, record["session_id"], first, conversation, last_turn, tokens, answer,
        tuple((user, reply) for user, reply in exchanges), record["sequence"], stream.tell(),
        tuple(todos), tuple(roots), tuple(pending), cost=costs.cost, version=record["version"], draft=draft,
        interrupted_batch=interrupted_batch, workspace_instructions=instructions, deferred_tools=deferred_tools,
        context_meter=meter, rules=rules, chat_rules=chat,
        finished_reason=record["data"].get("stop_reason") if record["event"] == "session.finished" else None,
        receipts=receipts, retained_tool_turn=retained_tool_turn, file_versions=file_versions, untrusted=trust.untrusted,
        task_baseline=replace(task_baseline, tokens=None) if track_task_budget and costs.began else task_baseline,
        torn_tail=TornLogTail(tail[0], observed) if tail else None, unknown_outcomes=frozenset(unknown_outcomes),
        interrupted=interrupted,
    )


def instructions_message(instructions: str) -> UserMessage:
    """Append changed workspace instructions without invalidating the saved request prefix."""
    return UserMessage("Workspace instructions (AGENTS.md) have changed. Use these instructions going forward.\n\n"
                       + (instructions or "The workspace has no AGENTS.md instructions."))


def _fork_record(first: dict) -> tuple[str | None, int | None, dict | None]:
    source = first.get("forked_from_session_id")
    if source is None:
        return None, None, None
    if not isinstance(source, str) or not re.fullmatch(r"[0-9a-f]{32}", source):
        raise ResumeError("Invalid branch source.")
    sequence = _field(first, "forked_from_sequence", int)
    if sequence < 1:
        raise ResumeError("Invalid branch input sequence.")
    return source, sequence, _field(first, "forked_input", dict)


def _input_draft(data: dict, *, task: bool = False) -> InputDraft:
    try:
        return input_draft(data, task=task)
    except (TypeError, ValueError) as exc:
        raise ResumeError(str(exc)) from exc


def restore_before_input(path: Path, started: dict, sequence: int, *, price: PriceCall | None = None) -> RestoredSession:
    """Validate the selected input and reconstruct its predecessor for the live UI."""
    with path.open("rb") as stream:
        records = _records(islice(stream, sequence), AttachmentStore(path))
        target = next(islice(records, sequence - 1, sequence), None)
    task = sequence == 1
    if target is None or (task and (target["event"] != "session.started" or target["data"].get("task") is None)
                          or not task and target["event"] != "user.message"):
        raise ResumeError("Choose a recorded user input.")
    draft = _input_draft(target["data"], task=task)
    before = restore(path, started, through_sequence=max(1, sequence - 1), price=price)
    if task:
        before = replace(before, conversation=None, exchanges=())
    return replace(before, draft=draft)


def _records(lines: Iterable[bytes], store: AttachmentStore | None = None) -> Iterator[dict]:
    """Read one version progression and validate each record before replaying it."""
    # A log only promotes at a record which requires a newer reader.
    version = LOG_VERSION
    session_id = None
    for index, line in enumerate(lines, 1):
        if not line.endswith(b"\n"):
            raise ResumeError(f"The log ends with an incomplete record {index}.")
        try:
            record = json.loads(line.decode("utf-8"))
        except ValueError as exc:
            raise ResumeError(f"Cannot decode record {index}: invalid JSON.") from exc
        if not isinstance(record, dict):
            raise ResumeError(f"Cannot decode record {index}: expected a JSON object.")
        if (type(record.get("sequence")) is not int or record["sequence"] != index
                or not isinstance(record.get("session_id"), str)
                or (session_id is not None and record["session_id"] != session_id)):
            raise ResumeError(f"The log is out of order or belongs to a different session at record {index}.")
        session_id = record["session_id"]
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
        version = event_log_version(version, record["event"], bool(locations), data)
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
        yield record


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
        saved_calls = _field(record, "calls", list)
        calls = tuple(
            ToolCall(_field(call, "id", str), _field(call, "name", str), _field(call, "arguments"))
            for call in saved_calls
        )
        # Results are indexed by ID. Never let a replacement character
        # silently assign one saved result to two different calls.
        if len(calls) > 1 and len({call.id for call in calls}) < len({call["id"] for call in saved_calls}):
            raise ResumeError("Repairing the text would combine distinct tool call IDs.")
        return AssistantMessage(_field(record, "text", str), calls, _native(_field(record, "native", dict, NoneType)))
    if role == "tool":
        return ToolMessage(
            tuple(
                ToolResult(
                    _field(item, "call_id", str), _field(item, "text", str), _field(item, "is_error", bool, default=False),
                    item.get("content_blocks", ()), _saved_output(item),
                )
                for item in _field(record, "results", list)
            ),
            tuple(_definition(item) for item in _field(record, "loaded_tools", list, default=[])),
        )
    raise ResumeError(f"The log contains a message with an unknown role: {role!r}.")


def _quoted_constraint(item: object) -> str:
    if not isinstance(item, str) or not item.strip():
        raise ResumeError("Invalid quoted constraint.")
    return item


def _saved_output(record: dict) -> SavedOutput | None:
    if "saved_output" in record:
        try:
            return SavedOutput.from_record(_field(record, "saved_output", dict))
        except ValueError as exc:
            raise ResumeError(str(exc)) from exc
    return None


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
