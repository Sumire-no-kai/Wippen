"""Read bounded UTF-8 text from the selected workspace."""

from pathlib import Path

TEXT_LIMIT = 10_000
READ_FILE_NAME = "read_file"
READ_FILE_DESCRIPTION = (
    f"Read up to {TEXT_LIMIT} UTF-8 text characters relative to the working directory. "
    "Use the returned next_offset to read the next page."
)
READ_FILE_PARAMETERS = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "description": "Relative file path"},
        "offset": {
            "type": ["integer", "null"],
            "description": "Zero-based character offset. Omit or pass null to start at the beginning.",
        },
    },
    "required": ["path"],
    "additionalProperties": False,
}


class ReadError(Exception):
    """A file operation failed in a way the model can act on."""


def read_text(workdir: Path, path: str, offset: int = 0) -> str:
    """Read one bounded page and return its continuation offset when needed."""
    text = _read_page(workdir, path, offset)
    if len(text) > TEXT_LIMIT:
        next_offset = offset + TEXT_LIMIT
        return text[:TEXT_LIMIT] + f"\n[More text available. Continue with offset={next_offset} (next_offset).]"
    return text


def read_instructions(workdir: Path) -> str:
    """Load project instructions in full or report the size limit explicitly."""
    text = _read_page(workdir, "AGENTS.md", 0)
    if len(text) > TEXT_LIMIT:
        raise ReadError(f"AGENTS.md exceeds the {TEXT_LIMIT}-character instruction limit.")
    return text


def _read_page(workdir: Path, path: str, offset: int) -> str:
    """Read at most one page plus a character to detect additional content."""
    if type(offset) is not int or offset < 0:
        raise ReadError("Offset must be a nonnegative integer.")
    relative = Path(path)
    if not path or relative.is_absolute():
        raise ReadError("Give a relative path inside the working directory.")

    try:
        root = workdir.resolve(strict=True)
        target = (root / relative).resolve(strict=True)
        if not target.is_relative_to(root):
            raise ReadError("Path is outside the working directory.")
        names = (relative.name.casefold(), target.name.casefold())
        if any(name == ".env" or name.startswith(".env.") for name in names):
            raise ReadError("Environment files are private.")
        if not target.is_file():
            raise ReadError("Path must name a regular file.")
        with target.open(encoding="utf-8") as file:
            # Skip decoded characters in bounded chunks. A byte seek can land
            # inside a UTF-8 character and is not a valid text cursor.
            remaining = offset
            while remaining:
                skipped = file.read(min(remaining, TEXT_LIMIT))
                if not skipped:
                    return ""
                remaining -= len(skipped)
            return file.read(TEXT_LIMIT + 1)
    except FileNotFoundError as exc:
        raise ReadError("File does not exist. Check the relative path.") from exc
    except UnicodeError as exc:
        raise ReadError("File is not valid UTF-8 text.") from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise ReadError("Unable to read this path.") from exc
