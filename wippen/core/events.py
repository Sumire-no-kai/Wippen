"""Versioned append-only JSONL, written by one process at a time."""

import errno
import json
import os
import sys
from datetime import datetime, timezone
from dataclasses import dataclass
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from functools import cached_property
from typing import TextIO
from uuid import uuid4

from .attachments import AttachmentStore
from .session_visibility import SESSION_ID, is_hidden
from .cost import CostLedger, PriceCall, SessionCost
from .saved_outputs import OutputStore

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

LOG_VERSION = 1
UNTRUSTED_SOURCES = frozenset({"mcp", "shell_network", "child", "parent", "recall"})
REPLAY_EVENTS_V3 = frozenset({"input.tool_progress_retained", "tool.batch_recovered", "workspace.instructions_updated"})


def event_log_version(version: int, event: str, has_media: bool, data: dict | None = None) -> int:
    """Promote at the first record an older reader cannot safely replay."""
    if event in {"inbox.delivered", "inbox.discarded", "inbox.paused", "inbox.resumed", "subagent.background_started"} or (
            data and ("inbox" in data or "background_run_id" in data)):
        return max(version, 8)
    rules = data.get("rules") if event == "session.started" and data else None
    has_items = isinstance(rules, dict) and any(isinstance(scope, dict) and scope.get("ids") for scope in rules.values())
    if event == "conversation.rewound" or event == "session.started" and data and "forked_from_session_id" in data:
        return max(version, 7)
    if event == "rules.changed" or has_items or (event == "session.started" and data and data.get("chat_rules")):
        return max(version, 6)
    if event == "context.outputs_masked":
        return max(version, 5)
    if event == "security.context_marked":
        return max(version, 4)
    required = 3 if event in REPLAY_EVENTS_V3 else 2 if has_media else LOG_VERSION
    return max(version, required)


class LogUnavailable(Exception):
    """A session log cannot be written now; the message says why."""


@dataclass(frozen=True)
class TornLogTail:
    """The byte boundary and file state observed during crash recovery."""

    offset: int
    state: os.stat_result


def _lock_writer(fd: int) -> None:
    """Hold an exclusive lock until this file descriptor is closed."""
    if sys.platform != "win32":
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    # Windows locks byte ranges. Use a byte beyond the end of any supported
    # log so a locked writer never prevents readers from replaying records.
    position = os.lseek(fd, 0, os.SEEK_CUR)
    os.lseek(fd, 1 << 50, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            raise BlockingIOError(exc.errno, "The session log is already locked.") from exc
        raise
    finally:
        os.lseek(fd, position, os.SEEK_SET)


def log_in_use(path: Path) -> bool:
    """Whether another process holds the session's lock."""
    fd = os.open(path, os.O_RDONLY)
    try:
        _lock_writer(fd)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def block_locations(event: str, data: dict) -> Iterator[tuple[dict, str, str]]:
    """Visit only specified Wippen fields; opaque provider JSON can use the same keys."""
    if event == "session.started":
        if "task_blocks" in data:
            yield data, "task_blocks", "task"
        draft = data.get("forked_input")
        if draft is not None and "content_blocks" in draft:
            yield draft, "content_blocks", "text"
    elif event in {"user.message", "tool.finished"} and "content_blocks" in data:
        yield data, "content_blocks", "text"
    elif event == "tool.result_replaced":
        result = data["result"]
        if "content_blocks" in result:
            yield result, "content_blocks", "text"
    elif event == "context.compacted" and data.get("window") is not None:
        for message in data["window"]["messages"]:
            if message["role"] == "user" and "content_blocks" in message:
                yield message, "content_blocks", "text"
            elif message["role"] == "tool":
                for result in message["results"]:
                    if "content_blocks" in result:
                        yield result, "content_blocks", "text"


class EventLog:
    """A private JSONL file and its single in-process writer."""

    def __init__(
        self, directory: Path, listeners: Sequence[Callable[[str, dict], None]] = (), *,
        price: PriceCall | None = None, fresh_id: str | None = None,
    ):
        """Allocate an independent session ID without touching the filesystem.

        Each listener receives every event after it is written, which is how
        an interface shows a run without reaching into the loop.
        """
        if fresh_id is not None and not SESSION_ID.fullmatch(fresh_id):
            raise ValueError("Invalid new session ID.")
        self.session_id = fresh_id or uuid4().hex
        self.path = directory / f"{self.session_id}.jsonl"
        self.version = LOG_VERSION
        self._costs = CostLedger(price=price)
        self._sequence = 0
        self.file_versions: dict[str, str | None] = {}
        self.untrusted = False
        # Identities of calls whose outcome is unknown (see call_identity).
        # Resume rebuilds the set from the log.
        self.unknown_outcomes: set[tuple[str, str]] = set()
        self._file: TextIO | None = None
        self._write_failed = False
        self._listeners = tuple(listeners)
        self._read_size: int | None = None
        self._torn_tail: TornLogTail | None = None

    @classmethod
    def reopen(
        cls, path: Path, session_id: str, sequence: int, read_size: int,
        listeners: Sequence[Callable[[str, dict], None]] = (), *, version: int | None = None,
        cost: SessionCost = SessionCost(), price: PriceCall | None = None,
        file_versions: dict[str, str | None] | None = None, untrusted: bool = False,
        torn_tail: TornLogTail | None = None, unknown_outcomes: Iterable[tuple[str, str]] = (),
    ) -> "EventLog":
        """Continue a session's own log after it was read up to `read_size` bytes."""
        log = cls(path.parent, listeners, price=price)
        log.session_id = session_id
        log.path = path
        log.version = version
        log.untrusted = untrusted
        log._sequence = sequence
        log._read_size = read_size
        log._torn_tail = torn_tail
        log._costs = CostLedger(total=cost, price=price)
        if file_versions is not None:
            log.file_versions.update(file_versions)
        log.unknown_outcomes.update(unknown_outcomes)
        return log

    @cached_property
    def agents(self):
        from .background import Agents
        return Agents(self)

    @cached_property
    def inbox(self):
        from .inbox import Inbox
        return Inbox(self)

    @property
    def attachments(self) -> AttachmentStore:
        return AttachmentStore(self.path)

    @cached_property
    def output_store(self) -> OutputStore:
        """Share one quota lock across tool batches and their child workers."""
        return OutputStore(self.path)

    @property
    def sequence(self) -> int:
        return self._sequence

    def __enter__(self) -> "EventLog":
        """Open the log and hold its lock, so one session has one writer at a time.

        A new log is created exclusively with owner-only permissions. A
        reopened log must still end where it was read, or appending would
        follow records the reader never saw.
        """
        if self._write_failed:
            raise LogUnavailable("Replay the session before reopening a failed writer.")
        if self._read_size is None:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        else:
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND)
        try:
            _lock_writer(fd)
            if self._read_size is not None:
                if is_hidden(self.path, self.session_id):
                    raise LogUnavailable("This session is archived or being deleted.")
                current = os.fstat(fd)
                if current.st_size != self._read_size:
                    raise LogUnavailable("The session log changed after it was read.")
                if self._torn_tail is not None:
                    old = self._torn_tail.state
                    if (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_ctime_ns) != (
                            old.st_dev, old.st_ino, old.st_mtime_ns, old.st_ctime_ns):
                        raise LogUnavailable("The session log changed after it was read.")
                    # The first append removes the torn bytes, see there.
            if self.version is None:
                # Older callers only supply a byte boundary. Read the version while
                # holding the lock rather than appending a v1 record to a v2 session.
                # An unterminated final write is not a record.
                with self.path.open("rb") as stream:
                    last = deque((line for line in stream if line.endswith(b"\n")), maxlen=1)
                self.version = json.loads(last[0])["version"] if last else LOG_VERSION
        except BlockingIOError as exc:
            os.close(fd)
            raise LogUnavailable("The session is open in another Wippen process.") from exc
        except BaseException:
            os.close(fd)
            raise
        self._file = os.fdopen(fd, "a", encoding="utf-8", newline="\n")
        return self

    def __exit__(self, *_exc: object) -> None:
        """Close the log on completion or error without suppressing exceptions."""
        if "agents" in self.__dict__:
            self.agents.shutdown()
        if self._file is not None:
            self._file.close()
            self._file = None

    @property
    def write_failed(self) -> bool:
        return self._write_failed

    @property
    def cost(self) -> SessionCost:
        return self._costs.cost

    def mark_untrusted(self, call_id: str, source: str) -> None:
        """Record the first transition before admitting another tool.

        The live flag is set first. Listeners run inside `append` and can be
        interrupted, and the session must never stay unmarked once its
        log could say it is marked.
        """
        if not self.untrusted:
            self.untrusted = True
            self.append("security.context_marked", call_id=call_id, source=source)

    def append(self, event: str, **data: object) -> None:
        """Flush one complete record and then advance the in-memory sequence."""
        if self._file is None:
            raise RuntimeError("Event log is not open")
        if self._write_failed:
            raise OSError("Session log write outcome unknown. Close and resume the session.")
        cancelled = event == "reply.finished" and data.get("stop_reason") == "cancelled"
        if cancelled and self.version < 8 and self.inbox.used:
            # Replay pauses on a cancelled reply only from v8, so an older
            # writer's cancel holds nothing. A Tab queued during this run is
            # still only in the spool, so record the hold explicitly.
            self.append("inbox.paused")
        if self._torn_tail is not None:
            # A torn final write is removed together with the first record
            # written after it, which reports its length. A writer that stops
            # before appending leaves both the bytes and the evidence.
            data["discarded_tail_bytes"] = self._read_size - self._torn_tail.offset
        version = event_log_version(self.version, event, next(block_locations(event, data), None) is not None, data)
        now = datetime.now(timezone.utc)
        costs, charge = self._costs.advance(event, data, now)
        if charge is not None:
            data["cost"] = charge.record()
        record = {
            "version": version,
            "session_id": self.session_id,
            "sequence": self._sequence + 1,
            "event": event,
            "time": now.isoformat(),
            "data": data,
        }
        line = json.dumps(record, allow_nan=False) + "\n"
        # A failed flush or sync may still have published the entire record.
        # Keep the lock but forbid all further writes until a fresh replay.
        self._write_failed = True
        if self._torn_tail is not None:
            # The lock has been held since the size and file state were checked.
            # O_APPEND writes the record at the new end.
            os.ftruncate(self._file.fileno(), self._torn_tail.offset)
            self._torn_tail = None
        self._file.write(line)
        self._file.flush()
        if (cancelled or "inbox" in data or "background_run_id" in data or event in {
                "inbox.discarded", "inbox.paused", "inbox.resumed",
                "task.changed", "file.before_write", "file.written", "files.rewind_started", "conversation.rewound"}):
            os.fsync(self._file.fileno())
        self._sequence += 1
        self.version = version
        self._costs = costs
        if cancelled or event.startswith("inbox.") or event in {"session.started", "user.message", "task.changed"} or "background_run_id" in data:
            self.inbox.receipts.advance(event, data, self._sequence, version)
        self._write_failed = False
        for listener in self._listeners:
            listener(event, data)
