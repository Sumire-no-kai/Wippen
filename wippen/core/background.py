"""Route live family mail. Only the owning run settles its child charges."""

from collections.abc import Callable
from concurrent.futures import CancelledError, Future, TimeoutError
from contextlib import contextmanager
from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import count
from queue import Empty, SimpleQueue
from threading import Event, RLock, Thread
from time import monotonic
from uuid import uuid4

from .cost import SessionCost, tokens_unknown
from .events import EventLog, log_in_use
from .inbox import InboxError, MAX_WAKES, PublicationUnconfirmed
from .messages import ToolResult
from .tool_registry import SlotUnavailable, ToolError


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Job:
    deadline: float
    revision: int
    writable: bool
    id: str = field(default_factory=lambda: uuid4().hex)
    ready: Event = field(default_factory=Event)
    admitted: Event = field(default_factory=Event)
    stop: Event = field(default_factory=Event)
    done: Event = field(default_factory=Event)
    queued: str = field(default_factory=_timestamp)
    progress: str = field(default_factory=_timestamp)
    child_id: str = ""
    status: str = "starting"
    tokens: int = 0
    # The known part is in `tokens`. A missing report or an open request
    # leaves the rest unknown, which a token limit must not ignore.
    tokens_unknown: bool = False
    requesting: bool = False
    cost: SessionCost = SessionCost()
    untrusted: bool = False
    result: str = ""
    error: BaseException | None = None
    report_settlement: Callable[[ToolResult], None] | None = None
    thread: Thread = field(init=False, repr=False)

    def started(self, child_id: str) -> None:
        """Hold the first request behind the parent's durable launch record."""
        self.child_id = child_id
        self.progress = _timestamp()
        self.status = "running"
        self.ready.set()
        while not self.admitted.wait(0.05):
            if self.stop.is_set() or monotonic() >= self.deadline:
                raise ToolError("Background launch was interrupted.")

    def usage(self, _child_id: str, tokens: int | None) -> bool:
        if tokens is not None:
            self.tokens = tokens
            self.progress = _timestamp()
        return not self.stop.is_set()

    def charge(self, cost: SessionCost) -> None:
        self.cost = cost

    def follow(self, event: str, data: dict) -> None:
        """Watch the child's own events, as the cost ledger does for charges."""
        if event in ("model.started", "context.compaction_started"):
            self.requesting = True
        elif event in ("model.finished", "context.compacted"):
            self.requesting = False
        if event in ("model.finished", "context.compacted", "subagent.linked") and "cost" in data:
            self.tokens_unknown |= tokens_unknown(data)

    def mark(self, _source: str) -> None:
        self.untrusted = True


class Agents:
    """A session can address its direct children, parent and live siblings."""

    def __init__(self, log: EventLog):
        self.log = log
        self.parent: Agents | None = None
        self._children: dict[str, Agents] = {}
        self._lock = RLock()
        self._jobs: dict[str, Job] = {}
        self._prompts = SimpleQueue()
        self._sealed = False
        # Problems that left work durable but unannounced. They travel up with
        # each closing child, and the top-level run reports them when it ends.
        self._problems: list[str] = []
        self._writes = count(1)

    def write_position(self) -> dict[str, int]:
        """Where a child's file write falls among the writes of its whole session family.

        Call it while holding the workspace write lease. The root journal's
        sequence orders the write against the root's own writes, also across
        a restart. The count orders writes of different children between two
        root records. A root session needs neither: its journal is the order.
        """
        if self.parent is None:
            return {}
        root = self.parent
        while root.parent is not None:
            root = root.parent
        return {"root_sequence": root.log.sequence, "write_order": next(root._writes)}

    @contextmanager
    def child(self, child: "Agents"):
        key = child.log.session_id
        with self._lock:
            child.parent = self
            self._children[key] = child
        try:
            yield
        finally:
            with child._lock:
                child._sealed = True
            try:
                child._hand_up()
                for problem in child.take_problems():
                    self.report(problem)
            finally:
                with self._lock:
                    del self._children[key]

    def report(self, problem: str) -> None:
        with self._lock:
            self._problems.append(problem)

    def take_problems(self) -> list[str]:
        with self._lock:
            problems, self._problems = self._problems, []
        return problems

    def _hand_up(self) -> None:
        """Pass every background result this closing child never read to its parent.

        A child closes after its own children have settled, so nothing can
        arrive later. A result it could not read, because it stopped or used
        its wakes, is already charged and would otherwise reach no model. The
        forwarded row keeps its run ID, sender and trust: delivery stays
        idempotent and a marked result stays marked.
        """
        receipts = self.log.inbox.receipts
        unread = {key: (record["notice"], record["child_session_id"], record["untrusted"])
                  for key, record in receipts.runs.items() if "status" in record and key not in receipts.delivered}
        try:
            # Results that this child's own children forwarded have no run here.
            for row in self.log.inbox.pending():
                if row.kind == "completion":
                    unread.setdefault(row.id, (row.text, row.sender, row.untrusted))
            for key, (notice, sender, untrusted) in unread.items():
                self.parent.log.inbox.enqueue(
                    "completion", f"Child {self.log.session_id} closed before reading this result. {notice}",
                    identifier=key, sender=sender, untrusted=untrusted,
                )
        except InboxError as exc:
            self.parent.report(f"Unread background results of child {self.log.session_id} were not passed on: {exc}")

    def _peer(self, target: str):
        if target == self.log.session_id:
            return None
        with self._lock:
            direct = self._children.get(target)
        if direct is not None or self.parent is None:
            return direct
        with self.parent._lock:
            if self.parent.log.session_id == target:
                return self.parent
            return self.parent._children.get(target)

    def marked(self, sender: str) -> bool:
        peer = self._peer(sender)
        return peer is not None and peer.log.untrusted

    def send(self, target: str, text: str, *, kind: str = "mail", identifier: str | None = None) -> int:
        peer = self._peer(target)
        if peer is None:
            raise ToolError("Expected an exact live parent, child or sibling ID.")
        with peer._lock:
            if peer._sealed:
                raise ToolError("That task has finished. Use an explicit child follow-up.")
            try:
                return peer.log.inbox.enqueue(kind, text, sender=self.log.session_id, untrusted=self.log.untrusted,
                                              identifier=identifier)
            except PublicationUnconfirmed as exc:
                # Every tool call sends a new message, so a model cannot confirm this one.
                raise ToolError(f"Message #{exc.entry.sequence} is visible to the recipient, but a power loss could "
                                "still remove it. Sending the text again adds a second message.") from exc
            except InboxError as exc:
                raise ToolError(str(exc)) from exc

    def wake_child(self, *, allowed: bool) -> bool:
        """Serialize the last send with a child's decision to close."""
        with self._lock:
            box = self.log.inbox
            if allowed and box.receipts.wakes < MAX_WAKES and box.pending():
                return True
            self._sealed = True
            return False

    def approve(self, job: Job, callback, call):
        """Route to the running owner, including in a synchronous terminal."""
        future = Future()
        job.status = "waiting for approval"
        self._prompts.put((future, callback, call, job))
        try:
            while not job.stop.is_set() and monotonic() < job.deadline:
                try:
                    return future.result(timeout=0.05)
                except CancelledError:
                    raise KeyboardInterrupt from None
                except TimeoutError:
                    if future.done():
                        return future.result()
            raise KeyboardInterrupt
        finally:
            future.cancel()
            job.status = "running"

    def needs_owner(self) -> bool:
        """Whether a child has finished or waits for an approval only this session can give."""
        return not self._prompts.empty() or any(job.done.is_set() for job in self._jobs.values())

    def _approve_waiting(self) -> None:
        while True:
            try:
                future, callback, call, job = self._prompts.get_nowait()
            except Empty:
                return
            if job.writable and self.log.inbox.receipts.revision != job.revision:
                job.stop.set()
            if job.stop.is_set() or monotonic() >= job.deadline:
                future.cancel()
                continue
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(callback(call))
                except KeyboardInterrupt as exc:
                    # Esc or Ctrl+C at an approval prompt stops the turn, as
                    # for a foreground child: the child's batch and this run.
                    future.set_exception(exc)
                    raise
                except BaseException as exc:
                    future.set_exception(exc)

    def start(self, job: Job, work: Callable[[], str], *, limit: int, turn: int, call_id: str, cancelled) -> str:
        receipts = self.log.inbox.receipts
        if sum(key not in receipts.delivered for key in receipts.runs) >= limit:
            raise SlotUnavailable("Completion slots are full. Wait for delivery before starting another child.")

        def worker():
            try:
                job.result = work()
                job.status = "completed"
            except (Exception, KeyboardInterrupt) as exc:
                job.error = exc
                job.status = ("timed out" if monotonic() >= job.deadline else
                              "cancelled" if job.stop.is_set() or cancelled() or isinstance(exc, KeyboardInterrupt)
                              else "failed")
            finally:
                job.ready.set()
                job.done.set()

        job.thread = Thread(target=copy_context().run, args=(worker,), name="wippen-child")
        job.thread.start()
        try:
            while not job.ready.wait(0.05):
                if cancelled():
                    raise KeyboardInterrupt
                if monotonic() >= job.deadline:
                    raise ToolError("Child startup timed out.")
            if job.error:
                raise job.error
            if not job.child_id or cancelled():
                raise KeyboardInterrupt
            self.log.append("subagent.background_started", background_run_id=job.id, turn=turn, call_id=call_id,
                            child_session_id=job.child_id, revision=job.revision, writable=job.writable,
                            queued=job.queued, remaining_seconds=max(0, job.deadline - monotonic()))
            self._jobs[job.child_id] = job
            job.admitted.set()
        finally:
            if not job.admitted.is_set():
                job.stop.set()
                job.thread.join()
        return f"Child session ID: {job.child_id}\nStatus: running. Deadline in {max(0, job.deadline - monotonic()):.1f}s."

    def wait_state(self, owner: str) -> str:
        job = self._jobs.get(owner)
        if job and not job.done.is_set():
            if job.status == "waiting for approval":
                return job.status
            if job.requesting:
                return "waiting for an answer"
            return job.status
        if self.active(owner):
            return "running"
        return "owner stopped"

    def active(self, owner: str) -> bool:
        with self._lock:
            job = self._jobs.get(owner)
            return owner in self._children or (job is not None and not job.done.is_set())

    def interrupt(self, target: str) -> None:
        job = self._jobs.get(target)
        if job is None or job.done.is_set():
            raise ToolError("Expected a running direct background child.")
        job.stop.set()

    def wait(self, targets: list[str], timeout: float, cancelled) -> dict[str, str]:
        end = monotonic() + timeout
        statuses = {run["child_session_id"]: run.get("status") for run in self.log.inbox.receipts.runs.values()}
        if any(key not in statuses for key in targets):
            raise ToolError("Expected IDs of direct background children.")
        while True:
            if cancelled():
                raise KeyboardInterrupt
            waiting = next((self._jobs[key] for key in targets if key in self._jobs and not self._jobs[key].done.is_set()), None)
            if waiting is None or monotonic() >= end or not self._prompts.empty():
                break
            waiting.done.wait(min(0.05, max(0, end - monotonic())))
        return {key: self._jobs[key].status if key in self._jobs else statuses[key] for key in targets}

    def summaries(self):
        for record in tuple(self.log.inbox.receipts.runs.values()):
            key = record["child_session_id"]
            job = self._jobs.get(key)
            status = record.get("status", "starting")
            if job is not None:
                remaining = max(0, job.deadline - monotonic())
                status = f"{job.status}, {remaining:.1f}s remaining"
            progress = job.progress if job is not None else record.get("finished", "unknown")
            yield (f"{key} • {status} • input revision {record['revision']} • "
                   f"queued {record.get('queued', 'unknown')} • last update {progress}")

    def collect(self, *, drain: bool, cancel: bool = False, cancelled=None,
                before_wait: Callable[[], bool] | None = None) -> int:
        """Charge only on the owner. A capped parent drains before spending again."""
        tokens = 0
        for job in self._jobs.values():
            if cancel or (job.writable and self.log.inbox.receipts.revision != job.revision):
                job.stop.set()
        for key, job in tuple(self._jobs.items()):
            while not job.done.is_set():
                if cancelled and cancelled():
                    job.stop.set()
                elif before_wait is not None and any(
                    item.writable and not item.stop.is_set() and not item.done.is_set() for item in self._jobs.values()
                ):
                    admitted = before_wait()
                    # Check all siblings before servicing any queued approval,
                    # including writers behind the child we are joining.
                    for sibling in self._jobs.values():
                        if sibling.writable and (not admitted or sibling.revision != self.log.inbox.receipts.revision):
                            sibling.stop.set()
                self._approve_waiting()
                if not drain:
                    break
                job.done.wait(0.05)
            if job.done.is_set():
                job.thread.join()
                del self._jobs[key]
                tokens += job.tokens
                record = self._settle(job)
                try:
                    self._publish(record)
                except InboxError as exc:
                    # The settlement and its charge are durable. reconcile()
                    # rebuilds this notice on resume, and a closing child
                    # passes it to its parent, so keep this run going.
                    self.report(f"The result of background child {job.child_id} was not queued: {exc}")
        return tokens

    def shutdown(self) -> None:
        with self._lock:
            self._sealed = True
        for job in self._jobs.values():
            job.stop.set()
        for job in self._jobs.values():
            job.thread.join()

    def _settle(self, job: Job, *, recovered: bool = False) -> dict:
        """Durably link the child with its status and charge, then return the run record to announce."""
        receipts = self.log.inbox.receipts
        start = receipts.runs[job.id]
        unknown = job.tokens_unknown or job.requesting
        usage = f"{job.tokens} tokens" + (" + unknown" if unknown else "")
        label = f"Child {job.child_id} {job.status} (input revision {job.revision}, {usage}, {job.cost.display()})."
        if job.revision != receipts.revision:
            label += " Earlier instructions. Check the latest user correction before using this result."
        snippet = job.result.split("\n\nChild session ID: ")[0][:1200]
        notice = label + (" " + snippet if snippet else " See the child log for details.")
        self.log.append("subagent.linked", turn=start["turn"], call_id=start["call_id"],
                        background_run_id=job.id, child_session_id=job.child_id, tokens=job.tokens,
                        **({"tokens_unknown": True} if unknown else {}), cost=job.cost.record(),
                        status=job.status, notice=notice, untrusted=job.untrusted,
                        recovered=recovered, finished=_timestamp())
        if job.report_settlement is not None and job.status in ("completed", "failed", "timed out"):
            # The launch call's real outcome. A cancelled child decided
            # nothing, as for a foreground call that was interrupted.
            job.report_settlement(ToolResult(start["call_id"], notice, job.status != "completed"))
        return receipts.runs[job.id]

    def _publish(self, record: dict) -> None:
        self.log.inbox.enqueue("completion", record["notice"], identifier=record["background_run_id"],
                               sender=record["child_session_id"], untrusted=record["untrusted"])

    def _recover_job(self, key: str, record: dict) -> Job:
        """Fold only unsettled edges. Linked subtrees are already in their parent's totals."""
        from .sessions import ResumeError, restore, session_start

        job = Job(0, record["revision"], False, id=key, child_id=record["child_session_id"], status="interrupted")
        pending = [(self.log.session_id, key, job.child_id)]
        seen = {self.log.session_id}
        while pending:
            parent, run_id, child_id = pending.pop()
            if child_id in seen:
                raise ResumeError("Duplicate or cyclic background child linkage.")
            seen.add(child_id)
            path = self.log.path.parent / f"{child_id}.jsonl"
            if not path.exists():
                job.cost = job.cost.plus(SessionCost.from_record(None))
                job.tokens_unknown = True
                job.untrusted = True
                continue
            if log_in_use(path):
                raise ResumeError("A linked background child is still running.")
            metadata = session_start(path)
            if metadata.get("parent_session_id") != parent or metadata.get("background_run_id") != run_id:
                raise ResumeError("Background child linkage does not match.")
            child = restore(path, metadata, track_task_budget=True)
            if child.session_id != child_id:
                raise ResumeError("Background child linkage does not match.")
            job.tokens += child.tokens
            job.cost = job.cost.plus(child.cost)
            job.untrusted |= child.untrusted
            if child_id == job.child_id and child.finished_reason:
                job.status = ("completed" if child.finished_reason in {"end_turn", "max_turns"} and child.answer
                              else child.finished_reason)
            if not child.finished_reason and not child.cost.unpriced_calls:
                job.cost = job.cost.plus(SessionCost.from_record(None))
            # A child that never finished may have had a request in flight.
            # The baseline also catches reports missing in its own records.
            job.tokens_unknown |= not child.finished_reason or child.task_baseline.tokens is None
            for nested_id, nested in child.receipts.runs.items():
                if "status" not in nested:
                    pending.append((child_id, nested_id, nested["child_session_id"]))
        return job

    def reconcile(self) -> int:
        """Finish a broken handoff from recorded evidence. Never rerun the child."""
        from .task_effects import check_holds

        tokens = 0
        receipts = self.log.inbox.receipts
        check_holds(self.log)
        for key, record in tuple(receipts.runs.items()):
            if key in receipts.delivered:
                continue
            if "status" in record:
                self._publish(record)
                continue
            job = self._recover_job(key, record)
            self._publish(self._settle(job, recovered=True))
            tokens += job.tokens
        return tokens
