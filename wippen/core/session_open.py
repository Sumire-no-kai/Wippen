"""Assemble a model session, its tool registry, and its durable log."""

import os
import stat
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from .cost import PriceCall
from .events import EventLog
from .loop import ModelSession
from .messages import UserMessage, content_fields
from .sessions import RestoredSession
from .tool_registry import Capability, ToolDefinition, ToolRegistry


class CurrentLog:
    """Route process-owned event producers to the active session's writer."""

    def __init__(self) -> None:
        self.log: EventLog | None = None
        self._waiting: list[tuple[str, dict]] = []

    def append(self, event: str, **data: object) -> None:
        """Queue startup events until session.started or session.resumed is durable."""
        if self.log is None:
            self._waiting.append((event, data))
        else:
            self.log.append(event, **data)

    def attach(self, log: EventLog | None) -> None:
        self.log = log
        if log is not None:
            waiting, self._waiting = self._waiting, []
            for event, data in waiting:
                log.append(event, **data)

    @contextmanager
    def startup_attempt(self) -> Iterator[None]:
        """Keep earlier process-owned events when a session fails to start."""
        boundary = len(self._waiting)
        try:
            yield
        except BaseException:
            del self._waiting[boundary:]
            raise


def startup_fields(model: ModelSession, fields: dict) -> dict:
    """Use the native tool list for both resume matching and startup records."""
    data = {**fields, "tools": list(model.tools)}
    loading = model.tool_loading
    if loading is not None and loading.active:
        data["tool_loading"] = "inline"
        data["deferred_tools"] = [asdict(tool) for tool in loading.deferred_definitions]
    return data


@dataclass(frozen=True)
class SessionOpening:
    """A constructed session whose writer stays unopened until admission."""

    model: ModelSession
    registry: ToolRegistry
    log: EventLog
    _resources: ExitStack
    _restored: RestoredSession | None

    def start(self, fields: dict, *, message: UserMessage | None = None, interactive: bool = False) -> None:
        """Acquire the log lock and write its startup record exactly once."""
        expected = self._restored.sequence if self._restored is not None else 0
        if self.log.sequence != expected:
            raise RuntimeError("The session's startup event has already been recorded.")
        if self._restored is None:
            self._resources.enter_context(self.log)
        # The REPL also uses its prepared metadata to select and validate
        # resumable logs. Record the same snapshot at the write boundary.
        data = dict(fields) if "tools" in fields else startup_fields(self.model, fields)
        if isinstance(data.get("workdir"), str) and (branch := current_branch(Path(data["workdir"]))) is not None:
            # Each process records its own branch: the checkout can move between runs.
            data["git_branch"] = branch
        if self._restored is not None:
            # Write the whole recovery as one record before announcing the
            # resume. A process that stops here will not repeat the repair.
            self._restored.record_recovery(self.log)
            self.log.append("session.resumed", after_sequence=self._restored.sequence, **data)
        else:
            if interactive:
                data["interactive"] = True
            if message is not None:
                data.update(content_fields(message, self.log.attachments, key="task_blocks"))
            self.log.append("session.started", task=message.text if message is not None else None, **data)


def current_branch(workdir: Path) -> str | None:
    """The branch checked out in the repository holding `workdir`, or None.

    Only HEAD is read. Running `git` would load the repository's own
    configuration, which can run commands such as core.fsmonitor. A detached
    HEAD, a reftable repository (its HEAD file is only a stub) and an
    unreadable file all give None: the branch only labels a session.
    """
    for folder in (workdir, *workdir.parents):
        marker = folder / ".git"
        try:
            if marker.is_dir():
                git_dir = marker
            elif marker.exists():
                # A linked worktree or submodule: `gitdir: <path>`, relative to the folder.
                pointer = _short_text(marker)
                if pointer is None or not pointer.startswith("gitdir: "):
                    return None
                git_dir = folder / pointer.removeprefix("gitdir: ")
            else:
                continue
            head = _short_text(git_dir / "HEAD")
        except (OSError, ValueError):
            # ValueError covers text that is not UTF-8 and a path with a null character.
            return None
        if head is None or not head.startswith("ref: refs/heads/"):
            return None
        branch = head.removeprefix("ref: refs/heads/")
        # The label reaches the terminal, so leave out control and invisible characters.
        if not branch.isprintable() or branch in {"", ".invalid"}:
            return None
        return branch
    return None


def _short_text(path: Path) -> str | None:
    """A small regular file's text. O_NONBLOCK, where it exists, keeps a planted FIFO from stalling startup."""
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)), encoding="utf-8") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        text = stream.read(4097)
    return text.strip() if len(text) <= 4096 else None


@contextmanager
def open_session(
    directory: Path,
    tools: ToolRegistry | Iterable[Capability],
    open_model: Callable[[tuple[ToolDefinition, ...]], AbstractContextManager[ModelSession]],
    *,
    listeners: Sequence[Callable[[str, dict], None]] = (),
    restored: RestoredSession | None = None,
    price: PriceCall | None = None,
    fresh_id: str | None = None,
    prepare_registry: Callable[[], ToolRegistry] | None = None,
) -> Iterator[SessionOpening]:
    """Share session setup while allowing the caller to keep process-owned resources alive.

    The caller admits the input or links the child before calling start().
    Until then, the allocated log ID is available without creating a file.
    """
    # Keep the writer lock until the model client has finished closing. A
    # linked child may be selected for follow-up from another process.
    with ExitStack() as writer, ExitStack() as resources:
        # Resume claims the original log's lock before opening a replacement
        # model session. Keep the original byte boundary, archive version and cost.
        if restored is None:
            log = EventLog(directory, listeners, price=price, fresh_id=fresh_id)
        else:
            log = EventLog.reopen(
                restored.path, restored.session_id, restored.sequence, restored.read_size,
                listeners, version=restored.version, cost=restored.cost, price=price, file_versions=restored.file_versions,
                untrusted=restored.untrusted, torn_tail=restored.torn_tail, unknown_outcomes=restored.unknown_outcomes,
            )
            writer.enter_context(log)
            log.inbox.receipts = restored.receipts
        if prepare_registry is not None:
            registry = prepare_registry()
        else:
            registry = tools if isinstance(tools, ToolRegistry) else ToolRegistry(tools)
        model = resources.enter_context(open_model(registry.definitions))
        yield SessionOpening(model, registry, log, writer, restored)
