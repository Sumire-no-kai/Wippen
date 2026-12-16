"""Manage private session artifacts without altering the event log."""

import os
import re
import shutil
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .attachments import AttachmentStore
from .events import _lock_writer
from .file_checkpoints import FileCopyStore
from .memory_items import MemoryItem, MemoryStore
from .memory_privacy import redact_memory
from .saved_outputs import OutputStore
from .session_visibility import SESSION_ID, archive_marker, deletion_marker, is_archived, project_label, shorten
from .sessions import ResumeError, _complete_lines, _records, session_start


class LifecycleError(ValueError):
    """An archive, restore or delete operation was refused."""


def session_path(directory: Path, prefix: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{4,32}", prefix):
        raise LifecycleError("Use at least four characters of the session ID.")
    matches = [path for path in directory.glob(prefix + "*.jsonl")
               if SESSION_ID.fullmatch(path.stem) and path.is_file() and not path.is_symlink()]
    if len(matches) != 1:
        raise LifecycleError("No session has that ID." if not matches else "Several sessions match. Use a longer ID.")
    path, = matches
    if session_start(path).get("parent_session_id"):
        raise LifecycleError("These commands manage primary session logs.")
    return path


@dataclass(frozen=True)
class SessionLabel:
    """How the archive list and the delete dialog name a session."""

    title: str
    project: str
    updated: datetime

    def line(self) -> str:
        return f"{self.updated:%Y-%m-%d %H:%M} · {self.project} · {self.title}"


def describe(path: Path, secrets: tuple[str, ...] = ()) -> SessionLabel:
    """Read up to the first typed input, without replaying the session."""
    from ..tools.recall import record_text

    title, project = "", None
    with path.open("rb") as stream:
        updated = datetime.fromtimestamp(os.fstat(stream.fileno()).st_mtime)
        try:
            for row in _records(_complete_lines(stream)):
                if row["sequence"] == 1:
                    project = row["data"].get("project_identity") or row["data"].get("workdir")
                    title = record_text(row, tool_output=False)
                elif row["event"] == "user.message":
                    title = record_text(row, tool_output=False)
                if title.strip():
                    break
        except (ResumeError, KeyError, TypeError, ValueError):
            title = title or "[unreadable log]"
    return SessionLabel(shorten(redact_memory(title, secrets)) or "[no typed input]",
                        project_label(project if isinstance(project, str) else None), updated)


def archived_sessions(directory: Path) -> list[Path]:
    """Archived primary logs in this directory, most recently written first."""
    markers = directory / ".archived"
    if not markers.is_dir() or markers.is_symlink() or markers.is_junction():
        return []
    logs = [directory / marker.name for marker in markers.iterdir()
            if marker.suffix == ".jsonl" and SESSION_ID.fullmatch(marker.stem)]
    logs = [path for path in logs if path.is_file() and not path.is_symlink()]
    return sorted(logs, key=lambda path: path.stat().st_mtime, reverse=True)


def artifact_paths(path: Path) -> tuple[Path, ...]:
    return (path.with_suffix(".inbox"), *(path.with_suffix(store.suffix)
                                          for store in (AttachmentStore, OutputStore, FileCopyStore)))


@dataclass(frozen=True)
class DeletionPlan:
    sessions: tuple[Path, ...]
    dreams: tuple[Path, ...]

    @property
    def logs(self) -> tuple[Path, ...]:
        return self.sessions + self.dreams


def deletion_plan(path: Path) -> DeletionPlan:
    """Find descendants and dreams from canonical logs without reading their bodies."""
    children: dict[str, list[Path]] = {}
    dreams: list[tuple[Path, list]] = []
    for candidate in sorted(path.parent.glob("*.jsonl")):
        if (candidate == path or not SESSION_ID.fullmatch(candidate.stem)
                or candidate.is_symlink() or candidate.is_junction() or not candidate.is_file()):
            continue
        try:
            with candidate.open("rb") as stream:
                first = next(_records(_complete_lines(stream, 1)), None)
        except (OSError, ResumeError):
            continue
        if not first or first["event"] != "session.started" or first["session_id"] != candidate.stem:
            continue
        data = first["data"]
        if data.get("memory_dream") is True and isinstance(sources := data.get("dream_sources"), list):
            dreams.append((candidate, sources))
        elif isinstance(parent := data.get("parent_session_id"), str) and "forked_from_session_id" not in data:
            children.setdefault(parent, []).append(candidate)
    sessions, seen = [path], {path.stem}
    # Preserve parents until their descendants have been removed, so a retry
    # can still find anything left on disk after an interruption.
    for parent in sessions:
        for child in children.get(parent.stem, ()):
            if child.stem not in seen:
                sessions.append(child)
                seen.add(child.stem)
    return DeletionPlan(tuple(sessions), tuple(dream for dream, sources in dreams
                                               if any(isinstance(source, str) and source in seen for source in sources)))


def _sync_directory(path: Path) -> None:
    """Make a created or removed entry durable. Windows cannot open a directory here."""
    if sys.platform == "win32":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _check_marker(path: Path) -> None:
    """Never reach a marker through a link: restore and delete unlink marker paths."""
    if path.parent.is_symlink() or path.parent.is_junction() or path.is_symlink():
        raise LifecycleError("The session state directory must not be a link.")


def _marker(path: Path) -> None:
    try:
        path.parent.mkdir(mode=0o700)
        created = True
    except FileExistsError:
        created = False
    _check_marker(path)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return
    # A marker must outlast a crash, as the log's critical records do: a
    # lost tombstone would let a partly deleted session reappear.
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    _sync_directory(path.parent)
    if created:
        _sync_directory(path.parent.parent)


@contextmanager
def _lock_path(path: Path, flags: int):
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LifecycleError("The session and state locks must be regular files.")
        try:
            _lock_writer(fd)
        except BlockingIOError as exc:
            raise LifecycleError("The session is open or another session-management operation is in progress.") from exc
        yield
    finally:
        os.close(fd)


def archive(path: Path, *, restore=False) -> None:
    from ..tools.recall_index import forget_index

    with _lock_path(path.parent / ".session-lifecycle.lock", os.O_RDWR | os.O_CREAT):
        with _lock_path(path, os.O_RDWR):
            _check_marker(archive_marker(path))
            _check_marker(deletion_marker(path))
            if os.path.lexists(deletion_marker(path)):
                raise LifecycleError("Deletion is in progress. Retry the delete command to finish it.")
            if restore:
                if not is_archived(path):
                    raise LifecycleError("That session is not archived.")
                archive_marker(path).unlink()
                _sync_directory(archive_marker(path).parent)
                return
            _marker(archive_marker(path))
            forget_index(path)


def delete(path: Path, store: MemoryStore, reviewed: tuple[MemoryItem, ...], delete_ids: frozenset[str],
           *, plan: DeletionPlan | None = None) -> None:
    from ..tools.recall_index import forget_index

    with _lock_path(path.parent / ".session-lifecycle.lock", os.O_RDWR | os.O_CREAT):
        with _lock_path(path, os.O_RDWR):
            current = deletion_plan(path)
            # Refuse a related log that has a writer, but release it again,
            # so a session with many children cannot run out of file
            # descriptors. None can gain a writer while this session's lock
            # is held. A child is written by its parent's subagent tool,
            # inside the process that holds the root session's log, and a
            # dream log only while its run holds the sources it lists in
            # `dream_sources`. A writer that reopens a log after its
            # tombstone stops there.
            for related in current.logs[1:]:
                with _lock_path(related, os.O_RDWR):
                    pass
            if current != deletion_plan(path) or (plan is not None and plan != current):
                raise LifecycleError("The sessions to delete changed. Review the deletion again.")
            for target in current.logs:
                _check_marker(archive_marker(target))
                _check_marker(deletion_marker(target))
            # Publish tombstones while writers are excluded. Windows needs
            # those descriptors closed before unlinking the logs.
            newly_marked = []
            try:
                for target in current.logs:
                    marker = deletion_marker(target)
                    if not os.path.lexists(marker):
                        newly_marked.append(marker)
                    _marker(marker)
                store.remove_source(path.stem, reviewed, delete_ids)
            except BaseException:
                # The memory transaction rolls back, also on Ctrl-C. A kept
                # tombstone would hide an intact session that restore refuses.
                for marker in newly_marked:
                    marker.unlink(missing_ok=True)
                raise
        # Keep the tombstone if cleanup fails. Another explicit delete can
        # finish it without letting a partially removed session reopen.
        for target in reversed(current.logs):
            forget_index(target, erase=True)
            for artifact in artifact_paths(target):
                if artifact.is_symlink():
                    artifact.unlink()
                elif artifact.is_junction():
                    artifact.rmdir()
                elif artifact.exists():
                    shutil.rmtree(artifact)
            target.unlink()
            archive_marker(target).unlink(missing_ok=True)
        # Preserve the ID tombstone so another local copy cannot reintroduce it.
