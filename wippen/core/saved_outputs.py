"""Session-local, bounded text output written by the harness."""

import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from threading import Lock
from typing import BinaryIO
from uuid import uuid4

from .attachments import AttachmentStore

OUTPUT_LIMIT = 2 * 1024**2
SESSION_LIMIT = 64 * 1024**2


def redact_text(text: str, secrets: tuple[str, ...], replacement: str) -> str:
    """Scrub known credentials before writing a text preview or archive."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, replacement)
    return text


@dataclass(frozen=True)
class SavedOutput:
    id: str
    size_bytes: int
    sha256: str
    capped: bool

    @classmethod
    def from_record(cls, item: dict) -> "SavedOutput":
        # Check the format only. OUTPUT_LIMIT applies when capturing, so a
        # later change to the quota cannot stop an older log from resuming.
        identifier, size, digest, capped = (item.get(key) for key in ("id", "size_bytes", "sha256", "capped"))
        if (not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{32}", identifier)
                or type(size) is not int or size < 1
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or type(capped) is not bool):
            raise ValueError("Invalid saved output reference.")
        return cls(identifier, size, digest, capped)

    def note(self) -> str:
        cap = " The storage limit was reached." if self.capped else ""
        return f"[Saved output ID {self.id}. Use read_saved_output to read the captured bytes.{cap}]"


class OutputCapture:
    """Keep a bounded prefix of the already-redacted pipe stream."""

    def __init__(self, stream: BinaryIO, limit: int, publish: Callable[[], None], identifier: str):
        self.stream = stream
        self.limit = limit
        self.publish = publish
        self.identifier = identifier
        self.digest = hashlib.sha256()
        self.size = 0
        self.capped = False
        self.failed = False

    def add(self, chunk: bytes) -> None:
        if self.failed:
            return
        saved = chunk[:self.limit - self.size]
        try:
            if self.stream.write(saved) != len(saved):
                raise OSError("Short write while capturing tool output.")
        except OSError:
            self.failed = True
            return
        self.size += len(saved)
        self.digest.update(saved)
        self.capped = self.capped or len(saved) < len(chunk)

    def finish(self) -> SavedOutput | None:
        if self.failed or not self.size:
            return None
        try:
            self.stream.flush()
            os.fsync(self.stream.fileno())
            self.publish()
        except OSError:
            return None
        return SavedOutput(self.identifier, self.size, self.digest.hexdigest(), self.capped)


class OutputStore(AttachmentStore):
    """The log supplies output membership. A filename alone grants no access."""

    suffix = ".outputs"
    subdirectories = ()

    def __init__(self, log_path: Path):
        super().__init__(log_path)
        self._capture_lock = Lock()

    @contextmanager
    def capture(self):
        with self._capture_lock, self._directory(create=True) as directory:
            # Parallel child completions share this store. Reserve space until
            # each capture is published, counting staged files toward the cap.
            with os.scandir(directory.path if sys.platform == "win32" else directory) as entries:
                used = sum(entry.stat(follow_symlinks=False).st_size for entry in entries)
            remaining = min(OUTPUT_LIMIT, SESSION_LIMIT - used)
            identifier = uuid4().hex
            if remaining <= 0:
                with BytesIO() as stream:
                    yield OutputCapture(stream, 0, lambda: None, identifier)
                return
            pending = ".pending-" + identifier
            if sys.platform == "win32":
                with directory.stage(pending) as (stream, publish):
                    yield OutputCapture(stream, remaining, lambda: publish(identifier, replace=False), identifier)
                return

            def publish():
                os.link(pending, identifier, src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)

            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb", buffering=0) as stream:
                    yield OutputCapture(stream, remaining, publish, identifier)
            finally:
                os.unlink(pending, dir_fd=directory)

    def copy_from(self, source: "OutputStore", output: SavedOutput) -> None:
        """Preserve a verified output ID when publishing a branch's archive."""
        data = source.read_output(output)
        with self._directory(create=True) as directory:
            self._publish(directory, output.id, data)
            if sys.platform != "win32":
                os.fsync(directory)

    def lookup(self, identifier: str) -> SavedOutput:
        with self.log_path.open("rb") as log:
            for line in log:
                row = json.loads(line)
                if row.get("event") == "tool.finished":
                    output = row["data"].get("saved_output")
                    if output and output.get("id") == identifier:
                        return SavedOutput.from_record(output)
        raise ValueError("No saved output with that ID belongs to this session.")

    def output_lines(self, output: SavedOutput) -> Iterator[bytes]:
        """Stream the referenced bytes and validate the size and digest at EOF."""
        with self._directory(create=False) as directory:
            fd = (directory.open_file(output.id) if sys.platform == "win32"
                  else os.open(output.id, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory))
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != output.size_bytes:
                    raise ValueError("Saved output is damaged.")
                digest = hashlib.sha256()
                remaining = output.size_bytes
                while remaining and (line := stream.readline(remaining)):
                    remaining -= len(line)
                    digest.update(line)
                    yield line
                if remaining or stream.read(1) or digest.hexdigest() != output.sha256:
                    raise ValueError("Saved output is damaged.")

    def read_output(self, output: SavedOutput) -> bytes:
        data = bytearray()
        for line in self.output_lines(output):
            data.extend(line)
        return bytes(data)


def begin_capture(resources, store: OutputStore | None) -> OutputCapture | None:
    if store is not None:
        try:
            return resources.enter_context(store.capture())
        except OSError:
            # Output capture is optional and must not stop an approved command.
            pass
    return None


def complete_capture(capture, report, *, omitted: bool) -> str | None:
    if capture is None:
        return None
    output = capture.finish()
    if output is not None and report is not None:
        report(output)
    # Output that was not cut is already complete in the preview. A note
    # about the archive would then only add text to every later result
    # once a storage limit is reached.
    if not omitted:
        return None
    if output is not None:
        return output.note()
    if capture.capped:
        return "[Saved output unavailable: session storage limit reached.]"
    return "[Saved output could not be archived.]"
