"""Own one conversation, authorize model turns, and dispatch completed calls."""

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from itertools import count
from pathlib import Path
from time import monotonic_ns
from typing import Protocol

from .context import CompactedTurn, ContextLimits, ContextPolicy, InputCount, PreparedTurn
from .events import EventLog
from .manual_compaction import ManualCompaction, check_plan
from .media_submission import omit_unhandled_tool_media, recover_rejected_media
from .messages import (
    FINAL_TURN, CompactionError, ContextWindowError, Conversation, MediaRejected, ModelError, ModelReply,
    Message, ToolCall, ToolMessage, ToolResult, UserMessage, message_record,
)
from .tool_batches import execute_tool_batch, record_skipped
from .tool_registry import ToolApproval, ToolDefinition, ToolRegistry


@dataclass
class _ContextTiming:
    """Wall time inside remote context operations, including unsuccessful calls."""

    count_ns: int = 0
    compact_ns: int = 0


class DeferredTools(Protocol):
    @property
    def active(self) -> bool: ...

    @property
    def deferred_definitions(self) -> tuple[ToolDefinition, ...]: ...

    def resolve_call(self, call: ToolCall, available: set[str]) -> tuple[ToolResult | None, ToolDefinition | None]: ...


class ModelSession:
    """An adapter encodes a snapshot supplied by the loop."""

    tools: Sequence[dict] = ()
    tool_loading: DeferredTools | None = None
    compact_window: Callable[[Conversation, int, str | None], CompactedTurn[ModelReply]] | None = None

    def check_compaction_plan(self, messages: Sequence[Message], plan: ManualCompaction) -> None:
        """Validate the adapter-independent window and reminder contract."""
        check_plan(messages, plan)

    def validate_input(self, message: UserMessage) -> None:
        if message.content_blocks:
            raise ModelError("This model session does not accept attachments.")

    def validate_media_window(self, conversation: Conversation) -> None:
        """Adapters can check limits that apply across the full input."""

    def normalize_tool_result_in_window(
        self, result: ToolResult, conversation: Conversation, earlier: Sequence[ToolResult],
    ) -> ToolResult:
        return self.normalize_tool_result(result)

    def normalize_tool_result(self, result: ToolResult) -> ToolResult:
        return omit_unhandled_tool_media(result)

    def prepare(
        self,
        conversation: Conversation,
        *,
        allow_tools: bool,
    ) -> PreparedTurn[ModelReply]:
        """Bind provider operations to the active conversation and turn settings."""
        raise NotImplementedError


@dataclass(frozen=True)
class RunResult:
    """The final answer, stop reason and token use of one run, and where it left off.

    `conversation` and `last_turn` let an interactive session continue with
    the next message: every call in it has a result, and turn numbers go on.
    """

    answer: str
    stop_reason: str
    tokens: int
    conversation: Conversation
    last_turn: int
    input_error: str | None = None
    model_error: str | None = None


def run(
    session: ModelSession,
    log: EventLog,
    workdir: Path,
    *,
    conversation: Conversation,
    first_turn: int = 1,
    input_sequence: int | None = None,
    context_limits: ContextLimits,
    max_turns: int | None,
    token_budget: int | None,
    on_text: Callable[[str], None],
    context_policy: ContextPolicy = ContextPolicy(),
    registry: ToolRegistry,
    approve_tool: Callable[[ToolCall], ToolApproval] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    on_usage: Callable[[int], None] | None = None,
    final_turn_prompt: str = FINAL_TURN,
) -> RunResult:
    """Run admitted model turns and record model, tool, and control outcomes.

    `max_turns` and `token_budget` apply to this run; None means no limit.
    Turns are numbered from `first_turn`, so one log can hold several runs of
    the same session. Callers retain the `workdir` argument while filesystem
    access is provided by their explicit registry.
    """
    tokens = 0
    stop_reason = "token_budget" if token_budget == 0 else "max_turns"
    answer = ""
    turn = first_turn - 1
    new_results: dict[str, int] = {}
    input_error = None
    new_user = conversation.messages[-1] if input_sequence is not None and conversation.messages else None
    model_error = None
    tool_loading = session.tool_loading

    def over_budget() -> bool:
        return token_budget is not None and tokens >= token_budget

    # A metadata-attributed rejection did not produce a model decision. Give its
    # corrected continuation a distinct audit turn, with the same tool/limit policy.
    logical_turn = 1
    for next_turn in count(first_turn):
        if token_budget == 0 or (max_turns is not None and logical_turn > max_turns):
            break
        if should_cancel is not None and should_cancel():
            stop_reason = "cancelled"
            break
        turn = next_turn
        turn_started = monotonic_ns()
        last_turn = max_turns is not None and logical_turn == max_turns
        log.append("turn.started", turn=turn, allow_tools=not last_turn)
        context_timing = _ContextTiming()
        try:
            prepared, conversation, context_stop, compaction_tokens = _prepare_turn(
                session, log, turn, conversation, not last_turn, context_limits, context_policy, context_timing,
            )
        except MediaRejected as exc:
            stop_reason, conversation = recover_rejected_media(
                exc, conversation, log, turn, submitted_user=new_user, new_results=new_results,
            )
            _record_timing(log, turn, turn_started, context_timing)
            if stop_reason == "input_refused":
                input_error = str(exc)
            if stop_reason == "retry_tool_media":
                continue
            break
        tokens += compaction_tokens
        if compaction_tokens and on_usage is not None:
            on_usage(tokens)
        cancel_requested = should_cancel is not None and should_cancel()
        if prepared is None or over_budget() or cancel_requested:
            stop_reason = "cancelled" if cancel_requested else context_stop if prepared is None else "token_budget"
            _record_timing(log, turn, turn_started, context_timing)
            break

        first_output_ns = None
        first_text_ns = None
        display_ns = 0
        tool_ns = 0
        approval_ns = 0
        displayed_text: list[str] = []

        def mark_output() -> None:
            """Record the first observable output, even on a tool-only turn."""
            nonlocal first_output_ns
            if should_cancel is not None and should_cancel():
                raise KeyboardInterrupt
            if first_output_ns is None:
                first_output_ns = monotonic_ns() - model_started

        def show(text: str) -> None:
            """Track first displayable text and time spent writing it."""
            nonlocal first_text_ns, display_ns
            if not text:
                return
            displayed_text.append(text)
            mark_output()
            started = monotonic_ns()
            if first_text_ns is None:
                first_text_ns = started - model_started
            try:
                on_text(text)
            finally:
                display_ns += monotonic_ns() - started

        log.append("model.started", turn=turn)
        model_started = monotonic_ns()
        try:
            reply = prepared.send(mark_output, show)
        except (KeyboardInterrupt, ModelError) as exc:
            model_ns = monotonic_ns() - model_started - display_ns
            if isinstance(exc, KeyboardInterrupt):
                stop = "cancelled"
            elif isinstance(exc, ContextWindowError):
                stop = "context_limit"
            else:
                stop = "error"
                model_error = str(exc)
            log.append(
                "model.finished", turn=turn, stop_reason=None, normalized_stop_reason=stop,
                message=None, partial_text="".join(displayed_text), usage=None, tokens=None, error=str(exc),
                elapsed_ns=model_ns, first_output_ns=first_output_ns, first_text_ns=first_text_ns,
            )
            if isinstance(exc, MediaRejected) and first_output_ns is None and not context_timing.compact_ns:
                stop, conversation = recover_rejected_media(
                    exc, conversation, log, turn, submitted_user=new_user, new_results=new_results,
                )
                if stop == "input_refused":
                    input_error = str(exc)

            stop_reason = stop
        else:
            new_user, new_results = None, {}
            model_ns = monotonic_ns() - model_started - display_ns
            reported_tokens = reply.tokens
            if type(reported_tokens) is not int or reported_tokens < 0:
                reported_tokens = None
            else:
                tokens += reported_tokens
                if on_usage is not None:
                    on_usage(tokens)
            message = reply.message
            # The model's stop reason and the harness's eventual stop reason
            # can differ, such as when the last requested turn ends normally.
            log.append(
                "model.finished",
                turn=turn,
                stop_reason=reply.provider_stop_reason,
                normalized_stop_reason=reply.stop_reason,
                provider_detail=reply.provider_detail,
                usage=reply.usage,
                **({"service_tier": reply.service_tier} if reply.service_tier is not None else {}),
                tokens=reported_tokens,
                message=message_record(message),
                context_edits=reply.context_edits,
                elapsed_ns=model_ns,
                first_output_ns=first_output_ns,
                first_text_ns=first_text_ns,
            )
            answer = message.text or answer
            stop = reply.stop_reason
            if stop == "error":
                model_error = f"Model stopped with {reply.provider_stop_reason!r}"
                if reply.provider_detail:
                    model_error += f" ({reply.provider_detail!r})"
            # Providers can report a complete call without reporting what the
            # request cost. A tool continuation must have a known budget.
            if stop == "tool_use" and reported_tokens is None:
                stop = "usage_unavailable"
            if should_cancel is not None and should_cancel():
                stop = "cancelled"
            if last_turn:
                # The note preceded this reply in the request. Keep it in the
                # conversation so a later request repeats the same prefix.
                conversation = conversation.append(UserMessage(final_turn_prompt, kind="final_turn"))
            conversation = conversation.append(message)
            # A tool result is useful only if another model request can follow.
            if stop == "tool_use" and not last_turn and not over_budget():
                loaded_names = {definition.name for definition in conversation.loaded_tool_definitions()}
                intercepted = {
                    call.id: tool_loading.resolve_call(call, loaded_names) for call in message.calls
                } if tool_loading is not None and tool_loading.active else {}

                def resolve(call: ToolCall) -> ToolResult | None:
                    return intercepted.get(call.id, (None, None))[0]

                def normalize(result: ToolResult, earlier: Sequence[ToolResult]) -> ToolResult:
                    return session.normalize_tool_result_in_window(result, conversation, earlier)

                batch = execute_tool_batch(
                    message.calls, registry, log, turn, approve=approve_tool, resolve=resolve,
                    normalize_result=normalize,
                    available_tokens=None if token_budget is None else token_budget - tokens,
                )
                new_results = batch.media_sequences
                tool_ns = batch.elapsed_ns
                approval_ns = batch.approval_ns
                tokens += batch.child_tokens
                if batch.child_tokens and on_usage is not None:
                    on_usage(tokens)
                if batch.cancelled:
                    stop = "cancelled"
                elif over_budget():
                    stop = "token_budget"
                # Results include interrupted and skipped calls even when a
                # later user message resumes the conversation after cancellation.
                definitions = {}
                for outcome in batch.results:
                    expected, definition = intercepted.get(outcome.call_id, (None, None))
                    if definition is not None and outcome == expected:
                        definitions.setdefault(definition.name, definition)
                loaded_tools = tuple(definitions.values())
                if loaded_tools:
                    log.append("tool.loaded", turn=turn, definitions=[asdict(tool) for tool in loaded_tools])
                conversation = conversation.append(ToolMessage(batch.results, loaded_tools))
            elif message.calls:
                if stop == "tool_use":
                    stop = "max_turns" if last_turn else "token_budget"
                skipped = record_skipped(log, turn, message.calls, f"Tool skipped: {stop}.")
                conversation = conversation.append(ToolMessage(skipped))
            if last_turn and stop == "end_turn":
                stop = "max_turns"
            stop_reason = stop

        _record_timing(
            log, turn, turn_started, context_timing, model_ns=model_ns, tool_ns=tool_ns, approval_ns=approval_ns,
            first_output_ns=first_output_ns, first_text_ns=first_text_ns, display_ns=display_ns,
        )
        if stop_reason == "tool_use":
            logical_turn += 1
        elif stop_reason != "retry_tool_media":
            break

    return RunResult(answer, stop_reason, tokens, conversation, turn, input_error, model_error)


def _prepare_turn(
    session: ModelSession,
    log: EventLog,
    turn: int,
    conversation: Conversation,
    allow_tools: bool,
    limits: ContextLimits,
    policy: ContextPolicy,
    timing: _ContextTiming,
) -> tuple[PreparedTurn[ModelReply] | None, Conversation, str, int]:
    """Count, optionally compact complete history, then admit the exact next request."""
    started = monotonic_ns()
    spent = 0
    prepared = None
    try:
        prepared = session.prepare(conversation, allow_tools=allow_tools)
        allowed = limits.allowed_input(prepared.output_tokens)
        if prepared.count_input is None:
            log.append(
                "context.checked", turn=turn, status="unavailable", source=None, input_tokens=None,
                allowed_input_tokens=allowed,
                reserved_output_tokens=prepared.output_tokens, context_window_tokens=limits.window_tokens,
                elapsed_ns=monotonic_ns() - started,
            )
            return prepared, conversation, "ok", 0
        count = _checked_count(prepared, timing)
        reason = policy.reason(turn, count.tokens, allowed, allow_tools=allow_tools)
        can_compact = (count.compaction_tokens or count.tokens) <= limits.hard_input_limit()
        # The loop reaches a later turn only after every result from the
        # previous model call is paired. Never compact a partial tool batch.
        if (
            reason is not None and can_compact and conversation.messages
            and isinstance(conversation.messages[-1], ToolMessage)
            and prepared.compact is not None
        ):
            log.append("context.compaction_started", turn=turn, trigger=reason)
            compact_started = monotonic_ns()
            try:
                try:
                    compacted = prepared.compact()
                finally:
                    timing.compact_ns = monotonic_ns() - compact_started
            except (KeyboardInterrupt, ModelError) as exc:
                stop = "cancelled" if isinstance(exc, KeyboardInterrupt) else "compaction_error"
                billed = isinstance(exc, CompactionError)
                if isinstance(exc, ContextWindowError) or billed and exc.context_overflow:
                    stop = "context_limit"
                log.append(
                    "context.compacted", turn=turn, covers_through_turn=turn - 1,
                    trigger=reason, status=stop, input_tokens_before=count.tokens,
                    elapsed_ns=timing.compact_ns, usage=exc.usage if billed else None,
                    tokens=exc.tokens if billed else None,
                    **({"service_tier": exc.service_tier} if billed and exc.service_tier is not None else {}),
                    stop_reason=exc.stop_reason if billed else None, error=str(exc),
                )
                return None, conversation, stop, exc.tokens if billed else 0
            spent = compacted.tokens
            prepared = compacted.prepared
            after = None
            try:
                after = _checked_count(prepared, timing)
            finally:
                log.append(
                    "context.compacted", turn=turn,
                    covers_through_turn=turn - (2 if compacted.retained_tool_batch else 1),
                    retained_tool_batch=compacted.retained_tool_batch, trigger=reason,
                    status="ok" if after is not None else "recount_unavailable",
                    input_tokens_before=count.tokens,
                    input_tokens_after=after.tokens if after is not None else None,
                    elapsed_ns=timing.compact_ns, usage=compacted.usage, tokens=spent,
                    **({"service_tier": compacted.service_tier} if compacted.service_tier is not None else {}),
                    stop_reason=compacted.stop_reason,
                    window={
                        "checkpoint": asdict(compacted.conversation.checkpoint) if compacted.conversation.checkpoint else None,
                        "messages": [message_record(message, log.attachments) for message in compacted.conversation.messages],
                        **({"restored_tools": [asdict(tool) for tool in compacted.conversation.restored_tools]}
                           if compacted.conversation.restored_tools else {}),
                    },
                )
            count = after
            conversation = compacted.conversation
    except (KeyboardInterrupt, ModelError) as exc:
        elapsed = monotonic_ns() - started
        if isinstance(exc, MediaRejected) and not timing.compact_ns:
            log.append("context.checked", turn=turn, status="error", elapsed_ns=elapsed, error=str(exc))
            raise
        if isinstance(exc, KeyboardInterrupt):
            stop = "cancelled"
        elif isinstance(exc, ContextWindowError):
            stop = "context_limit"
        elif prepared is None:
            # The adapter failed to encode the request before its counter existed.
            stop = "error"
        else:
            stop = "context_count_error"
        log.append("context.checked", turn=turn, status=stop, elapsed_ns=elapsed, error=str(exc))
        return None, conversation, stop, spent

    elapsed = monotonic_ns() - started
    stop = "ok" if count.tokens <= allowed else "context_limit"
    log.append(
        "context.checked", turn=turn, status=stop, source="provider", input_tokens=count.tokens,
        **count.diagnostics,
        allowed_input_tokens=allowed, reserved_output_tokens=prepared.output_tokens,
        context_window_tokens=limits.window_tokens, elapsed_ns=elapsed,
    )
    return (prepared if stop == "ok" else None), conversation, stop, spent


def _checked_count(prepared: PreparedTurn[ModelReply], timing: _ContextTiming) -> InputCount:
    """Reject incomplete token counts rather than admitting an unmeasured request."""
    if prepared.count_input is None:
        raise ModelError("A compacted request requires a provider token counter.")
    started = monotonic_ns()
    try:
        count = prepared.count_input()
    finally:
        timing.count_ns += monotonic_ns() - started
    if type(count.tokens) is not int or count.tokens < 0:
        raise ModelError("The token counter did not return a nonnegative integer.")
    if count.compaction_tokens is not None and (
        type(count.compaction_tokens) is not int or count.compaction_tokens < 0
    ):
        raise ModelError("The token counter did not return a valid compaction input count.")
    return count


def _record_timing(
    log: EventLog,
    turn: int,
    started: int,
    context_timing: _ContextTiming,
    *,
    model_ns: int = 0,
    tool_ns: int = 0,
    approval_ns: int = 0,
    first_output_ns: int | None = None,
    first_text_ns: int | None = None,
    display_ns: int = 0,
) -> None:
    """Split a turn into its four parts and keep the approval wait apart from them.

    `total_ns = model_ns + tool_ns + context_ns + harness_ns`, where
    `harness_ns` is the remainder spent in the harness. Time waiting for the
    user to answer an approval prompt is left out of the total and recorded on
    its own as `approval_ns`, so the statistics do not depend on how quickly
    someone answers. The turn's wall-clock time is `total_ns + approval_ns`.
    """
    total_ns = monotonic_ns() - started - approval_ns
    context_ns = context_timing.count_ns + context_timing.compact_ns
    log.append(
        "turn.finished", turn=turn, total_ns=total_ns, model_ns=model_ns, tool_ns=tool_ns,
        harness_ns=total_ns - model_ns - tool_ns - context_ns, context_ns=context_ns,
        approval_ns=approval_ns,
        count_ns=context_timing.count_ns, compact_ns=context_timing.compact_ns,
        first_output_ns=first_output_ns,
        after_first_output_ns=model_ns - first_output_ns if first_output_ns is not None else None,
        first_text_ns=first_text_ns, display_ns=display_ns,
    )
