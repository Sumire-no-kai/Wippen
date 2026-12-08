"""Restore explicit file checkpoints using the built-in file write boundary."""

from collections.abc import Callable
from difflib import unified_diff
from hashlib import sha256
from itertools import islice
from pathlib import Path
import stat

from ..core.events import EventLog
from ..core.file_checkpoints import FILE_COPY_LIMIT, FileCheckpoints, FileCopyStore
from ..core.rewind import FileRestore, RestorePoint, file_restore_plan, requires_confirmation
from ..core.tool_registry import ToolError
from .file_tools import FileTools, read_snapshot, replace_file_bytes
from .workspace import ReadError, Workspace


def _difference(current: bytes | None, desired: bytes | None) -> str:
    """Show a bounded, terminal-safe diff before asking about external edits."""
    def text(raw: bytes | None) -> str:
        if raw is None:
            return ""
        if len(raw) > 128 * 1024 or b"\0" in raw:
            raise ValueError
        return raw.decode("utf-8")

    try:
        lines = unified_diff(text(current).splitlines(), text(desired).splitlines(),
                             fromfile="current", tofile="restore", lineterm="")
        shown = ["".join(char if char.isprintable() else repr(char)[1:-1] for char in line[:240])
                 for line in islice(lines, 41)]
    except ValueError:
        shown = []
    if shown:
        return "\n".join(shown[:40] + (["[diff shortened]"] if len(shown) > 40 else []))

    def describe(raw: bytes | None) -> str:
        return "absent" if raw is None else f"{len(raw)} bytes, SHA-256 {sha256(raw).hexdigest()}"

    return f"Current: {describe(current)}\nRestore: {describe(desired)}"


def _restore_file(item: FileRestore, workspace: Workspace, checkpoints: FileCheckpoints,
                  confirm: Callable[[str], bool]) -> str:
    write = item.first_write
    before = write.before
    if before is None:
        return "no file copy was recorded"
    state = before["state"]
    if state in {"too_large", "unreadable", "session_limit", "archive_unavailable"}:
        return {"too_large": "the previous file exceeded 16 MiB",
                "unreadable": "the previous file could not be read",
                "session_limit": "the session copy limit omitted the file",
                "archive_unavailable": "the session had no private file archive"}[state]
    if state not in {"absent", "copied"}:
        raise ValueError("Unknown file copy state.")
    desired = (FileCopyStore(write.log_path).get(before["sha256"], before["size_bytes"])
               if state == "copied" else None)
    path = FileTools(workspace).write_target(write.version.path, allow_missing=True)
    if path != Path(write.version.path):
        raise ToolError("The path now resolves to another destination.")
    try:
        previous = path.lstat()
    except FileNotFoundError:
        previous = None
    if previous is not None and (not stat.S_ISREG(previous.st_mode) or previous.st_size > FILE_COPY_LIMIT):
        return "the current file is not regular or exceeds 16 MiB and cannot be copied for undo"
    current = read_snapshot(path, previous) if previous is not None else None
    if current == desired:
        return "already matches the restore point"
    actual = sha256(current).hexdigest() if current is not None else None
    if requires_confirmation(item.last_write.sha256, actual):
        if not confirm(f"{str(path)!r} changed since the recorded write.\n{_difference(current, desired)}"):
            return "kept the current file"
    outcome = checkpoints.capture(write.version.path, len(current) if current is not None else None, lambda: current)
    if outcome not in {"absent", "copied"}:
        return f"could not save an undo copy ({outcome})"
    replace_file_bytes(workspace, path, desired, previous)
    digest = sha256(desired).hexdigest() if desired is not None else None
    checkpoints.written(write.version.path, digest)
    checkpoints.log.file_versions[write.version.path] = digest
    return "restored"


def restore_files(log: EventLog, workspace: Workspace, point: RestorePoint, *,
                  archive_allowed: Callable[[], bool], confirm: Callable[[str], bool],
                  notice: Callable[[str], None], source: Path | None = None) -> None:
    """Apply eligible file restores, with each inverse copy durable before mutation.

    Apart from a log that can no longer be written, an exception means no file
    was changed. A failure for one file is reported through `notice` instead.
    """
    if not archive_allowed():
        raise ToolError("File restoration requires a private log directory outside the workspace.")
    plan = file_restore_plan(source or log.path, point)
    for message in plan.notices:
        notice(message)
    if not plan.files:
        notice("No built-in file writes were recorded for this restore point.")
        return
    lineage = {"source_session_id": source.stem} if source is not None else {}
    log.append("files.rewind_started", input_sequence=point.sequence, **lineage)
    checkpoints = FileCheckpoints(log, log.sequence, archive_allowed)
    for item in plan.files:
        try:
            message = _restore_file(item, workspace, checkpoints, confirm)
        except (OSError, ValueError, KeyError, ReadError, ToolError) as exc:
            message = f"could not restore the file. {exc}"
        notice(f"{item.first_write.version.path!r} · {message}")
