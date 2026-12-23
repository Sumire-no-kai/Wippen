"""Capture the bytes that preceded a built-in file write."""

import hashlib
import os
import re
import sys
from collections.abc import Callable

from .attachments import AttachmentStore

FILE_COPY_LIMIT = 16 * 1024 * 1024
SESSION_COPY_LIMIT = 64 * 1024 * 1024


class FileCopyStore(AttachmentStore):
    """Use the media archive's anchored, atomic publication for private file bytes."""

    suffix = ".file-copies"

    def put(self, data: bytes) -> str | None:
        digest = hashlib.sha256(data).hexdigest()
        with self._directory(create=True) as directory:
            try:
                self._verify_existing(directory, digest, len(data))
            except FileNotFoundError:
                with os.scandir(directory.path if sys.platform == "win32" else directory) as entries:
                    used = sum(entry.stat(follow_symlinks=False).st_size for entry in entries)
                if used + len(data) > SESSION_COPY_LIMIT:
                    return None
                self._publish(directory, digest, data)
            if sys.platform != "win32":
                os.fsync(directory)
        return digest

    def get(self, digest: str, size: int) -> bytes:
        if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or type(size) is not int or not 0 <= size <= FILE_COPY_LIMIT):
            raise ValueError("Invalid file copy reference.")
        with self._directory(create=False) as directory:
            return self._read(directory, digest, size)


class FileCheckpoints:
    """One input boundary, with one committed pre-image per path."""

    def __init__(self, log, input_sequence: int, archive_allowed: Callable[[], bool]):
        self.log = log
        self.input_sequence = input_sequence
        self.archive_allowed = archive_allowed
        self.store = FileCopyStore(log.path)
        self._committed: set[str] = set()
        self._before: dict[str, int] = {}

    def capture(self, path: str, size: int | None, read: Callable[[], bytes]) -> str:
        """Publish the old bytes and the record before permitting the write."""
        if path in self._committed:
            return "already_captured"
        fields = {}
        if size is None:
            state = "absent"
        elif size > FILE_COPY_LIMIT:
            state = "too_large"
        elif not self.archive_allowed():
            state = "archive_unavailable"
        else:
            try:
                raw = read()
            except PermissionError:
                # write_file may replace a write-only file. Like an oversized
                # file, it proceeds without a copy and the record says why.
                raw = None
            if raw is None:
                state = "unreadable"
            else:
                digest = self.store.put(raw)
                state = "session_limit" if digest is None else "copied"
                if digest is not None:
                    fields = {"sha256": digest, "size_bytes": len(raw)}
        self.log.append("file.before_write", input_sequence=self.input_sequence, path=path, state=state, **fields,
                        **self.log.agents.write_position())
        self._before[path] = self.log.sequence
        return state

    def written(self, path: str, digest: str | None) -> None:
        """Record which capture a successful mutation used, even before tool completion."""
        self.log.append("file.written", input_sequence=self.input_sequence, path=path,
                        sha256=digest, before_sequence=self._before[path], **self.log.agents.write_position())
        self._committed.add(path)


def shell_change_candidates(records) -> dict[int, set[str]]:
    """Count observed drift after a shell ran, which can also come from other writers."""
    seen = {}
    candidates = {}
    started = {}
    shell_ran = False
    input_sequence = 0
    for record in records:
        event, data = record["event"], record["data"]
        if event == "user.message" or event == "session.started" and data.get("task") is not None:
            input_sequence = record["sequence"]
            shell_ran = False
            started.clear()
        elif event == "tool.started":
            started[data["call_id"]] = data["name"]
        elif event == "file.written":
            seen[data["path"]] = data["sha256"]
        elif event == "tool.finished":
            name = started.pop(data["call_id"], None)
            if name == "run_command" and input_sequence and (
                data.get("status") == "interrupted" or data.get("status") == "completed" and (
                    not data.get("is_error")
                    or data.get("failure") in {"command_failed", "command_timeout", "permission_denied"}
                )
            ):
                shell_ran = True
                candidates.setdefault(input_sequence, set())
            version = data.get("file_version")
            if version:
                path, digest = version["path"], version["sha256"]
                if shell_ran and path in seen and seen[path] != digest and not version.get("operation"):
                    candidates[input_sequence].add(path)
                seen[path] = digest
    return candidates
