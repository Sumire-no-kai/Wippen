"""Manage private session artifacts without altering the event log."""

import os
import re
import shutil
import stat
from contextlib import contextmanager
from pathlib import Path

from .attachments import AttachmentStore
from .events import _lock_writer
from .file_checkpoints import FileCopyStore
from .memory_items import MemoryItem, MemoryStore
from .saved_outputs import OutputStore
from .session_visibility import SESSION_ID, archive_marker, deletion_marker, is_archived
from .sessions import session_start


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


def artifact_paths(path: Path) -> tuple[Path, ...]:
    return tuple(path.with_suffix(store.suffix) for store in (AttachmentStore, OutputStore, FileCopyStore))


def _marker(path: Path) -> None:
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.is_symlink() or path.parent.is_junction():
        raise LifecycleError("The session state directory must not be a link.")
    try:
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except FileExistsError:
        pass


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
            if os.path.lexists(deletion_marker(path)):
                raise LifecycleError("Deletion is in progress. Retry the delete command to finish it.")
            if restore:
                if not is_archived(path):
                    raise LifecycleError("That session is not archived.")
                archive_marker(path).unlink()
                return
            _marker(archive_marker(path))
            forget_index(path)


def delete(path: Path, store: MemoryStore, reviewed: tuple[MemoryItem, ...], delete_ids: frozenset[str]) -> None:
    from ..tools.recall_index import forget_index

    marker = deletion_marker(path)
    with _lock_path(path.parent / ".session-lifecycle.lock", os.O_RDWR | os.O_CREAT):
        with _lock_path(path, os.O_RDWR):
            # Publish a tombstone while resume's writer is excluded. Windows
            # needs that writer descriptor closed before unlinking the log.
            newly_marked = not os.path.lexists(marker)
            _marker(marker)
            try:
                store.remove_source(path.stem, reviewed, delete_ids)
            except BaseException:
                # The memory transaction rolls back, also on Ctrl-C. A kept
                # tombstone would hide an intact session that restore refuses.
                if newly_marked:
                    marker.unlink()
                raise
        # Keep the tombstone if cleanup fails. Another explicit delete can
        # finish it without letting a partially removed session reopen.
        forget_index(path)
        for artifact in artifact_paths(path):
            if artifact.is_symlink():
                artifact.unlink()
            elif artifact.is_junction():
                artifact.rmdir()
            elif artifact.exists():
                shutil.rmtree(artifact)
        path.unlink()
        archive_marker(path).unlink(missing_ok=True)
        # Preserve the ID tombstone so another local copy cannot reintroduce it.
