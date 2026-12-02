"""Read UTF-8 files and update them atomically after tool approval."""

import os
import stat
from dataclasses import replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..core.tool_registry import Tool, ToolDefinition, ToolError
from .workspace import (
    READ_FILE_DESCRIPTION, READ_FILE_NAME, READ_FILE_PARAMETERS, ReadError, TEXT_LIMIT, Workspace, read_text,
)


def _version(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Include inode and change time to detect replacements and external edits."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _line_range(path: Path, start: int, end: int | None) -> str:
    """Read a 1-based inclusive line range with a bounded output page."""
    if end is not None and end < start:
        raise ToolError("end_line must be greater than or equal to start_line.")
    output: list[str] = []
    offset = 0
    size = 0
    with path.open(encoding="utf-8", newline="") as stream:
        for number, line in enumerate(stream, 1):
            if number < start:
                offset += len(line)
                continue
            if end is not None and number > end:
                break
            if size + len(line) > TEXT_LIMIT:
                if output:
                    return "".join(output) + f"\n[More text available. Continue with start_line={number}.]"
                return line[:TEXT_LIMIT] + (
                    f"\n[Line exceeds one page. Continue with offset={offset + TEXT_LIMIT}.]"
                )
            output.append(line)
            size += len(line)
    return "".join(output)


class FileTools:
    """Hold only the file versions explicitly observed in this session."""

    def __init__(self, workspace: Workspace):
        self._workspace = workspace
        self._seen: dict[Path, tuple[int, int, int, int, int]] = {}

    def read(self, args: dict) -> str:
        """Read the selected page and remember its file version for a later edit."""
        start, end = args.get("start_line"), args.get("end_line")
        offset = args.get("offset") or 0
        if offset and (start is not None or end is not None):
            raise ToolError("Choose a character offset or a line range.")
        try:
            target = self._workspace.resolve(args["path"])
            initial = target.stat()
            if not stat.S_ISREG(initial.st_mode):
                raise ToolError("Path must name a regular file.")
            if start is not None or end is not None:
                text = _line_range(target, start or 1, end)
            else:
                text = read_text(self._workspace, str(target), offset, preserve_newlines=True)
            if _version(target.stat()) != _version(initial):
                raise ToolError("The file changed while reading it. Read it again.")
        except ReadError as exc:
            raise ToolError(str(exc)) from exc
        except UnicodeError as exc:
            raise ToolError("File is not valid UTF-8 text.") from exc
        except OSError as exc:
            raise ToolError("Unable to read this file.") from exc
        self._seen[target] = _version(initial)
        return text

    def edit(self, args: dict) -> str:
        """Replace a single exact occurrence in a previously read, unchanged file."""
        try:
            target = self._write_target(args["path"])
            self._require_fresh_read(target, target.stat())
            with target.open(encoding="utf-8", newline="") as stream:
                version = os.fstat(stream.fileno())
                self._require_fresh_read(target, version)
                content = stream.read()
            old, new = args["old_text"], args["new_text"]
            offset = content.find(old)
            if offset < 0:
                raise ToolError("The original text occurs zero times. Read the file and specify exact text.")
            if content.find(old, offset + 1) >= 0:
                raise ToolError("The original text occurs more than once. Include more surrounding text.")
            updated = content[:offset] + new + content[offset + len(old):]
            _replace_file(self._workspace, target, updated, version)
        except ReadError as exc:
            raise ToolError(str(exc)) from exc
        except UnicodeError as exc:
            raise ToolError("File or replacement is not valid UTF-8 text.") from exc
        except OSError as exc:
            raise ToolError("Unable to edit this file.") from exc
        self._seen.pop(target, None)
        return "Replaced one occurrence. Read the file again before another edit."

    def write(self, args: dict) -> str:
        """Create or replace a whole file without exposing a partial write."""
        try:
            target = self._write_target(args["path"], allow_missing=True)
            try:
                previous = target.stat()
            except FileNotFoundError:
                previous = None
            _replace_file(self._workspace, target, args["text"], previous)
        except ReadError as exc:
            raise ToolError(str(exc)) from exc
        except UnicodeError as exc:
            raise ToolError("Replacement is not valid UTF-8 text.") from exc
        except OSError as exc:
            raise ToolError("Unable to write this file.") from exc
        self._seen.pop(target, None)
        return "Wrote the file. Read it before using edit_file."

    def _write_target(self, path: str, *, allow_missing: bool = False) -> Path:
        target = self._workspace.resolve(path, allow_missing=allow_missing, write=True)
        if ".git" in (part.casefold() for part in target.parts):
            raise ToolError("Git metadata is outside the file-writing tools.")
        if not target.parent.is_dir():
            raise ToolError("The target's parent directory must already exist.")
        return target

    def _require_fresh_read(self, target: Path, info: os.stat_result) -> None:
        if target not in self._seen:
            raise ToolError("Read the file in this session before editing it.")
        if self._seen[target] != _version(info):
            raise ToolError("The file changed after it was read. Read it again before editing.")


def _replace_file(workspace: Workspace, target: Path, text: str, previous: os.stat_result | None) -> None:
    """Write beside the destination and verify scope and version before replacement."""
    if previous is not None and not stat.S_ISREG(previous.st_mode):
        raise ToolError("Path must name a regular file.")
    temporary = None
    try:
        with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text.encode("utf-8"))
            if previous is not None:
                os.fchmod(stream.fileno(), stat.S_IMODE(previous.st_mode))
            stream.flush()
            os.fsync(stream.fileno())
        if workspace.resolve(str(target), allow_missing=True, write=True) != target:
            raise ToolError("The file destination changed. Check its path and retry.")
        try:
            current = target.stat()
        except FileNotFoundError:
            current = None
        if ((previous is None) != (current is None)
                or (previous is not None and current is not None and _version(previous) != _version(current))):
            raise ToolError("The file changed before writing. Read it again.")
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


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
