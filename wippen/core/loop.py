"""Own one conversation, authorize model turns, and dispatch completed calls."""

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal
from functools import wraps
from itertools import count
from pathlib import Path
from time import monotonic_ns
from typing import Protocol

from .context import CompactedTurn, ContextLimits, ContextMeter, ContextPolicy, InputCount, PreparedTurn
from .compaction import compact_context, count_with_retries
from .cost import SharedCostAllowance
from .events import EventLog
from .inbox import InboxError, rendered
from .manual_compaction import ManualCompaction, check_plan
from .output_masking import mask_context
from .media_submission import omit_unhandled_tool_media, recover_rejected_media
from .messages import (
    FINAL_TURN, ContextWindowError, Conversation, MediaRejected, ModelError, ModelReply,
    Message, RetryableModelError, ToolCall, ToolMessage, ToolResult, UserMessage, message_record,
)
from .retries import billing_failure, retry_delay, wait_for_retry
from .file_checkpoints import FileCheckpoints
from .tool_batches import (
    REPEATED_TOOL_FAILURE, ContinueAfterFailure, ToolFailureStreak, execute_tool_batch, record_skipped,
)
from .tool_registry import ToolApproval, ToolDefinition, ToolRegistry


@dataclass
class _ContextTiming:
    """Wall time inside remote context operations, including unsuccessful calls."""

    count_ns: int = 0
    compact_ns: int = 0
    input_error: str | None = None


class DeferredTools(Protocol):
    @property
    def active(self) -> bool: ...

    @property
    def deferred_definitions(self) -> tuple[ToolDefinition, ...]: ...

    def resolve_call(self, call: ToolCall, available: set[str]) -> tuple[ToolResult | None, ToolDefinition | None]: ...


class ModelSession:
    """An adapter encodes a snapshot supplied by the loop."""

    tools: Sequence[dict] = ()
    compaction_file_reader: Callable[[str], str | None] | None = None
    tool_loading: DeferredTools | None = None
    compact_window: Callable[[Conversation, int, str | None], CompactedTurn[ModelReply]] | None = None

    def sent_tools(self, conversation: Conversation) -> tuple[dict, ...]:
        """The declarations that a request for this window carries outside its messages and checkpoint.

        A compacted window declares its restored tools again. An adapter whose
        checkpoint already delivers them overrides this.
        """
        return (*self.tools, *(
            {"name": tool.name, "description": tool.description, "parameters": tool.parameters}
            for tool in conversation.restored_tools
        ))

    def checkpoint_user_texts(self, conversation: Conversation) -> tuple[str, ...]:
        """Expose any visible user text already included in the provider checkpoint."""
        return ()

    def maskable_suffix(self, conversation: Conversation) -> int | None:
        """Return the first message eligible for local edits, if the adapter can preserve its native state."""
        return None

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

    def prepare_handoff(self, conversation: Conversation) -> PreparedTurn[ModelReply]:
        return self.prepare(conversation, allow_tools=False)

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
    input_withdrawn: bool = False
    rejected_media: MediaRejected | None = None


def _report_audit(result: ModelReply | ModelError | KeyboardInterrupt) -> dict:
    """Keep refused reports for the lead without putting a rejected batch in model history."""
    if isinstance(result, KeyboardInterrupt) or not result.refused_calls:
        return {}
    reports = [arguments for name, arguments in result.refused_calls if name == "report_task"]
    return {"refused_reports": reports} if reports else {}


def _stop_children_on_error(operation):
    @wraps(operation)
    def guarded(session, log, workdir, **options):
        try:
            return operation(session, log, workdir, **options)
        except BaseException:
            # A terminal can recover from an interrupt and reuse this same writer.
            if log.write_failed:
                log.agents.shutdown()
            else:
                log.agents.collect(drain=True, cancel=True)
            raise
    return guarded


@_stop_children_on_error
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
    max_cost: Decimal | None = None,
    on_text: Callable[[str], None],
    context_policy: ContextPolicy = ContextPolicy(),
    registry: ToolRegistry,
    approve_tool: Callable[[ToolCall], ToolApproval] | None = None,
    continue_after_failure: ContinueAfterFailure | None = None,
    should_cancel: Callable[[], bool] | None = None,
    on_usage: Callable[[int], None] | None = None,
    final_turn_prompt: str = FINAL_TURN,
    context_meter: ContextMeter | None = None,
    context_prefix: str = "",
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
    last_message = conversation.messages[-1] if conversation.messages else None
    protected_input = last_message if isinstance(last_message, UserMessage) and last_message.kind == "input" else None
    new_user = protected_input if input_sequence is not None else None
    active_input = conversation.latest_input()
    model_error = None
    rejected_media = None
    tool_loading = session.tool_loading
    meter = context_meter if context_meter is not None else ContextMeter()
    overflow_retried = False
    overflow_turn = None
    start_cost = log.cost
    checkpoints = FileCheckpoints(
        log, input_sequence,
        lambda: bool(registry.output_directory_allowed and registry.output_directory_allowed(log.path.parent)),
    ) if input_sequence is not None else None
    # Attempts that failed before any output and were retried. Their charge is
    # recorded as unknown, but they do not stop a cost-limited message.
    retried_unpriced = 0
    failure_streak = ToolFailureStreak()

    def over_budget() -> bool:
        return token_budget is not None and tokens >= token_budget

    def account(count: int | None) -> int | None:
        nonlocal tokens
        if type(count) is not int or count < 0:
            return None
        tokens += count
        if on_usage is not None:
            on_usage(tokens)
        return count

    def failed_usage(exc: BaseException) -> dict:
        report = getattr(exc, "reported_usage", None)
        if report is None:
            billing = billing_failure(exc) if first_output_ns is None else "unknown"
            return {"usage": None, "tokens": None, "billing": billing}
        return {"usage": report.usage, "tokens": account(report.tokens),
                **({"service_tier": report.service_tier} if report.service_tier is not None else {})}

    def cost_stop() -> str | None:
        nonlocal model_error
        if max_cost is None:
            return None
        current = log.cost
        if current.unpriced_calls - retried_unpriced > start_cost.unpriced_calls:
            model_error = "The cost of a call in this message is unknown. The USD budget cannot be enforced."
            return "error"
        if current.known_usd - start_cost.known_usd >= max_cost:
            return "cost_limit"
        return None

    def recover_overflow(allow_tools: bool, current: PreparedTurn[ModelReply] | None) -> bool:
        """One bounded recovery per input, while no rejected output has been admitted."""
        nonlocal conversation, tokens, overflow_retried, overflow_turn, model_error, input_error
        if overflow_retried or over_budget() or cost_stop() or current is None:
            return False
        overflow_retried = True
        overflow_turn = logical_turn
        # A bound tool-batch operation needs the full unedited input. If
        # it has no alternate entry point, a count rejection cannot fit it.
        if current.compact is not None and session.compact_window is None:
            return False
        compacted = compact_context(
            session, conversation, log, turn=turn, trigger="overflow",
            before=meter.estimate(conversation, session.sent_tools(conversation), context_prefix),
            allowed_input=context_limits.allowed_input(context_limits.reserve(current.output_tokens)
                                                       if current.send_at_limit else current.output_tokens),
            hard_input_limit=context_limits.hard_input_limit(), should_cancel=should_cancel,
            limits=context_limits, active_input=active_input,
            estimate=lambda window: meter.estimate(window, session.sent_tools(window), context_prefix),
            allow_tools=allow_tools, budget=None if token_budget is None else token_budget - tokens,
            protected=protected_input, recount=False,
        )
        tokens += compacted.tokens
        if compacted.tokens and on_usage is not None:
            on_usage(tokens)
        context_timing.compact_ns += compacted.elapsed_ns
        context_timing.count_ns += compacted.count_ns
        conversation = compacted.conversation
        if compacted.status == "ok":
            meter.compacted(conversation, compacted.input_tokens)
        if compacted.error and compacted.status == "context_limit":
            input_error = compacted.error
        model_error = compacted.error or model_error
        return compacted.status == "ok" and not over_budget() and cost_stop() is None

    def deliver(*, steers_only: bool = False) -> None:
        nonlocal conversation, protected_input, active_input
        if not log.inbox.path.exists():
            return
        limit = context_limits.allowed_input(context_limits.reserve(context_limits.max_output_tokens or 1024))
        available = limit - 32 - meter.estimate(conversation, session.sent_tools(conversation), context_prefix)
        entries = log.inbox.select(idle=False, byte_limit=max(0, available) * 3, steers_only=steers_only)
        if entries:
            message = UserMessage(rendered(entries))
            session.validate_input(message)
            log.inbox.commit(entries, turn=next_turn, wake=waking_child)
            conversation = conversation.append(message)
            # Deliveries follow an accepted reply, so no new input is still withdrawable.
            protected_input = message
            if any(row.user for row in entries):
                active_input = "\n".join(row.text for row in entries if row.user)

    def steer_before_wait() -> bool:
        nonlocal delivery_error
        # During a budget drain, keep servicing corrections at the completed
        # batch boundary. Mail alone should never consume this opportunity.
        try:
            deliver(steers_only=True)
        except (InboxError, ModelError) as exc:
            delivery_error = str(exc)
            return False
        return True

    # A metadata-attributed rejection did not produce a model decision. Give its
    # corrected continuation a distinct audit turn, with the same tool/limit policy.
    logical_turn = 1
    waking_child = False
    bounded = token_budget is not None or max_cost is not None
    delivery_error = None
    for next_turn in count(first_turn):
        after_tools = logical_turn > 1 and isinstance(conversation.messages[-1], ToolMessage)
        child_usage = log.agents.collect(drain=bounded, cancelled=should_cancel,
                                         before_wait=steer_before_wait if bounded and after_tools else None)
        tokens += child_usage
        if child_usage and on_usage:
            on_usage(tokens)
        if delivery_error is not None:
            stop_reason, model_error = "error", delivery_error
            break
        if over_budget():
            stop_reason = "token_budget"
            break
        if (limit := cost_stop()) is not None:
            stop_reason = limit
            break
        if max_turns is not None and logical_turn > max_turns:
            break
        if should_cancel is not None and should_cancel():
            stop_reason = "cancelled"
            break
        # No steering between a call and its result, or inside a retry. A new
        # input's first request carries only that input, so a refusal can still
        # withdraw it and compaction keeps it as the protected request. Pending
        # mail waits for the first paired tool boundary or the next idle wake.
        eligible = waking_child or (logical_turn > 1 and isinstance(conversation.messages[-1], ToolMessage))
        if eligible:
            try:
                deliver()
            except (InboxError, ModelError) as exc:
                stop_reason, model_error = "error", str(exc)
                break
        waking_child = False
        turn = next_turn
        turn_started = monotonic_ns()
        last_turn = max_turns is not None and logical_turn == max_turns
        log.append("turn.started", turn=turn, allow_tools=not last_turn)
        context_timing = _ContextTiming()

        def adopt(window: Conversation) -> None:
            # A logged window change holds even if counting the new request
            # then raises, so media recovery edits the window the log has.
            nonlocal conversation
            conversation = window

        try:
            prepared, conversation, context_stop, compaction_tokens = _prepare_turn(
                session, log, turn, conversation, not last_turn, context_limits, context_policy, context_timing,
                logical_turn=logical_turn, meter=meter, prefix=context_prefix, protected=protected_input,
                budget=None if token_budget is None else token_budget - tokens,
                compact_now=logical_turn != overflow_turn, should_cancel=should_cancel, active_input=active_input,
                adopt=adopt,
            )
        except MediaRejected as exc:
            stop_reason, conversation = recover_rejected_media(
                exc, conversation, log, turn, submitted_user=new_user, new_results=new_results,
                delivery=protected_input if new_user is None else None,
            )
            _record_timing(log, turn, turn_started, context_timing)
            if stop_reason == "input_refused":
                input_error = str(exc)
            elif stop_reason == "error":
                model_error = str(exc)
                rejected_media = exc
            if stop_reason == "retry_tool_media":
                continue
            break
        tokens += compaction_tokens
        if compaction_tokens and on_usage is not None:
            on_usage(tokens)
        cancel_requested = should_cancel is not None and should_cancel()
        limit = cost_stop()
        if context_stop != "ok" or over_budget() or cancel_requested or limit:
            input_error = context_timing.input_error or input_error
            stop_reason = "cancelled" if cancel_requested else limit or ("token_budget" if over_budget() else context_stop)
            if stop_reason == "context_limit" and recover_overflow(not last_turn, prepared):
                _record_timing(log, turn, turn_started, context_timing)
                continue
            if stop_reason == "context_limit":
                stop_reason = cost_stop() or ("token_budget" if over_budget() else stop_reason)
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

        model_started = monotonic_ns()
        attempt = 1
        recovered_output = False
        attempt_open = False
        attempt_started = model_started
        try:
            while True:
                if should_cancel is not None and should_cancel():
                    raise KeyboardInterrupt
                log.append("model.started", turn=turn, attempt=attempt, max_output_tokens=prepared.output_tokens)
                attempt_open = True
                attempt_started = monotonic_ns()
                try:
                    reply = prepared.send(mark_output, show)
                    break
                except RetryableModelError as exc:
                    delay = retry_delay(exc, attempt)
                    provisional = exc.provisional_output and first_output_ns is not None and first_text_ns is None
                    if delay is None or recovered_output or (first_output_ns is not None and not provisional):
                        raise
                    # No recovery after provisional output under a budget. A
                    # metered failure also spends budget even before output.
                    if provisional and attempt != 1:
                        raise
                    metered = getattr(exc, "reported_usage", None) is not None
                    if (provisional or metered) and (token_budget is not None or max_cost is not None):
                        raise
                    log.append(
                        "model.finished", turn=turn, attempt=attempt, stop_reason=None, normalized_stop_reason="error",
                        message=None, partial_text="", error=str(exc), **failed_usage(exc),
                        elapsed_ns=monotonic_ns() - attempt_started, first_text_ns=None,
                        first_output_ns=first_output_ns - (attempt_started - model_started) if provisional else None,
                        **({"provisional_output": True} if provisional else {}),
                        **_report_audit(exc),
                        **({"stream_error": exc.stream_error} if exc.stream_error else {}),
                        **({"transport_cause": exc.transport_cause} if exc.transport_cause is not None else {}),
                    )
                    attempt_open = False
                    recovered_output = provisional
                    first_output_ns = None
                    if should_cancel is not None and should_cancel():
                        # A cancelled run, such as a child past its deadline,
                        # sends no retry, so it records none.
                        raise KeyboardInterrupt
                    if not exc.http_rejected and not metered:
                        retried_unpriced += 1
                    if cost_stop():
                        raise ModelError(model_error or "The cost limit was reached.") from exc
                    wait_for_retry(delay, should_cancel, log, turn=turn, attempt=attempt + 1,
                                   error_class=exc.kind, transport_cause=exc.transport_cause)
                    attempt += 1
        except (KeyboardInterrupt, ModelError) as exc:
            model_ns = monotonic_ns() - model_started - display_ns
            if isinstance(exc, KeyboardInterrupt):
                stop = "cancelled"
            elif isinstance(exc, ContextWindowError):
                stop = "context_limit"
            else:
                stop = "error"
                model_error = str(exc)
            if attempt_open:
                cause = exc.transport_cause if isinstance(exc, RetryableModelError) else None
                stream_error = exc.stream_error if isinstance(exc, ModelError) else None
                log.append(
                    "model.finished", turn=turn, attempt=attempt, stop_reason=None, normalized_stop_reason=stop,
                    message=None, partial_text="".join(displayed_text), error=str(exc), **failed_usage(exc),
                    **_report_audit(exc),
                    elapsed_ns=monotonic_ns() - attempt_started - display_ns,
                    first_output_ns=first_output_ns - (attempt_started - model_started) if first_output_ns is not None else None,
                    first_text_ns=first_text_ns - (attempt_started - model_started) if first_text_ns is not None else None,
                    **({"transport_cause": cause} if cause is not None else {}),
                    **({"stream_error": stream_error} if stream_error else {}),
                )
            if isinstance(exc, MediaRejected) and first_output_ns is None:
                stop, conversation = recover_rejected_media(
                    exc, conversation, log, turn, submitted_user=new_user, new_results=new_results,
                    delivery=protected_input if new_user is None else None,
                )
                if stop == "input_refused":
                    input_error = str(exc)
                elif stop == "error":
                    model_error = str(exc)
                    rejected_media = exc

            stop_reason = stop
            if first_output_ns is not None:
                new_user = None
                protected_input = None
            if stop_reason == "context_limit" and first_output_ns is None and recover_overflow(not last_turn, prepared):
                _record_timing(log, turn, turn_started, context_timing, model_ns=model_ns)
                continue
            if stop_reason == "context_limit":
                stop_reason = cost_stop() or ("token_budget" if over_budget() else stop_reason)
        else:
            meter.observe(conversation, reply.input_tokens)
            model_ns = monotonic_ns() - model_started - display_ns
            reported_tokens = account(reply.tokens)
            message = reply.message
            rejected = reply.stop_reason == "context_limit" and first_output_ns is None and not (message.text or message.calls)
            # The model's stop reason and the harness's eventual stop reason
            # can differ, such as when the last requested turn ends normally.
            log.append(
                "model.finished",
                turn=turn,
                attempt=attempt,
                stop_reason=reply.provider_stop_reason,
                normalized_stop_reason=reply.stop_reason,
                provider_detail=reply.provider_detail,
                usage=reply.usage,
                input_tokens=reply.input_tokens,
                **({"service_tier": reply.service_tier} if reply.service_tier is not None else {}),
                tokens=reported_tokens,
                message=message_record(message) if reply.replayable and not rejected else None,
                **_report_audit(reply),
                **({"partial_text": message.text} if not reply.replayable and message.text else {}),
                context_edits=reply.context_edits,
                elapsed_ns=monotonic_ns() - attempt_started - display_ns,
                first_output_ns=first_output_ns - (attempt_started - model_started) if first_output_ns is not None else None,
                first_text_ns=first_text_ns - (attempt_started - model_started) if first_text_ns is not None else None,
            )
            if rejected:
                stop_reason = "context_limit"
                recovered = recover_overflow(not last_turn, prepared)
                stop_reason = cost_stop() or ("token_budget" if over_budget() else stop_reason)
                _record_timing(log, turn, turn_started, context_timing, model_ns=model_ns)
                if recovered:
                    continue
                break
            new_user, new_results = None, {}
            protected_input = None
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
            if reply.replayable:
                if last_turn:
                    # The note preceded this reply in the request. Keep it in the
                    # conversation so a later request repeats the same prefix.
                    conversation = conversation.append(UserMessage(final_turn_prompt, kind="final_turn"))
                conversation = conversation.append(message)
            # A tool result is useful only if another model request can follow.
            # A finished answer keeps its own stop reason, as with the token budget.
            if stop == "tool_use":
                stop = cost_stop() or stop
            if stop == "tool_use" and not last_turn and not over_budget():
                loaded_names = {definition.name for definition in conversation.loaded_tool_definitions()}
                intercepted = (tool_loading.resolve_batch(message.calls, loaded_names)
                               if tool_loading is not None and tool_loading.active else {})

                def resolve(call: ToolCall) -> ToolResult | None:
                    return intercepted.get(call.id, (None, None))[0]

                def normalize(result: ToolResult, earlier: Sequence[ToolResult]) -> ToolResult:
                    return session.normalize_tool_result_in_window(result, conversation, earlier)

                allowance = SharedCostAllowance(max_cost - (log.cost.known_usd - start_cost.known_usd)) if max_cost is not None else None
                batch = execute_tool_batch(
                    message.calls, registry, log, turn, approve=approve_tool, resolve=resolve,
                    normalize_result=normalize,
                    available_tokens=None if token_budget is None else token_budget - tokens,
                    cost_allowance=allowance, cost_stop=cost_stop if max_cost is not None else None,
                    should_cancel=should_cancel, checkpoints=checkpoints, failure_streak=failure_streak,
                    continue_after_failure=continue_after_failure,
                )
                new_results = batch.media_sequences
                tool_ns = batch.elapsed_ns
                approval_ns = batch.approval_ns
                tokens += batch.child_tokens
                if batch.child_tokens and on_usage is not None:
                    on_usage(tokens)
                if batch.cancelled:
                    stop = "cancelled"
                elif batch.stopped_after_repetition:
                    stop = REPEATED_TOOL_FAILURE
                else:
                    stop = cost_stop() or ("token_budget" if over_budget() else stop)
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
            if log.agents.parent is not None:
                # Settle this child's own background work before it decides
                # to close, so a result that arrives late can still wake it.
                child_usage = log.agents.collect(drain=True, cancel=stop_reason == "cancelled", cancelled=should_cancel)
                tokens += child_usage
                if child_usage and on_usage:
                    on_usage(tokens)
                waking_child = log.agents.wake_child(allowed=stop_reason == "end_turn" and not last_turn)
                if waking_child:
                    logical_turn += 1
                    continue
            break

    child_usage = log.agents.collect(drain=True, cancel=stop_reason == "cancelled", cancelled=should_cancel)
    tokens += child_usage
    if child_usage and on_usage:
        on_usage(tokens)
    if log.agents.parent is None and (problems := log.agents.take_problems()):
        # The work and its charge are durable, but the user should know a
        # result was not announced. A child's problems arrive here when it closes.
        model_error = " ".join(filter(None, (model_error, *problems)))
    if stop_reason == "end_turn" and should_cancel is not None and should_cancel():
        stop_reason = "cancelled"
    withdrawn = stop_reason == "input_refused" or (stop_reason == "context_limit" and new_user is not None)
    if withdrawn and stop_reason == "context_limit":
        input_error = input_error or model_error or "This input does not fit in the model's context window after checking for compaction."
    return RunResult(answer, stop_reason, tokens, conversation, turn, input_error, model_error, withdrawn, rejected_media)


def _prepare_turn(
    session: ModelSession,
    log: EventLog,
    turn: int,
    conversation: Conversation,
    allow_tools: bool,
    limits: ContextLimits,
    policy: ContextPolicy,
    timing: _ContextTiming,
    *,
    logical_turn: int,
    meter: ContextMeter,
    prefix: str,
    protected: UserMessage | None,
    budget: int | None,
    compact_now: bool,
    should_cancel: Callable[[], bool] | None,
    active_input: str | None,
    adopt: Callable[[Conversation], None],
) -> tuple[PreparedTurn[ModelReply] | None, Conversation, str, int]:
    """Estimate first, count only near the limit, and admit the exact next request."""
    started = monotonic_ns()
    spent = 0
    prepared = None
    count = None
    try:
        prepared = session.prepare(conversation, allow_tools=allow_tools)
        reserve = limits.reserve(prepared.output_tokens) if prepared.send_at_limit else prepared.output_tokens
        allowed = limits.allowed_input(reserve)
        estimated = meter.estimate(conversation, session.sent_tools(conversation), prefix)
        source = "estimate"
        input_tokens = estimated
        # Start counting a tenth of the usable window before the compaction
        # threshold. An explicit turn trigger always requests an exact count.
        near = estimated >= max(1, policy.threshold(allowed) - max(1, allowed // 10))
        forced = policy.compact_after_turn == logical_turn - 1
        if near and compact_now and (start := session.maskable_suffix(conversation)) is not None:
            # Only a complete batch forms a durable recovery point. The next
            # request can use this replacement even if the reply is interrupted.
            if conversation.messages and isinstance(conversation.messages[-1], ToolMessage):
                estimate = lambda window: meter.estimate(window, session.sent_tools(window), prefix)
                masked = mask_context(conversation, log, start=start, turn=turn, estimate=estimate)
                if masked is not conversation:
                    conversation = masked
                    adopt(masked)
                    prepared = session.prepare(conversation, allow_tools=allow_tools)
                    input_tokens = estimate(conversation)
                    meter.observe(conversation, input_tokens)
                    near = input_tokens >= max(1, policy.threshold(allowed) - max(1, allowed // 10))
        if prepared.count_input is not None and (near or forced):
            count = _checked_count(prepared, timing, log, turn, should_cancel)
            input_tokens, source = count.tokens, "provider"
            meter.observe(conversation, input_tokens)
        threshold = allowed if prepared.count_input is not None else allowed * 95 // 100
        reason = policy.reason(logical_turn, input_tokens, allowed, allow_tools=allow_tools)
        operation = None
        if conversation.messages and isinstance(conversation.messages[-1], ToolMessage):
            operation = prepared.compact
        raw_input = (count.compaction_tokens if count.compaction_tokens is not None else count.tokens) if count else input_tokens
        baseline = meter.last_compaction_tokens
        if reason == "automatic" and baseline is not None and input_tokens - baseline < policy.cooldown(allowed):
            reason = None
        if compact_now and reason is not None:
            replacement = compact_context(
                session, conversation, log, turn=turn, trigger=reason, before=input_tokens, allowed_input=allowed,
                allow_tools=allow_tools, budget=budget, protected=protected, operation=operation,
                raw_input=raw_input, hard_input_limit=limits.hard_input_limit(), should_cancel=should_cancel,
                limits=limits, active_input=active_input,
                estimate=lambda window: meter.estimate(window, session.sent_tools(window), prefix),
                recount=prepared.count_input is not None and protected is None,
            )
            timing.compact_ns += replacement.elapsed_ns
            timing.count_ns += replacement.count_ns
            spent = replacement.tokens
            conversation = replacement.conversation
            if replacement.input_tokens is not None:
                meter.compacted(conversation, replacement.input_tokens)
            if replacement.status not in {"ok", "unavailable"}:
                if replacement.error:
                    if replacement.status == "context_limit":
                        timing.input_error = replacement.error
                    log.append("context.checked", turn=turn, status=replacement.status, error=replacement.error,
                               elapsed_ns=monotonic_ns() - started)
                return prepared, conversation, replacement.status, spent
            if replacement.status == "ok":
                prepared = replacement.prepared
                if replacement.input_tokens is not None:
                    input_tokens = replacement.input_tokens
                    source = "provider" if replacement.measured else "estimate"
                else:
                    input_tokens, source = meter.estimate(conversation, session.sent_tools(conversation), prefix), "estimate"
                count = None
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
            stop = "error"
        else:
            stop = "context_count_error"
        log.append("context.checked", turn=turn, status=stop, elapsed_ns=elapsed, error=str(exc))
        return prepared, conversation, stop, spent

    stop = "ok" if input_tokens <= threshold else "context_limit"
    prepared = prepared.with_output_limit(limits.fit_output(prepared.output_tokens, input_tokens, measured=source == "provider"))
    log.append(
        "context.checked", turn=turn, status=stop, source=source, input_tokens=input_tokens,
        **(count.diagnostics if count is not None else {}),
        allowed_input_tokens=allowed, reserved_output_tokens=reserve, max_output_tokens=prepared.output_tokens,
        context_window_tokens=limits.window_tokens, elapsed_ns=monotonic_ns() - started,
    )
    return prepared, conversation, stop, spent


def _checked_count(prepared: PreparedTurn[ModelReply], timing: _ContextTiming, log: EventLog, turn: int,
                   should_cancel: Callable[[], bool] | None) -> InputCount:
    """Reject incomplete token counts rather than admitting an unmeasured request."""
    if prepared.count_input is None:
        raise ModelError("A compacted request requires a provider token counter.")
    started = monotonic_ns()
    try:
        count = count_with_retries(prepared.count_input, log, turn, should_cancel)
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
