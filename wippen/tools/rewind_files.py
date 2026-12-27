"""Restore explicit file checkpoints using the built-in file write boundary."""

from collections.abc import Callable
from dataclasses import dataclass
from difflib import unified_diff
from hashlib import sha256
from itertools import islice
from pathlib import Path
import os
import stat

from ..core.events import EventLog
from ..core.file_checkpoints import FILE_COPY_LIMIT, FileCheckpoints, FileCopyStore
from ..core.rewind import FileRestore, RestorePoint, file_restore_plan, requires_confirmation
from ..core.tool_registry import ToolError
from ..paths import quoted_path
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


@dataclass(frozen=True)
class _Change:
    path: Path
    previous: os.stat_result | None
    current: bytes | None
    desired: bytes | None
    conflict: bool

    def describe(self) -> str:
        if self.desired is None:
            action = "remove · absent at the restore point"
        elif self.current is None:
            action = "create · missing from disk"
        else:
            action = "restore · replace with the recorded copy"
        if self.conflict:
            return f"conflict · changed since the recorded write, will ask before {action}"
        return action


def _inspect(item: FileRestore, workspace: Workspace) -> _Change | str:
    """Read one path and return the proposed change or a reason to skip it."""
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
    return _Change(path, previous, current, desired, requires_confirmation(item.last_write.sha256, actual))


def _restore_file(item: FileRestore, workspace: Workspace, checkpoints: FileCheckpoints,
                  confirm: Callable[[str], bool]) -> str:
    change = _inspect(item, workspace)
    if isinstance(change, str):
        return change
    write = item.first_write
    path, previous = change.path, change.previous
    current, desired = change.current, change.desired
    if change.conflict:
        if not confirm(f"{quoted_path(path)} changed since the recorded write.\n{_difference(current, desired)}"):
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
                  approve: Callable[[bool], bool], notice: Callable[[str], None], source: Path | None = None) -> bool:
    """Apply eligible file restores, with each inverse copy durable before mutation.

    Return whether the user accepted the plan, including any conversation
    rewind. `approve` learns whether any file would change. Keep only the
    eligible items, never file contents, across the prompt.

    Apart from a log that can no longer be written, an exception means no file
    was changed. A failure for one file is reported through `notice` instead.
    """
    if not archive_allowed():
        raise ToolError("File restoration requires a private log directory outside the workspace.")
    plan = file_restore_plan(source or log.path, point)
    notice("Files changed only by shell commands are not covered.")
    for message in plan.notices:
        notice(message)
    if not plan.files:
        notice("No built-in file writes were recorded for this restore point.")
    eligible = []
    for item in plan.files:
        try:
            change = _inspect(item, workspace)
        except (OSError, ValueError, KeyError, ReadError, ToolError) as exc:
            change = str(exc)
        if isinstance(change, str):
            description = f"skip · {change}"
        else:
            eligible.append(item)
            description = change.describe()
        notice(f"{quoted_path(item.first_write.version.path)} · {description}")
        del change
    if not approve(bool(eligible)):
        return False
    if not eligible:
        return True
    lineage = {"source_session_id": source.stem} if source is not None else {}
    log.append("files.rewind_started", input_sequence=point.sequence, **lineage)
    checkpoints = FileCheckpoints(log, log.sequence, archive_allowed)
    for item in eligible:
        try:
            message = _restore_file(item, workspace, checkpoints, confirm)
        except (OSError, ValueError, KeyError, ReadError, ToolError) as exc:
            message = f"could not restore the file. {exc}"
        notice(f"{quoted_path(item.first_write.version.path)} · {message}")
    return True
