"""Read UTF-8 files and update them atomically after tool approval."""

import errno
import os
import re
import stat
import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from secrets import token_hex

from ..core.file_checkpoints import FILE_COPY_LIMIT
from ..core.file_versions import UNREAD_VERSION, FileTracking, FileVersion
from ..core.tool_registry import ResourceUnavailable, Tool, ToolDefinition, ToolError
from .file_observations import observation_path
from .workspace import (
    READ_FILE_DESCRIPTION, READ_FILE_NAME, READ_FILE_PARAMETERS, ReadError, TEXT_LIMIT, Workspace, open_parent, open_text, read_text,
)

if sys.platform == "win32":
    from ..safety import windows_paths


# A CRLF is one newline, even when searching for an overlapping second match.
_NEWLINE = re.compile(r"\r\n|\r(?!\n)|(?<!\r)\n")
# An exact replacement keeps the whole decoded file and its edited copy alive.
_EDIT_BYTE_LIMIT = FILE_COPY_LIMIT


def _edit_text(content: str, old: str, new: str) -> str:
    """Match logical text and splice into the original file's character offsets."""
    bom = "\ufeff" if content.startswith("\ufeff") else ""
    includes_bom = bool(bom and old.startswith(bom))
    if bom:
        content = content[1:]
        old = old.removeprefix(bom)
    # Escape each literal fragment so only its line breaks can match different
    # bytes. Using original offsets leaves every untouched line ending alone.
    newline_pattern = f"(?:{_NEWLINE.pattern})"
    pattern = re.compile(newline_pattern.join(re.escape(part) for part in _NEWLINE.split(old)))
    # Text that keeps a carriage return was copied byte for byte from read_file,
    # so a unique exact span wins over spans that only match after normalizing.
    # Text with bare LFs may have lost its CRs and still needs a unique span.
    first = content.find(old) if "\r" in old and not includes_bom else -1
    if first >= 0 and content.find(old, first + 1) < 0:
        start, end = first, first + len(old)
    else:
        match = None
        if old:
            # An explicitly copied BOM describes the beginning of the file.
            match = pattern.match(content) if includes_bom else pattern.search(content)
        if match is None:
            raise ToolError("The original text occurs zero times. Read the file and specify exact text.")
        if not includes_bom and pattern.search(content, match.start() + 1) is not None:
            raise ToolError("The original text occurs more than once. Include more surrounding text.")
        start, end = match.span()
    if bom and start == 0:
        new = new.lstrip("\ufeff")
    line_end = _NEWLINE.search(content, start, end) or _NEWLINE.search(content, end)
    if line_end is None:
        line_end = _NEWLINE.search(content)
    if line_end is not None:
        new = _NEWLINE.sub(lambda _: line_end.group(), new)
    return bom + content[:start] + new + content[end:]


def _version(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Include inode and change time to detect replacements and external edits."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _copy_macos_xattrs(parent: int, name: str, destination: int, previous: os.stat_result,
                      *, allow_unreadable_source: bool) -> bool:
    """Use the checked source descriptor, keeping security and mode handling separate."""
    import ctypes

    fcopyfile = ctypes.CDLL(None, use_errno=True).fcopyfile
    fcopyfile.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    fcopyfile.restype = ctypes.c_int
    copyfile_xattr = 1 << 2  # COPYFILE_XATTR from <copyfile.h>.
    try:
        source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except PermissionError:
        if allow_unreadable_source:
            return False
        raise
    try:
        if _version(os.fstat(source)) != _version(previous):
            raise ToolError("The file changed before writing. Read it again.")
        if fcopyfile(source, destination, None, copyfile_xattr) != 0:
            code = ctypes.get_errno()
            if code != errno.ENOTSUP:
                raise OSError(code, os.strerror(code))
    finally:
        os.close(source)
    return True


def _opened_version(stream, path: Path) -> os.stat_result:
    # CPython's Windows fstat does not report all of the fields returned by
    # stat. The Windows reader holds the file and its parents against rename.
    return path.stat() if sys.platform == "win32" else os.fstat(stream.fileno())


def _file_digest(path: Path, expected: os.stat_result) -> str:
    """Hash the complete regular file through an anchored filesystem handle."""
    digest = sha256()
    with open_text(path) as stream:
        if _version(_opened_version(stream, path)) != _version(expected):
            raise ToolError("The file changed while checking its version. Read it again.")
        for chunk in iter(lambda: stream.buffer.read(64 * 1024), b""):
            digest.update(chunk)
        if _version(_opened_version(stream, path)) != _version(expected):
            raise ToolError("The file changed while checking its version. Read it again.")
    return digest.hexdigest()


def read_snapshot(path: Path, expected: os.stat_result) -> bytes:
    """Read a bounded pre-image from the same file identity the writer will check."""
    with open_text(path, newline="") as stream:
        if _version(_opened_version(stream, path)) != _version(expected):
            raise ToolError("The file changed while checking its version. Read it again.")
        raw = stream.buffer.read(expected.st_size + 1)
        if len(raw) != expected.st_size or _version(_opened_version(stream, path)) != _version(expected):
            raise ToolError("The file changed while reading it. Read it again.")
    return raw


def record_read_version(path: Path, initial: os.stat_result, tracking: FileTracking | None) -> None:
    """Record the complete file identity even when only one page was returned."""
    digest = _file_digest(path, initial) if tracking is not None else None
    if _version(path.stat()) != _version(initial):
        raise ToolError("The file changed while reading it. Read it again.")
    if digest is not None:
        tracking.report(FileVersion(str(observation_path(path)), digest))


def _previous_version(tracking: FileTracking, key: Path) -> FileVersion | None:
    name = str(key)
    if name in tracking.last_seen:
        return FileVersion(name, tracking.last_seen[name])
    # Logs written before spelling normalization can contain the requested
    # alias. Resolve those keys on demand without rewriting the saved events.
    for recorded, digest in reversed(tracking.last_seen.items()):
        candidate = Path(recorded)
        if candidate.parent != key.parent:
            try:
                if not candidate.parent.samefile(key.parent):
                    continue
            except OSError:
                continue
        if observation_path(key.parent / candidate.name) == key:
            return FileVersion(name, digest)
    return None


def _require_version(previous: FileVersion | None, current: str | None) -> None:
    if previous is not None and previous.sha256 == UNREAD_VERSION:
        raise ToolError("The conversation no longer contains your last read or write of this file. "
                        "Read it again before changing it.")
    if previous is not None and previous.sha256 != current:
        if current is None:
            raise ToolError("The file was deleted since you last read or wrote it. Read it again before writing.")
        raise ToolError("The file changed since you last read or wrote it. Read it again before editing.")


class VersionedFileTool(Tool):
    """Pass file state explicitly without changing the model-facing result."""

    def invoke(self, call, context):
        return self.handler(call.arguments, tracking=context.file_tracking if context is not None else None)


def _line_range(path: Path, start: int, end: int | None) -> str:
    """Read a 1-based inclusive line range with a bounded output page."""
    if end is not None and end < start:
        raise ToolError("end_line must be greater than or equal to start_line.")
    output: list[str] = []
    offset = 0
    size = 0
    with open_text(path, newline="") as stream:
        for _ in range(1, start):
            while piece := stream.readline(TEXT_LIMIT):
                offset += len(piece)
                if piece.endswith("\n"):
                    break
                if piece.endswith("\r"):
                    if len(piece) == TEXT_LIMIT:
                        # readline(size) can split CRLF at the chunk boundary.
                        position = stream.tell()
                        if stream.read(1) == "\n":
                            offset += 1
                        else:
                            stream.seek(position)
                    break
            else:
                return ""
        number = start
        while end is None or number <= end:
            line = stream.readline(TEXT_LIMIT - size + 1)
            if not line:
                break
            if size + len(line) > TEXT_LIMIT:
                if output:
                    return "".join(output) + f"\n[More text available. Continue with start_line={number}.]"
                return line[:TEXT_LIMIT] + (
                    f"\n[Line exceeds one page. Continue with offset={offset + TEXT_LIMIT}.]"
                )
            output.append(line)
            size += len(line)
            number += 1
    return "".join(output)


class FileTools:
    """Read and update files within the same workspace boundary."""

    def __init__(self, workspace: Workspace, *, bound_paths: bool = False):
        self._workspace = workspace
        self._bound_paths = bound_paths

    def read(self, args: dict, *, tracking: FileTracking | None = None) -> str:
        """Read the selected page and check that the file stayed the same."""
        start, end = args.get("start_line"), args.get("end_line")
        offset = args.get("offset") or 0
        if offset and (start is not None or end is not None):
            raise ToolError("Choose a character offset or a line range.")
        try:
            target, initial = self.read_target(args["path"])
            if not stat.S_ISREG(initial.st_mode):
                raise ToolError("Path must name a regular file.")
            if start is not None or end is not None:
                text = _line_range(target, start or 1, end)
            else:
                text = read_text(self._workspace, str(target), offset, preserve_newlines=True, expected=target)
            record_read_version(target, initial, tracking)
        except ReadError as exc:
            raise ToolError(str(exc)) from exc
        except UnicodeError as exc:
            raise ToolError("File is not valid UTF-8 text.") from exc
        except OSError as exc:
            raise ToolError("Unable to read this file.") from exc
        return text

    def edit(self, args: dict, *, tracking: FileTracking | None = None) -> str:
        """Replace one occurrence after normalizing newlines and a leading BOM."""
        try:
            target = self.write_target(args["path"])
            self._check_bound_path(args["path"], target)
            # Reject known devices before opening them. An entry can still change afterwards.
            if not stat.S_ISREG(target.lstat().st_mode):
                raise ToolError("Path must name a regular file.")
            with open_text(target, newline="") as stream:
                version = _opened_version(stream, target)
                if version.st_size > _EDIT_BYTE_LIMIT:
                    raise ToolError("This file exceeds the edit_file size limit. Use a targeted shell edit.")
                # Read one extra byte to detect growth without reserving the
                # maximum edit budget for every small file.
                raw = stream.buffer.read(version.st_size + 1)
                if len(raw) != version.st_size:
                    raise ToolError("The file changed while reading it. Read it again.")
            content = raw.decode("utf-8")
            current = sha256(raw).hexdigest() if tracking is not None else None
            key = observation_path(target) if tracking is not None else target
            observed = _previous_version(tracking, key) if tracking is not None else None
            _require_version(observed, current)
            updated = _edit_text(content, args["old_text"], args["new_text"])
            if updated == content:
                if _version(target.stat()) != _version(version):
                    raise ToolError("The file changed before writing. Read it again.")
                if tracking is not None:
                    tracking.report(FileVersion(str(key), current))
                if args["old_text"] != args["new_text"]:
                    return ("No changes were made: edit_file keeps the file's line endings and byte order mark. "
                            "Use write_file to change them.")
                return "No changes were needed."
            encoded = updated.encode("utf-8")
            if tracking is not None and tracking.capture is not None:
                tracking.capture(str(key), version.st_size, lambda: raw)
            replace_file_bytes(self._workspace, target, encoded, version)
            if tracking is not None:
                tracking.report(FileVersion(str(key), sha256(encoded).hexdigest(), "wrote"))
        except ReadError as exc:
            raise ToolError(str(exc)) from exc
        except UnicodeError as exc:
            raise ToolError("File or replacement is not valid UTF-8 text.") from exc
        except OSError as exc:
            raise ToolError("Unable to edit this file.") from exc
        return "Replaced one occurrence."

    def write(self, args: dict, *, tracking: FileTracking | None = None) -> str:
        """Create or replace a whole file without exposing a partial write."""
        try:
            target = self.write_target(args["path"], allow_missing=True)
            self._check_bound_path(args["path"], target)
            try:
                previous = target.stat()
            except FileNotFoundError:
                previous = None
            if previous is not None and not stat.S_ISREG(previous.st_mode):
                raise ToolError("Path must name a regular file.")
            key = observation_path(target) if tracking is not None else target
            if tracking is not None:
                observed = _previous_version(tracking, key)
                if observed is not None:
                    current = _file_digest(target, previous) if previous is not None else None
                    _require_version(observed, current)
            encoded = args["text"].encode("utf-8")
            if tracking is not None and tracking.capture is not None:
                tracking.capture(str(key), previous.st_size if previous is not None else None,
                                 lambda: read_snapshot(target, previous))
            metadata_preserved = replace_file_bytes(
                self._workspace, target, encoded, previous, allow_unreadable_source=True,
            )
            if tracking is not None:
                tracking.report(FileVersion(str(key), sha256(encoded).hexdigest(), "created" if previous is None else "wrote"))
        except ReadError as exc:
            raise ToolError(str(exc)) from exc
        except UnicodeError as exc:
            raise ToolError("Replacement is not valid UTF-8 text.") from exc
        except OSError as exc:
            raise ToolError("Unable to write this file.") from exc
        if not metadata_preserved:
            return "Wrote the file. Existing extended attributes could not be read and were not copied."
        return "Wrote the file."

    def _check_bound_path(self, name: str, target: Path) -> None:
        if not self._bound_paths:
            return
        unchanged = (windows_paths.same_spelling(Path(name), target) if sys.platform == "win32" else Path(name) == target)
        if not unchanged:
            raise ToolError("The file destination changed after admission.")

    def read_target(self, path: str) -> tuple[Path, os.stat_result]:
        """Check the read boundary even when no file exists to resolve strictly."""
        target = self._workspace.resolve(path, allow_missing=True)
        self._check_bound_path(path, target)
        try:
            return target, target.stat()
        except FileNotFoundError as exc:
            raise ResourceUnavailable(
                "File does not exist. Check the relative path.", absence=FileVersion(str(observation_path(target)), None),
            ) from exc

    def write_target(self, path: str, *, allow_missing: bool = False) -> Path:
        """Apply the same write boundary at admission and again inside the handler."""
        target = self._workspace.resolve(path, allow_missing=allow_missing, write=True)
        # Approved commands may update the index, objects and refs so that
        # staging and committing work. The file tools never need Git metadata.
        if ".git" in (part.casefold() for part in target.parts):
            raise ToolError("Git metadata is outside the file-writing tools.")
        if not target.parent.is_dir():
            raise ResourceUnavailable("The target's parent directory must already exist.")
        return target


def replace_file_bytes(workspace: Workspace, target: Path, data: bytes | None, previous: os.stat_result | None,
                       *, allow_unreadable_source: bool = False) -> bool:
    """Replace atomically. Report whether extended attributes could be preserved."""
    if previous is not None and not stat.S_ISREG(previous.st_mode):
        raise ToolError("Path must name a regular file.")
    if data is None:
        if previous is None:
            raise ToolError("The file no longer exists.")
        if sys.platform == "win32":
            def verify() -> None:
                checked = workspace.resolve(str(target), write=True)
                if (not windows_paths.same_spelling(checked, target)
                        or _version(target.lstat()) != _version(previous)):
                    raise ToolError("The file changed before removal.")
            with windows_paths.open_directory(target.parent) as parent:
                parent.remove_file(target.name, verify)
        else:
            with open_parent(target) as parent:
                if (workspace.resolve(str(target), write=True) != target
                        or not os.path.samestat(os.fstat(parent), target.parent.stat())
                        or _version(os.stat(target.name, dir_fd=parent, follow_symlinks=False)) != _version(previous)):
                    raise ToolError("The file changed before removal.")
                os.unlink(target.name, dir_fd=parent)
        return True
    if sys.platform == "win32":
        with windows_paths.open_directory(target.parent) as parent:
            with parent.stage(".wippen-write-" + token_hex(16)) as (stream, publish):
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                checked = workspace.resolve(str(target), allow_missing=True, write=True)
                if not windows_paths.same_spelling(checked, target):
                    raise ToolError("The file destination changed. Check its path and retry.")
                if previous is not None:
                    try:
                        current = target.lstat()
                    except FileNotFoundError:
                        current = None
                    if current is None or _version(previous) != _version(current):
                        raise ToolError("The file changed before writing. Read it again.")
                # A no-replace rename also refuses a concurrently created name.
                publish(target.name, replace=previous is not None)
        return True
    # Create, check, replace and clean up relative to one directory handle. A
    # change to a parent path must never redirect a temporary or its contents.
    metadata_preserved = True
    with open_parent(target) as parent:
        temporary = ".wippen-write-" + token_hex(16)
        # A new file gets the usual mode under the process umask, as an editor
        # would create it. A replacement starts private and then takes the
        # previous file's mode, so the old file's readers see no wider access.
        mode = 0o666 if previous is None else 0o600
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                if previous is not None:
                    if sys.platform == "darwin":
                        metadata_preserved = _copy_macos_xattrs(
                            parent, target.name, stream.fileno(), previous,
                            allow_unreadable_source=allow_unreadable_source,
                        )
                    os.fchmod(stream.fileno(), stat.S_IMODE(previous.st_mode))
                stream.flush()
                os.fsync(stream.fileno())
            if (workspace.resolve(str(target), allow_missing=True, write=True) != target
                    or not os.path.samestat(os.fstat(parent), target.parent.stat())):
                raise ToolError("The file destination changed. Check its path and retry.")
            try:
                current = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                current = None
            if ((previous is None) != (current is None)
                    or (previous is not None and _version(previous) != _version(current))):
                raise ToolError("The file changed before writing. Read it again.")
            if current is None:
                # Publishing a new name must never overwrite a concurrent creator.
                os.link(temporary, target.name, src_dir_fd=parent, dst_dir_fd=parent)
            else:
                os.replace(temporary, target.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass
    return metadata_preserved


READ_FILE_DEFINITION = ToolDefinition(READ_FILE_NAME, READ_FILE_DESCRIPTION, READ_FILE_PARAMETERS)
DEFAULT_TOOL_DEFINITIONS = (READ_FILE_DEFINITION,)


def read_file_tool(workdir: Path | Workspace) -> Tool:
    """Bind the built-in read operation to the selected workspace."""
    def read(arguments: dict) -> str:
        offset = arguments.get("offset")
        try:
            return read_text(workdir, arguments["path"], 0 if offset is None else offset)
        except ReadError as exc:
            raise ToolError(str(exc)) from exc

    if isinstance(workdir, Workspace):
        definition = replace(
            READ_FILE_DEFINITION,
            description=(
                READ_FILE_DESCRIPTION
                + " Use absolute paths for files in additional workspace directories."
            ),
            parameters={
                **READ_FILE_PARAMETERS,
                "properties": {
                    **READ_FILE_PARAMETERS["properties"],
                    "path": {"type": "string", "description": "Workspace-relative or approved absolute path"},
                },
            },
        )
        return Tool(definition, read)
    return Tool(READ_FILE_DEFINITION, read)
