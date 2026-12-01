"""Run a tool batch while the session remains the sole event writer."""

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, replace
from threading import Event, Lock
from time import monotonic_ns

from .events import EventLog
from .messages import ToolCall, ToolResult
from .tools import ToolApproval, ToolRegistry

MAX_READ_WORKERS = 8
ToolSchedule = tuple[tuple[int, ...], ...]
Planner = Callable[[Sequence[ToolCall], Sequence[bool]], ToolSchedule]


def plan_tool_groups(calls: Sequence[ToolCall], read_only: Sequence[bool]) -> ToolSchedule:
    """Group call indices in order. A group may share workers only if all flags are true."""
    # TODO: the author chooses the grouping policy. The executor runs
    # single-call groups until this hook has an implementation.
    raise NotImplementedError("Tool grouping is reserved for the author.")


@dataclass(frozen=True)
class ToolBatchResult:
    """Ordered results, time spent executing tools, and the interruption state."""

    results: tuple[ToolResult, ...]
    elapsed_ns: int
    cancelled: bool


@dataclass
class _Invocation:
    """Actual worker timestamps and paired result used by the session writer."""

    call: ToolCall
    started_ns: int | None = None
    finished_ns: int | None = None
    result: ToolResult | None = None


def execute_tool_batch(
    calls: Sequence[ToolCall], registry: ToolRegistry, log: EventLog, turn: int, *,
    approve: Callable[[ToolCall], ToolApproval] | None = None,
    planner: Planner = plan_tool_groups,
    resolve: Callable[[ToolCall], ToolResult | None] | None = None,
) -> ToolBatchResult:
    """Execute ordered groups, enforcing serial barriers and pairing every outcome."""
    eligible = tuple(registry.can_run_concurrently(call.name) for call in calls)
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
    intervals = []
    for group in groups:
        if len(group) == 1:
            call = calls[group[0]]
            _started(log, turn, call)
            started = monotonic_ns()
            try:
                intercepted = resolve(call) if resolve is not None else None
                result = intercepted if intercepted is not None else registry.execute(
                    call, approve=approve,
                    on_approval=lambda decision: log.append(
                        "tool.approval", turn=turn, call_id=call.id, **asdict(decision),
                    ),
                )
            except KeyboardInterrupt:
                invocations = [_Invocation(call, started, monotonic_ns())]
                cancelled = True
            else:
                invocations = [_Invocation(call, started, monotonic_ns(), result)]
                cancelled = False
        else:
            invocations, cancelled = _run_read_group([calls[index] for index in group], registry, resolve)
            # Workers can only perform eligible reads and never write the log.
            for invocation in sorted(invocations, key=lambda item: item.started_ns or 0):
                if invocation.started_ns is not None:
                    _started(log, turn, invocation.call)

        for invocation in invocations:
            result, interval = _finished(log, turn, invocation)
            outcomes.append(result)
            if interval is not None:
                intervals.append(interval)
        if cancelled:
            outcomes.extend(record_skipped(log, turn, calls[group[-1] + 1:], "Run cancelled before execution."))
            return ToolBatchResult(tuple(outcomes), _interval_union_ns(intervals), True)
    return ToolBatchResult(tuple(outcomes), _interval_union_ns(intervals), False)


def _run_read_group(
    calls: Sequence[ToolCall], registry: ToolRegistry, resolve: Callable[[ToolCall], ToolResult | None] | None,
) -> tuple[list[_Invocation], bool]:
    """Collect read outcomes and freeze the exact started set when interrupted."""
    stop = Event()
    lock = Lock()
    invocations = [_Invocation(call) for call in calls]

    def read(invocation: _Invocation) -> None:
        with lock:
            if stop.is_set():
                return
            invocation.started_ns = monotonic_ns()
        try:
            intercepted = resolve(invocation.call) if resolve is not None else None
            result = intercepted if intercepted is not None else registry.execute(invocation.call)
        except KeyboardInterrupt:
            stop.set()
            raise
        with lock:
            if not stop.is_set():
                invocation.result = result
                invocation.finished_ns = monotonic_ns()

    executor = ThreadPoolExecutor(max_workers=min(MAX_READ_WORKERS, len(calls)))
    try:
        futures = [executor.submit(read, invocation) for invocation in invocations]
        for future in as_completed(futures):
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


def _started(log: EventLog, turn: int, call: ToolCall) -> None:
    """Record a started invocation and the arguments actually submitted."""
    log.append("tool.started", turn=turn, call_id=call.id, name=call.name, arguments=call.arguments)


def _finished(
    log: EventLog, turn: int, invocation: _Invocation,
) -> tuple[ToolResult, tuple[int, int] | None]:
    """Emit one result and report the interval that actually ran."""
    if invocation.started_ns is None:
        result, = record_skipped(log, turn, (invocation.call,), "Run cancelled before execution.")
        return result, None
    assert invocation.finished_ns is not None
    interval = invocation.started_ns, invocation.finished_ns
    result = invocation.result
    status = "completed"
    if result is None:
        result = ToolResult(invocation.call.id, "Run cancelled during tool execution.", True)
        status = "interrupted"
    log.append("tool.finished", turn=turn, status=status, elapsed_ns=interval[1] - interval[0], **asdict(result))
    return result, interval


def record_skipped(log: EventLog, turn: int, calls: Sequence[ToolCall], reason: str) -> tuple[ToolResult, ...]:
    """Pair an error with each call that was never started."""
    results = tuple(ToolResult(call.id, reason, True) for call in calls)
    for result in results:
        log.append("tool.finished", turn=turn, status="skipped", **asdict(result))
    return results


def _interval_union_ns(intervals: Sequence[tuple[int, int]]) -> int:
    """Count overlapping tool intervals only once."""
    total, end = 0, 0
    for start, stop in sorted(intervals):
        total += max(0, stop - max(end, start))
        end = max(end, stop)
    return total
