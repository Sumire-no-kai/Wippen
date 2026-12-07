"""Select file pre-images from committed writes and linked session logs."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re

from .file_checkpoints import shell_change_candidates
from .file_versions import FileVersion
from .sessions import ResumeError, _records
from .events import log_in_use


@dataclass(frozen=True)
class RestorePoint:
    sequence: int
    preview: str
    undo: bool = False


def restore_points(path: Path) -> tuple[RestorePoint, ...]:
    """Keep all recorded inputs selectable, including inputs later taken out of context."""
    with path.open("rb") as stream:
        return tuple(
            RestorePoint(row["sequence"], data["typed"] if isinstance(data.get("typed"), str) else text,
                         event == "files.rewind_started")
            for row in _records(stream)
            for event, data in [(row["event"], row["data"])]
            if (text := _restore_label(event, data)) is not None
        )


def _restore_label(event: str, data: dict) -> str | None:
    if event == "user.message":
        return data["text"]
    if event == "session.started":
        return data.get("task")
    if event == "files.rewind_started":
        return f"Undo file restore to record {data['input_sequence']}"
    return None


@dataclass(frozen=True)
class FileWrite:
    log_path: Path
    time: datetime
    sequence: int
    input_sequence: int
    version: FileVersion
    before: dict | None


@dataclass(frozen=True)
class FileRestore:
    first_write: FileWrite
    last_write: FileVersion


def select_file_restores(writes: list[FileWrite], point: RestorePoint) -> tuple[FileRestore, ...]:
    """Choose the earliest in-scope pre-image and guard it with the last write identity."""
    first = {}
    latest = {}
    ordered = sorted(writes, key=lambda record: (record.time, record.log_path, record.sequence))
    for write in ordered:
        path = write.version.path
        latest[path] = write.version
        if (write.input_sequence == point.sequence if point.undo else write.input_sequence >= point.sequence):
            first.setdefault(path, write)
    # Undo guards against the exact result of that restore. Later writes to
    # the same path need explicit confirmation, even if the agent made them.
    if point.undo:
        for write in ordered:
            if write.input_sequence == point.sequence:
                latest[write.version.path] = write.version
    return tuple(FileRestore(write, latest[path]) for path, write in first.items())


def requires_confirmation(expected: str | None, actual: str | None) -> bool:
    """A changed digest or existence means another writer may have edited this file."""
    return expected != actual


@dataclass(frozen=True)
class FileRestorePlan:
    files: tuple[FileRestore, ...]
    notices: tuple[str, ...]


def file_restore_plan(path: Path, point: RestorePoint) -> FileRestorePlan:
    writes = []
    notices = []
    visited = set()
    loaded = {}

    def collect(log_path: Path, parent_id: str | None = None, root_input: int | None = None,
                parent_call: tuple[object, object] | None = None) -> None:
        if log_path not in loaded:
            with log_path.open("rb") as stream:
                loaded[log_path] = list(_records(stream))
        log_records = loaded[log_path]
        if not log_records or log_records[0]["event"] != "session.started" or log_records[0]["session_id"] != log_path.stem:
            raise ResumeError("Invalid file checkpoint log.")
        opening = log_records[0]["data"]
        start, end = 0, len(log_records)
        if parent_id is not None:
            if opening.get("parent_session_id") != parent_id:
                raise ResumeError("The linked file checkpoint log does not belong to this session.")
            starts = [index for index, row in enumerate(log_records)
                      if row["event"] in {"session.started", "session.resumed"}]
            matches = [index for index, start in enumerate(starts)
                       if (fields := log_records[start]["data"]).get("parent_session_id") == parent_id
                       and (fields.get("parent_call_id"), fields.get("parent_turn")) == parent_call]
            if len(matches) == 1:
                match = matches[0]
                start = starts[match]
                end = starts[match + 1] if match + 1 < len(starts) else end
            elif len(starts) != 1 or ("parent_call_id" in opening and "parent_turn" in opening):
                raise ResumeError("The linked child invocation could not be identified.")
        key = (log_path, start)
        if key in visited:
            return
        visited.add(key)
        records = log_records[start:end]
        copies = {}
        finished = set()
        calls = {}
        active_input = 0
        for row in records:
            name, data, sequence = row["event"], row["data"], row["sequence"]
            if name in {"user.message", "files.rewind_started"} or name == "session.started" and data.get("task") is not None:
                active_input = sequence
            elif name == "file.before_write":
                copies[sequence] = data
            elif name == "tool.started":
                calls[data["call_id"]] = data["name"]
            elif name == "file.written":
                observation = FileVersion.from_record(data)
                before_id = data.get("before_sequence")
                before = copies.get(before_id)
                if (before is None or before["path"] != observation.path
                        or before["input_sequence"] != data["input_sequence"] or data["input_sequence"] != active_input):
                    raise ResumeError("A file write does not match its pre-write record.")
                finished.add(before_id)
                writes.append(FileWrite(log_path, row["time"], sequence, root_input or active_input, observation, before))
            elif name == "tool.finished":
                tool = calls.pop(data["call_id"], None)
                version = data.get("file_version")
                if (active_input and tool in {"write_file", "edit_file"} and version
                        and not data.get("is_error") and not data["text"].startswith("No changes")):
                    observation = FileVersion.from_record(version)
                    if not writes or writes[-1].log_path != log_path or writes[-1].before is None or (
                        writes[-1].version.path != observation.path or writes[-1].version.sha256 != observation.sha256
                        or writes[-1].input_sequence != (root_input or active_input)
                    ):
                        # Older logs contain the digest but have no pre-image.
                        writes.append(FileWrite(log_path, row["time"], sequence, root_input or active_input, observation, None))
            elif name == "subagent.linked":
                fork_sequence = opening.get("forked_from_sequence")
                if type(fork_sequence) is int and sequence < fork_sequence:
                    if not point.undo and (root_input or active_input) >= point.sequence:
                        notices.append("A linked child in the copied history belongs to the source session.")
                    continue
                identifier = data.get("child_session_id")
                if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
                    raise ResumeError("Invalid child session ID.")
                child = log_path.with_name(identifier + ".jsonl")
                try:
                    if log_in_use(child):
                        raise ResumeError("The child log is still open.")
                    collect(child, log_path.stem, root_input or active_input, (data.get("call_id"), data.get("turn")))
                except (ResumeError, OSError, ValueError) as exc:
                    notices.append(f"Child {identifier[:8]} could not be checked. {exc}")
        for sequence, before in copies.items():
            if sequence not in finished and (root_input or before["input_sequence"]) >= point.sequence:
                notices.append(f"{before['path']!r} has a pre-write record without a confirmed write.")
        shell_inputs = shell_change_candidates(records)
        for sequence, candidates in shell_inputs.items():
            if (root_input or sequence) >= point.sequence and not point.undo:
                notices.append(f"Shell changes at record {sequence} in {log_path.stem[:8]} cannot be restored. "
                               f"Observed paths with possible drift: {len(candidates)}.")

    collect(path)
    return FileRestorePlan(select_file_restores(writes, point), tuple(notices))
