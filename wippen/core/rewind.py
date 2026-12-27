"""Select file pre-images from committed writes and linked session logs."""

from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
import re

from ..paths import quoted_path
from .file_checkpoints import shell_change_candidates
from .file_versions import FileVersion
from .sessions import ResumeError, _complete_lines, _records
from .events import log_in_use


@dataclass(frozen=True)
class RestorePoint:
    sequence: int
    preview: str
    undo: bool = False
    abandoned: bool = False


def restore_points(path: Path) -> tuple[RestorePoint, ...]:
    """Keep all recorded inputs selectable, including inputs later taken out of context."""
    with path.open("rb") as stream:
        records = list(_records(stream))
    abandoned = abandoned_inputs(records)
    return tuple(
        RestorePoint(row["sequence"], data["typed"] if isinstance(data.get("typed"), str) else text,
                     event == "files.rewind_started", row["sequence"] in abandoned)
        for row in records
        for event, data in [(row["event"], row["data"])]
        if (text := _restore_label(event, data)) is not None
    )


def abandoned_inputs(records: Iterable[dict]) -> set[int]:
    """Find the inputs a later conversation rewind took off the current history.

    A rewind to an input returns to the inputs sent before it on its own
    history, so rewinding to an abandoned input brings that history back.
    Withdrawn and rolled-back inputs are not rewinds and keep their place.
    """
    current: list[int] = []
    before: dict[int, tuple[int, ...]] = {}
    for row in records:
        event, data = row["event"], row["data"]
        if event == "user.message" or event == "session.started" and data.get("task") is not None:
            before[row["sequence"]] = tuple(current)
            current.append(row["sequence"])
        elif event == "conversation.rewound":
            kept = before.get(data.get("input_sequence"))
            if kept is None:
                raise ResumeError("Invalid conversation rewind boundary.")
            current = list(kept)
    return set(before) - set(current)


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
    sequence: int
    input_sequence: int
    version: FileVersion
    before: dict | None
    # (root sequence, count) of the change. A child's journal written before
    # positions were recorded only bounds it: the change happened after
    # `earliest`, the start of the child's run, and before `position`, its link.
    position: tuple[int, int] = (0, 0)
    earliest: tuple[int, int] | None = None
    # Others could write while this run did, so its place in the journals says nothing.
    background: bool = False


@dataclass(frozen=True)
class FileRestore:
    first_write: FileWrite
    last_write: FileVersion


def select_file_restores(writes: list[FileWrite], point: RestorePoint) -> tuple[FileRestore, ...]:
    """Choose the earliest in-scope pre-image and guard it with the last write identity.

    `writes` is in the order of the changes: the root's by sequence, and a
    child's by the position recorded with each write. A child without
    positions stands at the record that links it, and `_unordered_paths` finds
    the files for which that is not enough. Wall-clock timestamps would let a
    clock correction reorder them.
    """
    first = {}
    latest = {}
    for write in writes:
        path = write.version.path
        latest[path] = write.version
        if (write.input_sequence == point.sequence if point.undo else write.input_sequence >= point.sequence):
            first.setdefault(path, write)
    # Undo guards against the exact result of that restore. Later writes to
    # the same path need explicit confirmation, even if the agent made them.
    if point.undo:
        for write in writes:
            if write.input_sequence == point.sequence:
                latest[write.version.path] = write.version
    return tuple(FileRestore(write, latest[path]) for path, write in first.items())


def _certainly_before(first: FileWrite, second: FileWrite) -> bool:
    """Whether the logs prove the order of two writes that are listed in this order."""
    if first.log_path == second.log_path or not (first.background or second.background):
        return True
    return first.position < (second.earliest or second.position)


def _unordered_paths(writes: list[FileWrite], point: RestorePoint) -> set[str]:
    """Paths whose restore depends on the unknown moment of an older background write.

    A restore needs the first write after the restore point and the last write
    of all. The order of the writes between them does not matter.
    """
    if point.undo:
        return set()  # An undo uses the copies and digests of its own restore.
    by_path: dict[str, list[FileWrite]] = {}
    for write in writes:
        by_path.setdefault(write.version.path, []).append(write)
    unordered = set()
    for path, group in by_path.items():
        scope = [write for write in group if write.input_sequence >= point.sequence]
        if scope and (
            any(write.background and write.earliest[0] < point.sequence for write in scope)
            or not all(_certainly_before(scope[0], write) for write in scope[1:])
            or not all(_certainly_before(write, group[-1]) for write in group[:-1])
        ):
            unordered.add(path)
    return unordered


def requires_confirmation(expected: str | None, actual: str | None) -> bool:
    """A changed digest or existence means another writer may have edited this file."""
    return expected != actual


def _starts_input(event: str, data: dict) -> bool:
    return event == "user.message" or event == "session.started" and data.get("task") is not None


def _recorded_position(data: dict) -> tuple[int, int] | None:
    """Read `Agents.write_position` back. Older journals have none."""
    position = data.get("root_sequence"), data.get("write_order")
    if position == (None, None):
        return None
    if not all(type(value) is int and value > 0 for value in position):
        raise ResumeError("A file write has an invalid position.")
    return position


@dataclass(frozen=True)
class ChildRun:
    """The root records around one child run, and the input that covers them."""

    started: int
    linked: int
    input_sequence: int
    background: bool


@dataclass(frozen=True)
class FileRestorePlan:
    files: tuple[FileRestore, ...]
    notices: tuple[str, ...]


def file_restore_plan(path: Path, point: RestorePoint) -> FileRestorePlan:
    writes = []
    notices = []
    visited = set()
    loaded = {}
    root_inputs: list[int] = []

    def input_at(root_sequence: int) -> int:
        """The root input that was active when the root journal had this many records."""
        return root_inputs[bisect_right(root_inputs, root_sequence) - 1]

    def child_write(write: FileWrite, data: dict, run: ChildRun) -> FileWrite:
        """Place a child's write among the root's records."""
        position = _recorded_position(data)
        if position is None:
            return replace(write, position=(run.linked, 0), earliest=(run.started, 0), background=run.background)
        if not root_inputs or not root_inputs[0] <= position[0] <= loaded[path][-1]["sequence"]:
            raise ResumeError("A file write has an invalid position.")
        active, before = input_at(position[0]), write.before
        if before is not None and (taken := _recorded_position(before)) is not None and input_at(taken[0]) != active:
            # The run kept its copy from an earlier root input, so nothing
            # holds the file as it was when this input arrived.
            before = None
        return replace(write, input_sequence=active, before=before, position=position)

    def collect(log_path: Path, parent_id: str | None = None, run: ChildRun | None = None,
                parent_call: tuple[object, object] | None = None, *, continuation_only: bool = False) -> None:
        if log_path not in loaded:
            with log_path.open("rb") as stream:
                loaded[log_path] = list(_records(_complete_lines(stream)))
        log_records = loaded[log_path]
        if not log_records or log_records[0]["event"] != "session.started" or log_records[0]["session_id"] != log_path.stem:
            raise ResumeError("Invalid file checkpoint log.")
        opening = log_records[0]["data"]
        start, end = 0, len(log_records)
        if parent_id is not None:
            if opening.get("parent_session_id") != parent_id:
                if continuation_only:
                    return
                raise ResumeError("The linked file checkpoint log does not belong to this session.")
            starts = [index for index, row in enumerate(log_records)
                      if row["event"] in {"session.started", "session.resumed"}]
            matches = [index for index, start in enumerate(starts)
                       if (fields := log_records[start]["data"]).get("parent_session_id") == parent_id
                       and (fields.get("parent_call_id"), fields.get("parent_turn")) == parent_call
                       and (not continuation_only or log_records[start]["event"] == "session.resumed")]
            if len(matches) == 1:
                match = matches[0]
                start = starts[match]
                end = starts[match + 1] if match + 1 < len(starts) else end
            elif continuation_only and not matches:
                return
            elif len(starts) != 1 or ("parent_call_id" in opening and "parent_turn" in opening):
                raise ResumeError("The linked child invocation could not be identified.")
        key = (log_path, start)
        if key in visited:
            return
        visited.add(key)
        records = log_records[start:end]
        linked_calls = {
            (data["call_id"], data["turn"]) for row in records
            if row["event"] == "subagent.linked" and isinstance((data := row["data"]).get("call_id"), str)
            and type(data.get("turn")) is int
        }
        copies = {}
        finished = set()
        calls = {}
        spawned = {}
        unlinked = {}  # Background runs that this log starts and does not link.
        call_starts = {}
        confirmed = None  # The write that the next tool result reports again.
        active_input = 0
        if run is None:
            root_inputs.extend(row["sequence"] for row in records if _starts_input(row["event"], row["data"]))

        def collect_child(identifier: str, *, sequence: int, parent_call: tuple[object, object],
                          background: bool = False, continuation_only: bool = False) -> None:
            fork_sequence = opening.get("forked_from_sequence")
            child_run = ChildRun(call_starts.get(parent_call, sequence), sequence, active_input, background)
            if run is not None:
                # Only the root's records place a run, so a nested one takes its ancestor's bounds.
                child_run = replace(run, background=run.background or background)
            if type(fork_sequence) is int and sequence < fork_sequence:
                if not point.undo and child_run.input_sequence >= point.sequence:
                    notices.append("A linked child in the copied history belongs to the source session.")
                return
            child = log_path.with_name(identifier + ".jsonl")
            try:
                if continuation_only and (child.is_symlink() or not child.is_file()):
                    return
                if log_in_use(child):
                    raise ResumeError("The child log is still open.")
                collect(child, log_path.stem, child_run, parent_call, continuation_only=continuation_only)
            except (ResumeError, OSError, ValueError) as exc:
                notices.append(f"Child {identifier[:8]} could not be checked. {exc}")

        def add(write: FileWrite, data: dict) -> None:
            if run is None:
                writes.append(replace(write, position=(write.sequence, 0)))
            else:
                writes.append(child_write(replace(write, input_sequence=run.input_sequence), data, run))

        for row in records:
            name, data, sequence = row["event"], row["data"], row["sequence"]
            if name == "files.rewind_started" or _starts_input(name, data):
                active_input = sequence
            elif name == "file.before_write":
                copies[sequence] = data
            elif name == "tool.started":
                calls[data["call_id"]] = data["name"]
                arguments = data.get("arguments")
                if data["name"] == "run_subagent" and isinstance(arguments, dict):
                    identifier = arguments.get("session_id")
                    parent_call = (data["call_id"], data.get("turn"))
                    call_starts[parent_call] = sequence
                    if identifier is None:
                        spawned[parent_call] = sequence, run.input_sequence if run else active_input
                    # A crash can leave the started call and a completed child
                    # segment without a parent link. Require its exact resume.
                    if (isinstance(identifier, str) and re.fullmatch(r"[0-9a-f]{32}", identifier)
                            and isinstance(parent_call[0], str) and type(parent_call[1]) is int
                            and parent_call not in linked_calls):
                        collect_child(identifier, sequence=sequence, parent_call=parent_call,
                                      background=arguments.get("background") is True, continuation_only=True)
            elif name == "file.written":
                observation = FileVersion.from_record(data)
                before_id = data.get("before_sequence")
                before = copies.get(before_id)
                if (before is None or before["path"] != observation.path
                        or before["input_sequence"] != data["input_sequence"] or data["input_sequence"] != active_input):
                    raise ResumeError("A file write does not match its pre-write record.")
                finished.add(before_id)
                confirmed = observation.path, observation.sha256
                add(FileWrite(log_path, sequence, active_input, observation, before), data)
            elif name == "tool.finished":
                tool = calls.pop(data["call_id"], None)
                spawned.pop((data["call_id"], data.get("turn")), None)
                version = data.get("file_version")
                if (active_input and tool in {"write_file", "edit_file"} and version
                        and not data.get("is_error") and not data["text"].startswith("No changes")):
                    observation = FileVersion.from_record(version)
                    if confirmed != (observation.path, observation.sha256):
                        # Older logs contain the digest but have no pre-image.
                        add(FileWrite(log_path, sequence, active_input, observation, None), data)
                confirmed = None
            elif name in {"subagent.background_started", "subagent.linked"}:
                identifier = data.get("child_session_id")
                if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier):
                    raise ResumeError("Invalid child session ID.")
                parent_call = data.get("call_id"), data.get("turn")
                spawned.pop(parent_call, None)
                if name == "subagent.background_started":
                    unlinked[data["background_run_id"]] = identifier, parent_call
                    continue
                unlinked.pop(data.get("background_run_id"), None)
                collect_child(identifier, sequence=sequence, parent_call=parent_call,
                              background="background_run_id" in data)
        # After a crash, recovery links only the runs of the root. Those that a
        # child had started keep their writes in their own journals.
        for identifier, parent_call in unlinked.values():
            collect_child(identifier, sequence=records[-1]["sequence"], parent_call=parent_call, background=True)
        # A new child that ran until a crash has no link, and its ID is only in its own log.
        for started, input_sequence in spawned.values():
            if input_sequence >= point.sequence and not point.undo:
                notices.append(f"A child started at record {started} in {log_path.stem[:8]} has no recorded link. "
                               "Its file changes cannot be checked.")
        for sequence, before in copies.items():
            if sequence not in finished and (run.input_sequence if run else before["input_sequence"]) >= point.sequence:
                notices.append(f"{quoted_path(before['path'])} has a pre-write record without a confirmed write.")
        shell_inputs = shell_change_candidates(records)
        for sequence, candidates in shell_inputs.items():
            if (run.input_sequence if run else sequence) >= point.sequence and not point.undo:
                notices.append(f"Shell changes at record {sequence} in {log_path.stem[:8]} cannot be restored. "
                               f"Observed paths with possible drift: {len(candidates)}.")

    collect(path)
    # A stable sort keeps the journal order of writes that share a position.
    writes.sort(key=lambda write: write.position)
    selected = select_file_restores(writes, point)
    unordered = _unordered_paths(writes, point)
    notices.extend(f"{quoted_path(item.first_write.version.path)} was written by overlapping sessions in an older log, "
                   "which does not say in which order. It cannot be restored."
                   for item in selected if item.first_write.version.path in unordered)
    return FileRestorePlan(tuple(item for item in selected if item.first_write.version.path not in unordered),
                           tuple(notices))
