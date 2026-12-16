"""Resolve files within a session's selected working directories."""

import os
import stat
import sys
from contextlib import ExitStack, contextmanager
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from ..safety.policy import within
from ..paths import home_directory

if sys.platform == "win32":
    from ..safety import windows_paths

ENV_TEMPLATES = (".env.example", ".env.sample", ".env.template", ".env.dist")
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


class ReadOnlyPath(ReadError):
    """A known canonical destination inside a read-only grant."""

    def __init__(self, path: Path):
        super().__init__("Path is in a read-only workspace directory.")
        self.path = path


class MissingPathError(ReadError):
    """The requested path does not exist. This is a tool error, not a permission decision."""


@dataclass(frozen=True)
class WorkspaceRoot:
    """One canonical directory and the access granted to it."""

    path: Path
    load_config: bool = False
    read_only: bool = True

    @classmethod
    def from_path(
        cls, path: Path, *, load_config: bool = False, read_only: bool = True,
    ) -> "WorkspaceRoot":
        """Validate a directory before adding it to the workspace."""
        try:
            expanded = path.expanduser()
            canonical = (windows_paths.resolve(expanded, allow_missing=False) if sys.platform == "win32"
                         else expanded.resolve(strict=True))
            if not canonical.is_dir():
                raise ReadError("Workspace paths must name existing directories.")
        except (OSError, ValueError, RuntimeError) as exc:
            raise ReadError("Workspace paths must name existing directories.") from exc
        return cls(canonical, load_config, read_only)

    def record(self) -> dict:
        """Render a root for logging without loading its contents."""
        return {"path": str(self.path), "load_config": self.load_config, "read_only": self.read_only}


@dataclass(frozen=True)
class ShellScope:
    """Canonical paths shared by both OS launchers for the duration of one call."""

    writable: tuple[Path, ...]
    read_only: tuple[Path, ...]
    protected: tuple[Path, ...]
    private: tuple[Path, ...]
    git_self_pointers: frozenset[Path]
    scan_roots: tuple[Path, ...]
    git_entries: frozenset[Path]


class Workspace:
    """An ordered allowlist shared by the tools in an active session."""

    def __init__(
        self, primary: Path, added: Iterable[Path] = (), *, load_dir_config: bool = False, writable: Iterable[Path] = (),
    ):
        self._roots = [WorkspaceRoot.from_path(primary, load_config=True, read_only=False)]
        self.protected_write: tuple[Path, ...] = ()
        # Wippen's session logs and saved outputs. See check_root().
        self.state_directory: Path | None = None
        self.private_paths = tuple(home / name for home in _credential_homes() for name in (
            ".ssh", ".aws", ".gnupg", ".netrc", ".git-credentials", ".config/gh/hosts.yml",
            "Library/Keychains", ".local/share/keyrings",
        ))
        # Read-only wins even if the same root is supplied under both flags.
        for path in added:
            root = WorkspaceRoot.from_path(path, load_config=load_dir_config)
            if root.path not in {entry.path for entry in self._roots}:
                self._roots.append(root)

        for path in writable:
            root = WorkspaceRoot.from_path(path, load_config=load_dir_config, read_only=False)
            if root.path not in {entry.path for entry in self._roots}:
                self._roots.append(root)

        # Historical roots replace the active list on resume. A read-only
        # ceiling supplied at startup must still constrain a nested path.
        self._read_only_ceiling = tuple(root.path for root in self._roots if root.read_only)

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
        self.check_root(root)
        self._roots.append(root)

    def check_root(self, root: WorkspaceRoot) -> None:
        """Refuse a root inside the state directory.

        Session logs and saved outputs, including those of earlier runs, must
        stay hidden from confined commands. The CLI can hide the state
        directory only when no root lies inside it.
        """
        if self.state_directory is not None and within(root.path, self.state_directory, restrictive=True):
            raise ReadError("Wippen configuration and session state are protected.")

    def reset_additional_roots(self, roots: Iterable[WorkspaceRoot]) -> None:
        """Switch the file tools to the new session's directory grants in one step."""
        additional = {root.path: root for root in roots if root.path != self.primary}
        self._roots = [self._roots[0], *additional.values()]

    def snapshot(self) -> "Workspace":
        """Keep a child workspace fixed if the parent switches sessions."""
        workspace = Workspace(self.primary)
        workspace.protected_write = self.protected_write
        workspace.state_directory = self.state_directory
        workspace.private_paths = self.private_paths
        workspace._read_only_ceiling = self._read_only_ceiling
        workspace.reset_additional_roots(self.roots[1:])
        return workspace

    def resolve(self, name: str, *, allow_missing: bool = False, write: bool = False) -> Path:
        """Resolve a path and check the canonical destination against every root."""
        if not name:
            raise ReadError("Give a path inside the working directory.")
        requested = Path(name)
        if sys.platform == "win32":
            try:
                windows_paths.check_spelling(requested)
            except ValueError as exc:
                raise ReadError(str(exc)) from exc
        path = self.primary / requested
        if is_environment_path(path):
            raise ReadError("Environment files are private.")
        self.check_private(path)
        try:
            target = (windows_paths.resolve(path, allow_missing=allow_missing) if sys.platform == "win32"
                      else path.resolve(strict=not allow_missing))
        except FileNotFoundError as exc:
            raise MissingPathError("File does not exist. Check the relative path.") from exc
        except (OSError, ValueError, RuntimeError) as exc:
            if sys.platform == "win32":
                raise ReadError("Windows could not verify this path without following a reparse point.") from exc
            raise ReadError("Unable to read this path.") from exc
        owners = [root for root in self._roots if within(target, root.path, restrictive=root.read_only and write)]
        if not owners:
            raise ReadError("Path is outside the working directory and its explicitly added roots.")
        self.check_private(target)
        if is_environment_path(target):
            raise ReadError("Environment files are private.")
        if write and self._protects_state(path, target):
            raise ReadError("Wippen configuration and session state are protected.")
        if write:
            try:
                git_protected = is_git_control_file(path) or is_git_control_file(target) or self._git_alias(target)
            except (OSError, ValueError, RuntimeError, UnicodeError) as exc:
                raise ReadError("Git control paths could not be verified.") from exc
            if git_protected:
                raise ReadError("Git hooks and configuration are protected.")
        if write:
            if self._read_only_at(target):
                raise ReadOnlyPath(target)
        return target

    def _read_only_at(self, target: Path) -> bool:
        restrictions = (*self._read_only_ceiling, *(root.path for root in self.roots if root.read_only))
        return any(
            within(target, path, restrictive=True) and not (within(target, self.primary) and within(self.primary, path))
            for path in restrictions
        )

    def shell_scope(self, *, expand_names: bool = False) -> ShellScope:
        """Freeze current grants after approval, including physical targets of protected aliases."""
        writable = {root.path for root in self.roots if not root.read_only and not self._read_only_at(root.path)}
        read_only = set(self._read_only_ceiling) | {root.path for root in self.roots if root.read_only}
        protected = set(self.protected_write) | {root.path / ".wippen" for root in self.roots}
        protected.update(folder / "config.json" for folder in tuple(protected))
        self_pointers = set()
        scan_roots = tuple(root for root in self.roots if root.path in writable)
        git_roots = scan_roots if expand_names else self.roots
        for root, marker, admin, common in self._checkout_layouts(git_roots):
            protected.update(self._checkout_controls(marker, admin, common, self_pointers))
            # A gitfile is repository content. Only a reciprocal registration in
            # the common directory can authorize writes outside the working tree.
            if (root.path in writable and marker.is_file() and not marker.is_symlink()
                    and admin.parent == common / "worktrees"
                    and (common / "objects").is_dir() and (common / "refs").is_dir()
                    and (common / "HEAD").is_file() and (admin / "HEAD").is_file()
                    and (admin / "gitdir").is_file()
                    and self._git_pointer(admin / "gitdir") == marker):
                for location in (admin, common):
                    self.check_private(location)
                    if not self._read_only_at(location):
                        writable.add(location)
                # Other linked checkouts own their own index and configuration.
                protected.update(path for path in admin.parent.iterdir() if path != admin)
        private = set(self.private_paths)
        git_entries = set()
        if expand_names:
            self._expand_shell_names(scan_roots, read_only, protected, private, self_pointers, git_entries)
        return ShellScope(tuple(sorted(writable)), tuple(sorted(read_only)), _physical_paths(protected),
                          _physical_paths(private), frozenset(self_pointers),
                          tuple(root.path for root in scan_roots), frozenset(git_entries))

    def _expand_shell_names(self, roots, read_only, protected, private, self_pointers, git_entries):
        # Bind mounts describe names visible at launch. Scan writable grants
        # and prune any read-only directories before visiting their contents.
        def handle_scan_error(error):
            if not isinstance(error, PermissionError):
                raise error
            directory = Path(error.filename)
            # A command runs as the host user. It can chmod a directory it
            # owns, so mask the unreadable contents as a unit before launch.
            if directory.stat().st_uid == os.getuid():
                private.add(directory)

        for root in roots:
            for base, directories, files in os.walk(root.path, onerror=handle_scan_error):
                parent = Path(base)
                for name in (*directories, *files):
                    path = parent / name
                    if path in read_only:
                        continue
                    if name == ".git":
                        git_entries.add(path)
                    if is_environment_path(path):
                        private.update((path, path.resolve()))
                    elif name.casefold() == ".wippen":
                        protected.update((path, path.resolve()))
                    elif name == ".git" and parent != root.path:
                        if path.is_dir():
                            admin = path.resolve()
                        else:
                            admin = self._git_pointer(path, prefix="gitdir: ")
                        pointer = admin / "commondir"
                        common = self._git_pointer(pointer) if pointer.is_file() else admin
                        for control in self._checkout_controls(path, admin, common, self_pointers):
                            protected.update((control, control.resolve()))
                directories[:] = [
                    name for name in directories
                    if name != ".git" and parent / name not in read_only
                    and parent / name not in protected and parent / name not in private
                ]

    def check_private(self, target: Path) -> None:
        """Apply global file-content restrictions even to separately granted skill bundles."""
        try:
            # Dotfile managers often link a parent such as ~/.config, not the
            # credential itself, so compare against the fully resolved location.
            blocked = any(within(target, path, restrictive=True) or within(target, path.resolve(), restrictive=True)
                          for path in self.private_paths)
        except (OSError, ValueError, RuntimeError) as exc:
            raise ReadError("A protected path could not be verified.") from exc
        if blocked:
            raise ReadError("Credential paths are private.")

    def _git_alias(self, target: Path) -> bool:
        """Protect the physical targets of linked configuration and hooks as well as their Git names."""
        return any(within(target, path.resolve(), restrictive=True) for path in self._git_controls())

    def _git_controls(self):
        """Include common Git directories and physical hook targets of each workspace checkout."""
        for _, marker, admin, common in self._checkout_layouts(self.roots):
            yield from self._checkout_controls(marker, admin, common)

    def _checkout_layouts(self, roots):
        for root in roots:
            for directory in (root.path, *root.path.parents):
                marker = directory / ".git"
                if marker.is_dir():
                    admin = marker.resolve()
                elif marker.is_file():
                    admin = self._git_pointer(marker, prefix="gitdir: ")
                else:
                    continue
                pointer = admin / "commondir"
                common = self._git_pointer(pointer) if pointer.is_file() else admin
                yield root, marker, admin, common
                break

    def _checkout_controls(self, marker, admin, common, self_pointers=None):
        locations = {admin, common}
        # The common object store can refer to itself. A linked worktree's
        # private admin directory needs its real pointer to that object store.
        in_modules = any(p.name == "modules" and p.parent.name == ".git" for p in common.parents)
        standard_common = common.name == ".git" or in_modules
        if self_pointers is not None and standard_common and (common / "objects").is_dir() and (common / "HEAD").is_file():
            self_pointers.add(common / "commondir")
        worktrees = common / "worktrees"
        if worktrees.is_dir():
            locations.update(path for path in worktrees.iterdir() if path.is_dir() and not path.is_symlink())
        # A submodule name can have multiple path components. Identify real
        # admin roots, then skip their refs/logs and descend only into modules.
        modules = common / "modules"
        # Git can reuse this directory when it initializes a submodule.
        # Protect the entire namespace, including names that do not exist yet.
        yield modules
        if modules.is_dir():
            for base, children, files in os.walk(modules, onerror=_check_module_scan_error):
                if "HEAD" in files and "objects" in children:
                    locations.add(Path(base))
                    if self_pointers is not None and standard_common:
                        self_pointers.add(Path(base) / "commondir")
                    children[:] = [name for name in children if name == "modules"]
        for location in locations:
            for name in ("config", "config.worktree", "hooks", "commondir", "gitdir"):
                yield location / name
            hooks = location / "hooks"
            if hooks.is_dir():
                self.check_private(hooks.resolve())
                yield from (hook for hook in hooks.iterdir() if hook.is_symlink())
        if marker.is_file():
            yield marker

    def _git_pointer(self, marker: Path, prefix: str = "") -> Path:
        """Read bounded Git path metadata without running a repository command."""
        source = marker.resolve(strict=True)
        self.check_private(source)
        if is_environment_path(source):
            raise ReadError("A Git directory pointer names a private file.")
        with open_text(source) as stream:
            value = stream.read(4097).rstrip("\r\n")
        if len(value) > 4096 or not value.startswith(prefix) or not value[len(prefix):]:
            raise ReadError("The Git directory pointer is invalid.")
        return (marker.parent / value[len(prefix):]).resolve()

    def _protects_state(self, path: Path, target: Path) -> bool:
        if any(part.casefold() == ".wippen" for part in (*path.parts, *target.parts)):
            return True
        # A project config can be a symlink to a regular file in the same
        # project. Editing its physical name would still alter the next policy.
        for folder in (*self.protected_write, *(root.path / ".wippen" for root in self.roots)):
            if within(target, folder.resolve(), restrictive=True) or within(target, (folder / "config.json").resolve(), restrictive=True):
                return True
        return False


def _check_module_scan_error(error: OSError) -> None:
    # The whole modules tree is protected from writes. A directory the user
    # cannot search cannot supply a hook, and confined commands cannot chmod
    # it to gain access. A searchable directory can still supply a known hook
    # name, so failure to enumerate its aliases must stop the launch.
    if isinstance(error, PermissionError) and error.filename and not os.access(error.filename, os.X_OK):
        return
    raise error


def _physical_paths(paths: Iterable[Path]) -> tuple[Path, ...]:
    # Keep both spellings when a parent, or the leaf itself, is a symlink.
    return tuple(sorted({entry for path in paths for entry in (path, path.resolve())}))


def _credential_homes() -> tuple[Path, ...]:
    """Home directories whose credential locations are private.

    Tools follow `$HOME`, but Wippen can run with it pointing elsewhere. The
    account's own home from the password database keeps its credentials
    masked then too.
    """
    homes = [home_directory()]
    if os.name == "posix":
        import pwd

        try:
            account = Path(pwd.getpwuid(os.getuid()).pw_dir)
        except KeyError:
            # An account without a password database entry has only $HOME.
            account = None
        if account is not None and account.is_absolute() and account not in homes:
            homes.append(account)
    return tuple(homes)


def is_git_control_file(target: Path) -> bool:
    """Recognize regular, linked, submodule and bare Git administrative directories.

    Linked worktrees may store their private and common directories under names
    other than .git. Check their on-disk markers without launching repository code.
    """
    if target.name.casefold() == ".git":
        # A worktree's gitfile selects the administrative directory, including
        # its hooks. Replacing this pointer would replace the protected configuration.
        return True
    for parent in target.parents:
        parts = target.relative_to(parent).parts
        first = parts[0].casefold()
        if first not in ("hooks", "config", "config.worktree", "commondir", "gitdir"):
            continue
        if parent.name.casefold() == ".git" or (
            (parent / "HEAD").is_file() and ((parent / "objects").is_dir() or (parent / "commondir").is_file())
        ):
            return True
    return False


@contextmanager
def open_parent(target: Path):
    """Walk the canonical parent using handles so a substituted symlink is never followed."""
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise ReadError("This platform cannot safely open a workspace directory for this operation.")
    # A path lookup needs only search permission on each directory. Linux O_PATH
    # and macOS O_SEARCH handles match that, so an execute-only ancestor works;
    # they serve only as anchors for the *at calls and fstat.
    access = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))
    flags = access | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as handles:
        parent = os.open(target.anchor, flags)
        handles.callback(os.close, parent)
        for component in target.parent.parts[1:]:
            parent = os.open(component, flags, dir_fd=parent)
            handles.callback(os.close, parent)
        yield parent


@contextmanager
def open_text(target: Path, *, newline=None, errors="strict"):
    """Open a checked file by its directory handle and inspect the opened object before reading."""
    if sys.platform == "win32":
        with windows_paths.open_directory(target.parent) as parent:
            with os.fdopen(parent.open_file(target.name), encoding="utf-8", newline=newline, errors=errors) as stream:
                yield stream
        return
    with open_parent(target) as parent:
        descriptor = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(descriptor, encoding="utf-8", newline=newline, errors=errors) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ReadError("Path must name a regular file.")
            yield stream


def is_environment_path(path: Path) -> bool:
    """Block environment files and path components such as an environment directory."""
    for index, component in enumerate(path.parts):
        name = component.casefold()
        if name == ".env":
            return True
        if name.startswith(".env.") and (index != len(path.parts) - 1 or name not in ENV_TEMPLATES):
            return True
    return False


def read_text(
    workdir: Path | Workspace, path: str, offset: int = 0, *, preserve_newlines: bool = False, expected: Path | None = None,
) -> str:
    """Read one bounded page and return its continuation offset when needed."""
    text = _read_page(workdir, path, offset, preserve_newlines=preserve_newlines, expected=expected)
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
    workdir: Path | Workspace, path: str, offset: int, *, preserve_newlines: bool = False, expected: Path | None = None,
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
    if expected is not None and target != expected:
        raise ReadError("The file destination changed after admission.")
    try:
        if not target.is_file():
            raise ReadError("Path must name a regular file.")
        with open_text(target, newline="" if preserve_newlines else None) as file:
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
