"""Resolve files within a session's selected working directories."""

from collections.abc import Iterable
from dataclasses import dataclass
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
    """A workspace operation failed in a way the model can act on."""


@dataclass(frozen=True)
class WorkspaceRoot:
    """One canonical directory and the access granted to it."""

    path: Path
    load_config: bool = False
    read_only: bool = False

    @classmethod
    def from_path(
        cls, path: Path, *, load_config: bool = False, read_only: bool = False,
    ) -> "WorkspaceRoot":
        """Validate a directory before adding it to the workspace."""
        try:
            canonical = path.expanduser().resolve(strict=True)
            if not canonical.is_dir():
                raise ReadError("Workspace paths must name existing directories.")
        except (OSError, ValueError, RuntimeError) as exc:
            raise ReadError("Workspace paths must name existing directories.") from exc
        return cls(canonical, load_config, read_only)

    def record(self) -> dict:
        """Render a root for logging without loading its contents."""
        return {"path": str(self.path), "load_config": self.load_config, "read_only": self.read_only}


class Workspace:
    """An ordered allowlist shared by the tools in an active session."""

    def __init__(
        self, primary: Path, added: Iterable[Path] = (), *, load_dir_config: bool = False,
    ):
        self._roots = [WorkspaceRoot.from_path(primary, load_config=True)]
        for path in added:
            root = WorkspaceRoot.from_path(path, load_config=load_dir_config)
            if root.path not in {entry.path for entry in self._roots}:
                self._roots.append(root)

    @property
    def roots(self) -> tuple[WorkspaceRoot, ...]:
        """Return the primary root followed by additional roots in input order."""
        return tuple(self._roots)

    @property
    def primary(self) -> Path:
        """Return the directory used to resolve relative paths."""
        return self._roots[0].path

    def add_root(self, root: WorkspaceRoot) -> None:
        """Register a validated root without changing existing root permissions."""
        if any(entry.path == root.path for entry in self._roots):
            raise ReadError("That directory is already in the workspace.")
        self._roots.append(root)

    def reset_additional_roots(self, roots: Iterable[WorkspaceRoot]) -> None:
        """Switch the file tools to the new session's directory grants in one step."""
        additional = {root.path: root for root in roots if root.path != self.primary}
        self._roots = [self._roots[0], *additional.values()]

    def snapshot(self) -> "Workspace":
        """Give a child read tools whose paths remain fixed if the parent switches."""
        workspace = Workspace(self.primary)
        workspace.reset_additional_roots(self.roots[1:])
        return workspace

    def resolve(self, name: str, *, allow_missing: bool = False, write: bool = False) -> Path:
        """Resolve a path and check the canonical destination against every root."""
        if not name:
            raise ReadError("Give a path inside the working directory.")
        requested = Path(name)
        path = self.primary / requested
        if is_environment_path(path):
            raise ReadError("Environment files are private.")
        try:
            target = path.resolve(strict=not allow_missing)
        except FileNotFoundError as exc:
            raise ReadError("File does not exist. Check the relative path.") from exc
        except (OSError, ValueError, RuntimeError) as exc:
            raise ReadError("Unable to read this path.") from exc
        owners = [root for root in self._roots if target.is_relative_to(root.path)]
        if not owners:
            raise ReadError("Path is outside the working directory and its explicitly added roots.")
        if is_environment_path(target):
            raise ReadError("Environment files are private.")
        if write and any(root.read_only for root in owners):
            raise ReadError("Path is in a read-only workspace directory.")
        return target


def is_environment_path(path: Path) -> bool:
    """Block environment files and path components such as an environment directory."""
    templates = {".env.example", ".env.sample", ".env.template", ".env.dist"}
    for index, component in enumerate(path.parts):
        name = component.casefold()
        if name == ".env":
            return True
        if name.startswith(".env.") and (index != len(path.parts) - 1 or name not in templates):
            return True
    return False


def read_text(
    workdir: Path | Workspace, path: str, offset: int = 0, *, preserve_newlines: bool = False,
) -> str:
    """Read one bounded page and return its continuation offset when needed."""
    text = _read_page(workdir, path, offset, preserve_newlines=preserve_newlines)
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


def _read_page(
    workdir: Path | Workspace, path: str, offset: int, *, preserve_newlines: bool = False,
) -> str:
    """Read at most one page plus a character to detect additional content."""
    if type(offset) is not int or offset < 0:
        raise ReadError("Offset must be a nonnegative integer.")
    if isinstance(workdir, Path):
        # A plain root preserves stage 1's relative-only file reader.
        if not path or Path(path).is_absolute():
            raise ReadError("Give a relative path inside the working directory.")
        workdir = Workspace(workdir)

    target = workdir.resolve(path)
    try:
        if not target.is_file():
            raise ReadError("Path must name a regular file.")
        with target.open(encoding="utf-8", newline="" if preserve_newlines else None) as file:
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
