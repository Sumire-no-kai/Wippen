"""Run one task using an adapter that owns its protocol's conversation."""

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from time import monotonic_ns
from typing import Protocol

from .context import ContextLimits, ContextPolicy, InputCount, PreparedTurn
from .events import EventLog
from .workspace import READ_FILE_NAME, ReadError, read_text

FINAL_TURN = "This is the last turn. Use the information you have, and say what is still missing."


@dataclass(frozen=True)
class ToolCall:
    """The validated protocol ID and the arguments requested by the model."""

    id: str
    name: str
    arguments: object


@dataclass(frozen=True)
class ToolResult:
    """The outcome paired with a call ID, including recoverable tool errors."""

    call_id: str
    text: str
    is_error: bool = False


@dataclass(frozen=True)
class ModelReply:
    """Runtime decisions and provider data that must stay intact in the log."""

    text: str
    stop_reason: str
    provider_stop_reason: str
    usage: dict[str, object] | None
    tokens: int
    calls: tuple[ToolCall, ...]
    continuation: object
    provider_detail: str | None = None
    context_edits: dict[str, object] | None = None


class ModelError(Exception):
    """A model call could not produce a complete usable response."""


class ModelSession(Protocol):
    """A protocol adapter owns construction and continuation of its requests."""

    def prepare(
        self,
        results: Sequence[ToolResult],
        *,
        allow_tools: bool,
    ) -> PreparedTurn[ModelReply]:
        """Build one request from committed history plus this turn's new input."""
        ...


@dataclass(frozen=True)
class RunResult:
    """The final answer, loop stop reason, and observed cumulative token use."""

    answer: str
    stop_reason: str
    tokens: int


def run(
    session: ModelSession,
    log: EventLog,
    workdir: Path,
    *,
    context_limits: ContextLimits,
    max_turns: int,
    token_budget: int,
    on_text: Callable[[str], None],
    context_policy: ContextPolicy = ContextPolicy(),
) -> RunResult:
    """Run admitted model turns and record model, tool, and control outcomes."""
    tokens = 0
    result = RunResult("", "max_turns" if token_budget else "token_budget", tokens)
    results: list[ToolResult] = []

    turn_limit = max_turns if token_budget else 0
    for turn in range(1, turn_limit + 1):
        turn_started = monotonic_ns()
        last_turn = turn == max_turns
        log.append("turn.started", turn=turn, allow_tools=not last_turn)
        prepared, context_ns, context_stop, compaction_tokens = _prepare_turn(
            session, log, turn, results, not last_turn, context_limits, context_policy,
        )
        tokens += compaction_tokens
        if prepared is None or tokens >= token_budget:
            stop = context_stop if prepared is None else "token_budget"
            result = RunResult(result.answer, stop, tokens)
            _record_timing(log, turn, turn_started, context_ns)
            break

        first_output_ns = None
        first_text_ns = None
        display_ns = 0
        tool_ns = 0

        def mark_output() -> None:
            """Record the first observable output, even on a tool-only turn."""
            nonlocal first_output_ns
            if first_output_ns is None:
                first_output_ns = monotonic_ns() - model_started

        def show(text: str) -> None:
            """Track first displayable text and time spent writing it."""
            nonlocal first_text_ns, display_ns
            if not text:
                return
            mark_output()
            started = monotonic_ns()
            if first_text_ns is None:
                first_text_ns = started - model_started
            try:
                on_text(text)
            finally:
                display_ns += monotonic_ns() - started

        model_started = monotonic_ns()
        try:
            reply = prepared.send(mark_output, show)
        except (KeyboardInterrupt, ModelError) as exc:
            model_ns = monotonic_ns() - model_started - display_ns
            stop = "cancelled" if isinstance(exc, KeyboardInterrupt) else "error"
            log.append(
                "model.finished", turn=turn, stop_reason=stop, usage=None, error=str(exc),
                elapsed_ns=model_ns, first_output_ns=first_output_ns, first_text_ns=first_text_ns,
            )
            result = RunResult(result.answer, stop, tokens)
        else:
            model_ns = monotonic_ns() - model_started - display_ns
            tokens += reply.tokens
            # The model's stop reason and the harness's eventual stop reason
            # can differ, such as when the last requested turn ends normally.
            log.append(
                "model.finished",
                turn=turn,
                stop_reason=reply.provider_stop_reason,
                normalized_stop_reason=reply.stop_reason,
                provider_detail=reply.provider_detail,
                usage=reply.usage,
                text=reply.text,
                calls=[asdict(call) for call in reply.calls],
                continuation=reply.continuation,
                context_edits=reply.context_edits,
                elapsed_ns=model_ns,
                first_output_ns=first_output_ns,
                first_text_ns=first_text_ns,
            )
            answer = reply.text or result.answer
            stop = reply.stop_reason
            results = []
            # A tool result is useful only if another model request can follow.
            if stop == "tool_use" and not last_turn and tokens < token_budget:
                for index, call in enumerate(reply.calls):
                    log.append("tool.started", turn=turn, call_id=call.id, name=call.name)
                    started = monotonic_ns()
                    try:
                        tool_result = _execute(call, workdir)
                    except KeyboardInterrupt:
                        tool_ns += monotonic_ns() - started
                        _record_skipped(log, turn, reply.calls[index:], "Run cancelled.")
                        stop = "cancelled"
                        break
                    elapsed_ns = monotonic_ns() - started
                    tool_ns += elapsed_ns
                    log.append("tool.finished", turn=turn, elapsed_ns=elapsed_ns, **asdict(tool_result))
                    results.append(tool_result)
            elif reply.calls:
                if stop == "tool_use":
                    stop = "max_turns" if last_turn else "token_budget"
                _record_skipped(log, turn, reply.calls, f"Tool skipped: {stop}.")
            if last_turn and stop == "end_turn":
                stop = "max_turns"
            result = RunResult(answer, stop, tokens)

        _record_timing(
            log, turn, turn_started, context_ns, model_ns=model_ns, tool_ns=tool_ns,
            first_output_ns=first_output_ns, first_text_ns=first_text_ns, display_ns=display_ns,
        )
        if result.stop_reason != "tool_use":
            break

    log.append("session.finished", **asdict(result))
    return result


def _prepare_turn(
    session: ModelSession,
    log: EventLog,
    turn: int,
    results: Sequence[ToolResult],
    allow_tools: bool,
    limits: ContextLimits,
    policy: ContextPolicy,
) -> tuple[PreparedTurn[ModelReply] | None, int, str, int]:
    """Count, optionally compact complete history, then admit the exact next request."""
    started = monotonic_ns()
    spent = 0
    try:
        prepared = session.prepare(results, allow_tools=allow_tools)
        allowed = limits.allowed_input(prepared.output_tokens)
        count = _checked_count(prepared)
        reason = policy.reason(turn, count.tokens, allowed)
        # The loop reaches a later turn only after every result from the
        # previous model call is paired. Never compact a partial tool batch.
        if reason is not None and results and prepared.compact is not None:
            compact_started = monotonic_ns()
            try:
                compacted = prepared.compact()
            except (KeyboardInterrupt, ModelError) as exc:
                elapsed = monotonic_ns() - started
                stop = "cancelled" if isinstance(exc, KeyboardInterrupt) else "compaction_error"
                log.append(
                    "context.compacted", turn=turn, covers_through_turn=turn - 1,
                    trigger=reason, status=stop, input_tokens_before=count.tokens,
                    elapsed_ns=monotonic_ns() - compact_started, usage=None, error=str(exc),
                )
                return None, elapsed, stop, 0
            compact_ns = monotonic_ns() - compact_started
            spent = compacted.tokens
            prepared = compacted.prepared
            after = None
            try:
                after = _checked_count(prepared)
            finally:
                log.append(
                    "context.compacted", turn=turn, covers_through_turn=turn - 1, trigger=reason,
                    status="ok" if after is not None else "recount_unavailable",
                    input_tokens_before=count.tokens,
                    input_tokens_after=after.tokens if after is not None else None,
                    elapsed_ns=compact_ns, usage=compacted.usage, tokens=spent,
                    stop_reason=compacted.stop_reason, replacement=compacted.replacement,
                )
            count = after
    except (KeyboardInterrupt, ModelError) as exc:
        elapsed = monotonic_ns() - started
        stop = "cancelled" if isinstance(exc, KeyboardInterrupt) else "context_count_error"
        log.append("context.checked", turn=turn, status=stop, elapsed_ns=elapsed, error=str(exc))
        return None, elapsed, stop, spent

    elapsed = monotonic_ns() - started
    stop = "ok" if count.tokens <= allowed else "context_limit"
    log.append(
        "context.checked", turn=turn, status=stop, input_tokens=count.tokens,
        input_tokens_before_edits=count.before_edits,
        allowed_input_tokens=allowed, reserved_output_tokens=prepared.output_tokens,
        context_window_tokens=limits.window_tokens, elapsed_ns=elapsed,
    )
    return (prepared if stop == "ok" else None), elapsed, stop, spent


def _checked_count(prepared: PreparedTurn[ModelReply]) -> InputCount:
    """Reject incomplete token counts rather than admitting an unmeasured request."""
    count = prepared.count_input()
    if type(count.tokens) is not int or count.tokens < 0:
        raise ModelError("The token counter did not return a nonnegative integer.")
    return count


def _record_timing(
    log: EventLog,
    turn: int,
    started: int,
    context_ns: int,
    *,
    model_ns: int = 0,
    tool_ns: int = 0,
    first_output_ns: int | None = None,
    first_text_ns: int | None = None,
    display_ns: int = 0,
) -> None:
    """Preserve the three-way rollup and expose context preparation within harness time."""
    total_ns = monotonic_ns() - started
    log.append(
        "turn.finished", turn=turn, total_ns=total_ns, model_ns=model_ns, tool_ns=tool_ns,
        harness_ns=total_ns - model_ns - tool_ns, context_ns=context_ns,
        first_output_ns=first_output_ns,
        after_first_output_ns=model_ns - first_output_ns if first_output_ns is not None else None,
        first_text_ns=first_text_ns, display_ns=display_ns,
    )


def _execute(call: ToolCall, workdir: Path) -> ToolResult:
    """Dispatch an allowed read and turn expected failures into paired results."""
    if call.name != READ_FILE_NAME:
        return ToolResult(call.id, "Tool unavailable. Only read_file is enabled.", True)
    arguments = call.arguments if isinstance(call.arguments, dict) else {}
    path = arguments.get("path")
    if not isinstance(path, str):
        return ToolResult(call.id, "read_file requires a string path.", True)
    try:
        offset = arguments.get("offset")
        return ToolResult(call.id, read_text(workdir, path, 0 if offset is None else offset))
    except ReadError as exc:
        return ToolResult(call.id, str(exc), True)


def _record_skipped(log: EventLog, turn: int, calls: Sequence[ToolCall], reason: str) -> None:
    """Record one paired result for each completed call that was not executed."""
    for call in calls:
        log.append("tool.finished", turn=turn, call_id=call.id, text=reason, is_error=True)
