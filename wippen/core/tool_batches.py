"""Run a tool batch while the session remains the sole event writer."""

from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, as_completed, wait
from contextvars import copy_context
from dataclasses import asdict, dataclass, field, replace
from queue import Empty, SimpleQueue
from threading import Event, Lock
from time import monotonic_ns

from .cost import SessionCost, SharedCostAllowance
from .events import EventLog
from .file_checkpoints import FileCheckpoints
from .file_versions import FileTracking, FileVersion
from .saved_outputs import OutputStore, SavedOutput
from .messages import ToolCall, ToolResult, result_record
from .tool_registry import (
    ExecutionFailure, HookDecision, ToolApproval, ToolBudget, ToolContext, ToolRegistry, ToolInterrupted, call_identity,
)

MAX_READ_WORKERS = 8
ToolSchedule = tuple[tuple[int, ...], ...]
Planner = Callable[[Sequence[ToolCall], Sequence[bool]], ToolSchedule]
REPEATED_TOOL_FAILURE = "repeated_tool_failure"
REPEATED_FAILURE_LIMIT = 3


@dataclass(frozen=True)
class RepeatedFailure:
    """What the user decides about at the limit."""

    call: ToolCall
    # The last result: a tool error, or the refusal text.
    result: ToolResult
    count: int
    # For a refused call, who refused it, such as "by a hook".
    refused_by: str | None = None


# Asked at the limit. True continues the input; False, or any exception, stops it.
ContinueAfterFailure = Callable[[RepeatedFailure], bool]


def _counts_as_failure(result: ToolResult, invocation: "_Invocation") -> bool:
    """Whether a result extends a run of identical failures.

    Tool errors count: an unknown tool, invalid arguments, a missing file,
    an error the tool raised or an MCP server reported, a command timeout
    or a command that could not start. So do automatic refusals: a
    permission rule, a hook, or no one able to approve. A person's own
    denial does not count; that person is there to decide. A shell command
    that exits nonzero returns an ordinary result, so polling with a
    command that fails until something is ready never counts.
    """
    if not result.is_error or invocation.result is None:
        return False
    decision = invocation.decision
    return decision is None or decision.approved or decision.by != "user"


def _refused_by(decision: ToolApproval | None) -> str | None:
    """Name who refused an automatically denied call, for the person who must decide."""
    if decision is None or decision.approved:
        return None
    if decision.by == "hook":
        return "by a hook"
    if decision.error:
        return "because the approval prompt failed"
    admission = decision.admission
    if admission is not None and admission.effect in ("ask", "human"):
        return "because no one could approve it"
    if admission is not None and admission.source == "deny_rule":
        return "by a permission rule"
    return "by the permission policy"


@dataclass
class ToolFailureStreak:
    """Carry one consecutive failure count across tool batches in this input."""

    key: tuple[str, str] | None = None
    count: int = 0
    # Background children settle between batches. Each settlement is the
    # outcome of its launch call, and the next batch counts them in order.
    settled: list[tuple[ToolCall, ToolResult]] = field(default_factory=list)

    identity = staticmethod(call_identity)

    def observe(self, key: tuple[str, str], failed: bool) -> bool:
        if failed:
            self.count = self.count + 1 if self.key == key else 1
            self.key = key
        else:
            self.key, self.count = None, 0
        return self.count == REPEATED_FAILURE_LIMIT

    def report_later(self, call: ToolCall) -> Callable[[ToolResult], None]:
        return lambda outcome: self.settled.append((call, outcome))


def _background_launch(registry: ToolRegistry, call: ToolCall) -> bool:
    return (registry.is_child_call(call.name) and isinstance(call.arguments, dict)
            and bool(call.arguments.get("background")))


def _can_overlap(registry: ToolRegistry, call: ToolCall) -> bool:
    # A foreground writer can hold the shared lease throughout a shell command.
    # Background admission also belongs to the session writer.
    if registry.is_child_call(call.name) and isinstance(call.arguments, dict):
        if "assignment" in call.arguments or call.arguments.get("background") or call.arguments.get("access") == "write":
            return False
    return registry.can_run_concurrently(call.name)


def _duplicate_reads(registry: ToolRegistry, calls: Sequence[ToolCall]) -> set[str]:
    """Suppress only exact fresh investigations within a contiguous run of reads."""
    seen = set()
    duplicates = set()
    for call in calls:
        args = call.arguments
        if not (registry.is_child_call(call.name) and isinstance(args, dict)
                and args.keys() <= {"task", "access", "background", "review"}
                and isinstance(args.get("review", False), bool)
                and args.get("access") == "read" and args.get("background", False) is False
                and isinstance(args.get("task"), str) and args["task"]):
            seen.clear()
            continue
        key = (call.name, args["task"], args.get("review", False))
        if key in seen:
            duplicates.add(call.id)
        seen.add(key)
    return duplicates


def _ask_to_continue(
    log: EventLog, turn: int, failure: RepeatedFailure, continue_after_failure: ContinueAfterFailure | None,
) -> tuple[bool, int]:
    """Ask at the limit and record the decision. Returns it and the time the prompt took."""
    started = monotonic_ns()
    prompt_error = None
    try:
        continued = continue_after_failure is not None and continue_after_failure(failure)
    except KeyboardInterrupt:
        continued = False
    except Exception as exc:
        # Like an approval prompt, a prompt that cannot answer
        # fails closed. Keep only the exception type.
        continued = False
        prompt_error = f"The prompt failed ({type(exc).__name__})."
    waited = monotonic_ns() - started
    # The decision is durable before the skipped results it explains.
    log.append("tool.repeat_failure", turn=turn, call_id=failure.call.id, name=failure.call.name,
               failures=failure.count, decision="continue" if continued else "stop",
               source="user" if continue_after_failure is not None else "unattended",
               **({"error": prompt_error} if prompt_error else {}))
    return continued, waited


def plan_tool_groups(calls: Sequence[ToolCall], read_only: Sequence[bool]) -> ToolSchedule:
    """Split one batch of tool calls into groups that run one after another.

    `calls` are the calls the model made in one reply, in the order it made
    them. `read_only[i]` says whether call `i` may run at the same time as
    others: the executor sets it when the tool is read-only and also safe to
    run on a worker thread (`ToolRegistry.can_run_concurrently`). A tool such
    as `update_todos` reads nothing from disk but changes session state, so
    it is not safe to run in parallel and gets `False`.

    The result is a tuple of groups, each a tuple of call indices. Groups run
    in order. The calls inside a group of several run in parallel; a group of
    one runs alone. The executor checks that every index appears exactly once
    and in order, and that only flagged calls share a group.

    The rules:

    1. Consecutive flagged calls share one group, so independent reads (for
       example reading three files the model asked for together) overlap
       instead of waiting for each other.
    2. Every other call is a group of its own. It acts as a barrier: the reads
       before it finish before it starts, and the reads after it start only
       when it is done. A batch "read, write, read" therefore behaves as the
       model expects: the second read sees the file after the write. This is
       the ordering problem study note 01 found in the first prototype.
    3. Groups keep the model's order, and the executor returns results in
       that order too, so each result still pairs with its call.

    Example: flags (True, True, False, True) give ((0, 1), (2,), (3,)). Calls
    0 and 1 read together, call 2 runs alone after both, then call 3.
    """
    if len(calls) != len(read_only):
        raise ValueError("calls and read_only must have the same length.")
    groups: list[tuple[int, ...]] = []
    # Indices of the consecutive flagged calls seen since the last barrier.
    current_reads: list[int] = []
    for index, is_read_only in enumerate(read_only):
        if is_read_only:
            current_reads.append(index)
            continue
        # A call that must run alone closes the open group of reads first, so
        # those reads finish before it starts.
        if current_reads:
            groups.append(tuple(current_reads))
            current_reads.clear()
        groups.append((index,))
    # Reads at the end of the batch form the last group.
    if current_reads:
        groups.append(tuple(current_reads))
    return tuple(groups)


@dataclass(frozen=True)
class ToolBatchResult:
    """Ordered results, time spent executing tools, and the interruption state.

    `elapsed_ns` excludes `approval_ns`, the time spent waiting for the user to
    answer approval prompts, so tool time measures the tools themselves.
    """

    results: tuple[ToolResult, ...]
    elapsed_ns: int
    cancelled: bool
    child_tokens: int = 0
    approval_ns: int = 0
    media_sequences: dict[str, int] = field(default_factory=dict)
    stopped_after_repetition: bool = False


@dataclass
class _Invocation:
    """Actual worker timestamps and paired result used by the session writer."""

    call: ToolCall
    started_ns: int | None = None
    finished_ns: int | None = None
    result: ToolResult | None = None
    interruption: str | None = None
    child_session_id: str | None = None
    child_tokens: int | None = None
    child_cost: SessionCost | None = None
    decision: ToolApproval | None = None
    file_version: FileVersion | None = None
    failure: ExecutionFailure | None = None
    untrusted_source: str | None = None
    hooks: list[HookDecision] = field(default_factory=list)
    # Time inside this invocation spent waiting for the user's approval.
    approval_ns: int = 0
    outcome_unknown: bool = False

    saved_output: SavedOutput | None = None

    def report_output(self, output: SavedOutput) -> None:
        self.saved_output = output

    def report_child(self, session_id: str, tokens: int | None) -> bool:
        """Store child linkage and usage for the parent log writer."""
        self.child_session_id = session_id
        self.child_tokens = tokens
        return True

    def report_approval_wait(self, elapsed_ns: int) -> None:
        self.approval_ns += elapsed_ns

    def report_child_cost(self, cost: SessionCost) -> None:
        self.child_cost = cost

    def record_decision(self, log: EventLog, turn: int, decision: ToolApproval) -> None:
        self.decision = decision
        _record_approval(log, turn, self.call, decision)

    def report_untrusted(self, source: str) -> None:
        self.untrusted_source = source

    def report_execution_failure(self, failure: ExecutionFailure) -> None:
        self.failure = failure

    def report_file_version(self, version: FileVersion) -> None:
        self.file_version = version

    def report_unknown_outcome(self) -> None:
        self.outcome_unknown = True


def execute_tool_batch(
    calls: Sequence[ToolCall], registry: ToolRegistry, log: EventLog, turn: int, *,
    approve: Callable[[ToolCall], ToolApproval] | None = None,
    planner: Planner = plan_tool_groups,
    resolve: Callable[[ToolCall], ToolResult | None] | None = None,
    available_tokens: int | None = None,
    normalize_result: Callable[[ToolResult, Sequence[ToolResult]], ToolResult] | None = None,
    cost_allowance: SharedCostAllowance | None = None,
    cost_stop: Callable[[], str | None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    checkpoints: FileCheckpoints | None = None,
    failure_streak: ToolFailureStreak | None = None,
    continue_after_failure: ContinueAfterFailure | None = None,
) -> ToolBatchResult:
    """Execute ordered groups, enforcing serial barriers and pairing every outcome."""
    failure_prompt_ns = 0
    # Count background children that settled since the last batch before
    # this one can repeat their launch.
    while failure_streak is not None and failure_streak.settled:
        launch, outcome = failure_streak.settled.pop(0)
        if failure_streak.observe(failure_streak.identity(launch), outcome.is_error):
            continued, waited = _ask_to_continue(
                log, turn, RepeatedFailure(launch, outcome, failure_streak.count), continue_after_failure,
            )
            failure_prompt_ns += waited
            failure_streak.key, failure_streak.count = None, 0
            if not continued:
                skipped = record_skipped(log, turn, calls, f"Tool skipped: {REPEATED_TOOL_FAILURE}.")
                return ToolBatchResult(skipped, 0, False, approval_ns=failure_prompt_ns, stopped_after_repetition=True)
    eligible = tuple(_can_overlap(registry, call) for call in calls)
    duplicates = _duplicate_reads(registry, calls)
    if duplicates:
        original_resolve = resolve

        def resolve_unique(call: ToolCall) -> ToolResult | None:
            if call.id in duplicates:
                return ToolResult(call.id, "Duplicate investigation skipped. Check the earlier identical request "
                                  "in this batch or specify a distinct verification task.", True)
            return original_resolve(call) if original_resolve is not None else None

        resolve = resolve_unique
    if failure_streak is not None:
        keys = tuple(failure_streak.identity(call) for call in calls)
        previous = (failure_streak.key, *keys[:-1])
        # Repeated neighbours must complete serially so the threshold can
        # stop dispatch before a fourth invocation. Independent reads still overlap.
        eligible = tuple(can_overlap and key != before
                         for can_overlap, key, before in zip(eligible, keys, previous))
    try:
        groups = planner(calls, eligible)
    except NotImplementedError:
        groups = tuple((index,) for index in range(len(calls)))
    if (
        any(not group for group in groups)
        or tuple(index for group in groups for index in group) != tuple(range(len(calls)))
        or any(len(group) > 1 and not all(eligible[index] for index in group) for group in groups)
    ):
        raise ValueError("Tool schedule must keep order and give side effects a serial barrier.")

    outcomes = []
    media_sequences = {}
    intervals = []
    child_tokens = 0
    approval_ns = 0
    stopped_after_repetition = False
    budget = ToolBudget(available_tokens) if available_tokens is not None else None
    child_calls = max(1, sum(registry.is_child_call(call.name) and call.id not in duplicates for call in calls))
    capture_output = bool(registry.is_read_only("read_saved_output") and registry.output_directory_allowed
                          and registry.output_directory_allowed(log.path.parent))
    cancelled_by_parent = should_cancel if should_cancel is not None else lambda: False
    for group in groups:
        if cancelled_by_parent():
            outcomes.extend(record_skipped(log, turn, calls[group[0]:], "Run cancelled before execution."))
            return ToolBatchResult(tuple(outcomes), _interval_union_ns(intervals) - approval_ns,
                                   True, child_tokens, approval_ns + failure_prompt_ns, media_sequences)
        # The preceding group has published its child charges. Apply them
        # before dispatching another group whose results need a model turn.
        limit = cost_stop() if cost_stop is not None else None
        if limit is None and budget is not None and budget.exhausted():
            limit = "token_budget"
        if limit is not None:
            outcomes.extend(record_skipped(log, turn, calls[group[0]:], f"Tool skipped: {limit}."))
            break
        if len(group) == 1:
            call = calls[group[0]]
            _started(log, turn, call)
            invocation = _Invocation(call, monotonic_ns())
            def timed_approve(proposed: ToolCall, invocation: _Invocation = invocation) -> ToolApproval:
                # Approval only happens for a call that runs alone, on this
                # thread, so its wait lies inside this call's interval and
                # overlaps no other tool.
                started = monotonic_ns()
                try:
                    return approve(proposed)
                finally:
                    invocation.approval_ns += monotonic_ns() - started

            def report_file(version: FileVersion) -> None:
                if checkpoints is not None and version.operation in {"created", "wrote"}:
                    checkpoints.written(version.path, version.sha256)
                invocation.report_file_version(version)

            context = ToolContext(log.session_id, turn, cancelled_by_parent, invocation.report_child, budget,
                                  report_child_cost=invocation.report_child_cost, cost_allowance=cost_allowance,
                                  approve_child=timed_approve if approve is not None else None,
                                  report_approval_wait=invocation.report_approval_wait, child_calls=child_calls,
                                  file_tracking=FileTracking(log.file_versions, report_file,
                                                             checkpoints.capture if checkpoints is not None else None),
                                  report_execution_failure=invocation.report_execution_failure,
                                  untrusted=log.untrusted, report_untrusted=invocation.report_untrusted,
                                  report_hook=invocation.hooks.append, output_store=log.output_store,
                                  capture_output=capture_output,
                                  report_output=invocation.report_output, tool_sequence=log.sequence,
                                  unknown_outcomes=log.unknown_outcomes,
                                  report_unknown_outcome=invocation.report_unknown_outcome,
                                  agents=log.agents, background_approval=approve, registry=registry,
                                  report_settlement=(failure_streak.report_later(call)
                                                     if failure_streak is not None else None))
            try:
                intercepted = resolve(call) if resolve is not None else None
                invocation.result = intercepted if intercepted is not None else registry.execute(
                    call, approve=timed_approve if approve is not None else None,
                    on_approval=lambda decision: invocation.record_decision(log, turn, decision),
                    context=context,
                )
            except KeyboardInterrupt as exc:
                if isinstance(exc, ToolInterrupted):
                    invocation.interruption = str(exc)
                cancelled = True
            else:
                cancelled = False
            invocation.finished_ns = monotonic_ns()
            invocations = [invocation]
        else:
            invocations, cancelled = _run_read_group(
                [calls[index] for index in group], registry, log.session_id, turn, budget, resolve, cost_allowance,
                approve, should_cancel, child_calls, agents=log.agents, file_versions=log.file_versions.copy(), untrusted=log.untrusted,
                output_store=log.output_store, capture_output=capture_output,
            )
            # Workers can only perform eligible reads and never write the log.
            for invocation in sorted(invocations, key=lambda item: item.started_ns or 0):
                if invocation.started_ns is not None:
                    _started(log, turn, invocation.call)
                    if invocation.decision is not None:
                        _record_approval(log, turn, invocation.call, invocation.decision)

        for index, invocation in zip(group, invocations):
            result, interval = _finished(log, turn, invocation, outcomes, normalize_result)
            if result.content_blocks:
                media_sequences[result.call_id] = log.sequence
            outcomes.append(result)
            if interval is not None:
                intervals.append(interval)
            child_tokens += invocation.child_tokens or 0
            approval_ns += invocation.approval_ns
            # A paired skip is neither a failed investigation nor a successful
            # execution that should reset the original investigation's streak.
            if invocation.call.id in duplicates:
                continue
            failed = _counts_as_failure(result, invocation)
            # A started background child, and a wait that only observes one,
            # report no outcome of their own. The settlement counts instead.
            deferred = not failed and (invocation.call.name == "wait_agents"
                                       or _background_launch(registry, invocation.call))
            if (not cancelled and failure_streak is not None and not deferred
                    and failure_streak.observe(keys[index], failed)):
                # The scheduler puts every call that can reach the limit in a group of one.
                continued, waited = _ask_to_continue(log, turn, RepeatedFailure(
                    invocation.call, result, failure_streak.count, _refused_by(invocation.decision),
                ), continue_after_failure)
                failure_prompt_ns += waited
                if not continued:
                    outcomes.extend(record_skipped(log, turn, calls[index + 1:], f"Tool skipped: {REPEATED_TOOL_FAILURE}."))
                    stopped_after_repetition = True
                failure_streak.key, failure_streak.count = None, 0
        if cancelled:
            outcomes.extend(record_skipped(log, turn, calls[group[-1] + 1:], "Run cancelled before execution."))
            return ToolBatchResult(
                tuple(outcomes), _interval_union_ns(intervals) - approval_ns, True, child_tokens,
                approval_ns + failure_prompt_ns, media_sequences,
            )
        if stopped_after_repetition:
            break
    return ToolBatchResult(tuple(outcomes), _interval_union_ns(intervals) - approval_ns, False, child_tokens,
                           approval_ns + failure_prompt_ns, media_sequences, stopped_after_repetition)


def _run_read_group(
    calls: Sequence[ToolCall], registry: ToolRegistry, session_id: str, turn: int,
    budget: ToolBudget | None, resolve: Callable[[ToolCall], ToolResult | None] | None,
    cost_allowance: SharedCostAllowance | None,
    approve: Callable[[ToolCall], ToolApproval] | None,
    should_cancel: Callable[[], bool] | None,
    child_calls: int,
    *,
    agents, file_versions: dict[str, str | None], untrusted: bool, output_store: OutputStore, capture_output: bool,
) -> tuple[list[_Invocation], bool]:
    """Collect read outcomes and freeze the exact started set when interrupted."""
    stop = Event()
    lock = Lock()
    invocations = [_Invocation(call) for call in calls]
    prompts = SimpleQueue()

    def cancelled():
        return stop.is_set() or (should_cancel is not None and should_cancel())

    def prompt(proposed, invocation):
        # A child can request an edit from a worker. Only the owning session
        # thread calls the terminal or unattended approval policy.
        response = Future()
        prompts.put((proposed, invocation, response))
        while not cancelled():
            try:
                return response.result(timeout=.05)
            except TimeoutError:
                if response.done():
                    # Distinguish an approval callback's TimeoutError from
                    # a polling timeout while the callback is still pending.
                    return response.result()
        raise KeyboardInterrupt

    def read(invocation: _Invocation) -> None:
        def report_child(child_id: str, tokens: int | None) -> bool:
            with lock:
                if stop.is_set():
                    return False
                return invocation.report_child(child_id, tokens)

        def report_hook(decision: HookDecision) -> None:
            with lock:
                if not stop.is_set():
                    invocation.hooks.append(decision)

        def report_output(output: SavedOutput) -> None:
            with lock:
                if not stop.is_set():
                    invocation.report_output(output)

        def report_child_cost(cost: SessionCost) -> None:
            with lock:
                if not stop.is_set():
                    invocation.report_child_cost(cost)

        with lock:
            if stop.is_set():
                return
            invocation.started_ns = monotonic_ns()
        try:
            context = ToolContext(session_id, turn, cancelled, report_child, budget, agents=agents,
                                  report_child_cost=report_child_cost, cost_allowance=cost_allowance,
                                  approve_child=(lambda call: prompt(call, invocation)) if approve is not None else None,
                                  child_calls=child_calls,
                                  file_tracking=FileTracking(file_versions, invocation.report_file_version),
                                  report_execution_failure=invocation.report_execution_failure,
                                  untrusted=untrusted, report_untrusted=invocation.report_untrusted,
                                  report_hook=report_hook, output_store=output_store, capture_output=capture_output,
                                  report_output=report_output)
            intercepted = resolve(invocation.call) if resolve is not None else None
            decisions = []
            result = intercepted if intercepted is not None else registry.execute(
                invocation.call, context=context, on_approval=decisions.append,
            )
        except KeyboardInterrupt:
            stop.set()
            raise
        with lock:
            if not stop.is_set():
                invocation.result = result
                invocation.decision = decisions[0] if decisions else None
                invocation.finished_ns = monotonic_ns()

    executor = ThreadPoolExecutor(max_workers=min(registry.worker_limit(calls, MAX_READ_WORKERS), len(calls)))
    try:
        # Each worker inherits the invoking session's settings, including its
        # provider deadline. A context cannot run in two threads at once.
        pending = {executor.submit(copy_context().run, read, invocation) for invocation in invocations}
        if approve is None and should_cancel is None:
            for future in as_completed(pending):
                future.result()
            pending.clear()
        while pending:
            if cancelled():
                raise KeyboardInterrupt
            try:
                proposed, invocation, response = prompts.get_nowait()
            except Empty:
                pass
            else:
                started = monotonic_ns()
                try:
                    try:
                        decision = approve(proposed)
                    finally:
                        invocation.approval_ns += monotonic_ns() - started
                except Exception as exc:
                    response.set_exception(exc)
                else:
                    response.set_result(decision)
                continue
            ready, pending = wait(pending, timeout=.05, return_when=FIRST_COMPLETED)
            for future in ready:
                future.result()
    except KeyboardInterrupt:
        with lock:
            stop.set()
            cancelled_at = monotonic_ns()
            snapshot = [
                replace(
                    invocation,
                    finished_ns=invocation.finished_ns or (cancelled_at if invocation.started_ns is not None else None),
                )
                for invocation in invocations
            ]
        return snapshot, True
    finally:
        executor.shutdown(wait=not stop.is_set(), cancel_futures=True)
    return invocations, False


def _approval_failure(decision: ToolApproval | None) -> str | None:
    if decision is None or decision.approved:
        return None
    if decision.error:
        return "approval_unavailable"
    return {"user": "user_denied", "hook": "hook_denied"}.get(decision.by, "policy_denied")


def _record_approval(log: EventLog, turn: int, call: ToolCall, decision: ToolApproval) -> None:
    """Only the session writer publishes decisions, including boundary denials from read workers."""
    admission = decision.admission
    fields = {}
    if admission is not None:
        fields["source"] = decision.source or admission.source
        if (rule := admission.rule) is not None:
            fields["rule"] = {"action": rule.action, "effect": rule.effect}
            if rule.resource is not None:
                fields["rule"]["resource"] = str(rule.resource)
    if decision.operation is not None:
        fields["operation"] = decision.operation
    if decision.resource is not None:
        fields["resource"] = decision.resource
    log.append(
        "tool.approval", turn=turn, call_id=call.id, name=call.name, approved=decision.approved, by=decision.by,
        **fields,
        **({"scope": decision.scope} if decision.scope is not None else {}),
        **({"reason": decision.reason} if not decision.approved and decision.reason else {}),
        **({"error": decision.error} if decision.error else {}),
    )


def _started(log: EventLog, turn: int, call: ToolCall) -> None:
    """Record a started invocation and the arguments actually submitted."""
    log.append("tool.started", turn=turn, call_id=call.id, name=call.name, arguments=call.arguments)


def _finished(
    log: EventLog, turn: int, invocation: _Invocation, earlier: Sequence[ToolResult],
    normalize_result: Callable[[ToolResult, Sequence[ToolResult]], ToolResult] | None,
) -> tuple[ToolResult, tuple[int, int] | None]:
    """Emit one result and report the interval that actually ran."""
    if invocation.started_ns is None:
        result, = record_skipped(log, turn, (invocation.call,), "Run cancelled before execution.")
        return result, None
    assert invocation.finished_ns is not None
    interval = invocation.started_ns, invocation.finished_ns
    if invocation.child_session_id is not None:
        log.append(
            "subagent.linked", turn=turn, call_id=invocation.call.id,
            child_session_id=invocation.child_session_id, tokens=invocation.child_tokens,
            cost=(invocation.child_cost or SessionCost.from_record(None)).record(),
        )
    result = invocation.result
    status = "completed"
    if result is None:
        result = ToolResult(invocation.call.id, invocation.interruption or "Run cancelled during tool execution.", True)
        status = "interrupted"
    if invocation.child_session_id is not None and not result.content_blocks:
        # An interrupted worker may never return its own answer. Preserve
        # the ID already linked by the primary session in its paired result.
        reference = f"Child session ID: {invocation.child_session_id}"
        if not result.text.endswith(reference):
            result = replace(result, text=f"{result.text}\n\n{reference}")
    if result.content_blocks and normalize_result is not None:
        # Earlier siblings are already durable, including any archive-error fallback.
        result = normalize_result(result, tuple(earlier))
    try:
        if status == "completed":
            # An interrupted call's text never showed the output, and its
            # untrusted source is not marked below, so it gets no reference.
            result = replace(result, saved_output=invocation.saved_output)
        record = result_record(result, log.attachments)
    except OSError:
        # The tool already ran. Record and return the same error without repeating it.
        result = ToolResult(invocation.call.id, "Could not archive the tool result's attachment.", True)
        record = result_record(result)
    waited = {"approval_ns": invocation.approval_ns} if invocation.approval_ns else {}
    observed = invocation.file_version
    # A read can successfully observe absence even though it returns no text.
    # Interrupted calls and errors with a content digest do not advance it.
    if status != "completed" or (result.is_error and observed is not None and observed.sha256 is not None):
        observed = None
    for hook in invocation.hooks:
        record_hook = asdict(hook)
        if hook.failure is None:
            del record_hook["failure"]
        log.append("hook.finished", turn=turn, call_id=invocation.call.id, **record_hook)
    if status == "completed" and invocation.untrusted_source is not None:
        log.mark_untrusted(invocation.call.id, invocation.untrusted_source)
    failure = invocation.failure or _approval_failure(invocation.decision)
    log.append(
        "tool.finished", turn=turn, status=status,
        elapsed_ns=interval[1] - interval[0] - invocation.approval_ns, **waited, **record,
        **({"file_version": {key: value for key, value in asdict(observed).items()
                             if key != "operation" or value is not None}} if observed is not None else {}),
        **({"name": invocation.call.name, "failure": failure}
           if status == "completed" and failure else {}),
        **({"outcome": "unknown"} if invocation.outcome_unknown else {}),
    )
    if observed is not None:
        log.file_versions[observed.path] = observed.sha256
    if invocation.outcome_unknown:
        log.unknown_outcomes.add(call_identity(invocation.call))
    return result, interval


def record_skipped(log: EventLog, turn: int, calls: Sequence[ToolCall], reason: str) -> tuple[ToolResult, ...]:
    """Pair an error with each call that was never started."""
    results = tuple(ToolResult(call.id, reason, True) for call in calls)
    for result in results:
        log.append("tool.finished", turn=turn, status="skipped", **result_record(result))
    return results


def _interval_union_ns(intervals: Sequence[tuple[int, int]]) -> int:
    """Count overlapping tool intervals only once."""
    total, end = 0, 0
    for start, stop in sorted(intervals):
        total += max(0, stop - max(end, start))
        end = max(end, stop)
    return total
