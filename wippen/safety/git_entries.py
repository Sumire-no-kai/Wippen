"""Find and quarantine Git discovery entries introduced by a Linux shell."""

from collections.abc import Callable
import ctypes
import errno
import os
from pathlib import Path
from secrets import token_hex
import stat

from ..core.tool_registry import ToolError
from ..tools.workspace import ShellScope, open_parent


def new_git_entries(scope: ShellScope, excluded: set[Path]) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Return new entry names and the directories that could not be checked."""
    found: set[Path] = set()
    failures: set[Path] = set()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def record_failure(directory, parent, name, error):
        if isinstance(error, PermissionError):
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                # Ownership allows chmod even without write access. For a
                # foreign directory, ask the OS about write access so group
                # grants and ACLs count along with the mode bits.
                if (stat.S_ISDIR(info.st_mode) and info.st_uid != os.getuid()
                        and not os.access(name, os.W_OK, dir_fd=parent, follow_symlinks=False)):
                    return
            except (OSError, NotImplementedError):
                pass  # Report the failure if we cannot verify the exception.
        failures.add(directory)

    def walk(directory, parent, name, blocked):
        try:
            fd = os.open(name, flags, dir_fd=parent)
        except OSError as error:
            record_failure(directory, parent, name, error)
            return
        try:
            children = []
            try:
                with os.scandir(fd) as entries:
                    for entry in entries:
                        path = directory / entry.name
                        if path in blocked:
                            continue
                        if entry.name == ".git":
                            found.add(path)
                        elif entry.is_dir(follow_symlinks=False):
                            children.append(entry.name)
            except OSError as error:
                record_failure(directory, parent, name, error)
            for child in children:
                # The parent handle anchors the walk. Never descend through
                # a symlink that replaces a directory after it was listed.
                walk(directory / child, fd, child, blocked)
        finally:
            os.close(fd)

    for root in scope.scan_roots:
        # A primary checkout may be writable inside a read-only reference
        # directory. Restart the walk at each effective writable grant.
        blocked = excluded | {path for path in scope.read_only if path.is_relative_to(root)}
        if any(root.is_relative_to(path) for path in blocked):
            continue
        try:
            with open_parent(root) as parent:
                walk(root, parent, root.name or ".", blocked)
        except OSError:
            failures.add(root)
    return tuple(sorted(found - scope.git_entries)), tuple(sorted(failures))


def _rename_noreplace(parent: int, original: str, target: str) -> None:
    # Use an atomic no-replace rename. A name check before plain rename
    # cannot protect a destination concurrently created by another process.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOSYS, "Atomic no-replace rename is unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(original), parent, os.fsencode(target), 1):  # RENAME_NOREPLACE
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))


def quarantine_git_entries(
    scope: ShellScope, excluded: set[Path], report: Callable[[str], None],
) -> None:
    """Move each new entry to a sibling name outside Git discovery."""
    entries, unlisted = new_git_entries(scope, excluded)
    errors = [f"Could not check {str(directory)!r} for new Git entries." for directory in unlisted]
    for entry in entries:
        try:
            with open_parent(entry) as parent:
                while True:
                    moved = entry.with_name(f".wippen-quarantined-git-{token_hex(8)}")
                    try:
                        _rename_noreplace(parent, entry.name, moved.name)
                    except FileExistsError:
                        continue
                    break
        except OSError as exc:
            errors.append(f"Could not quarantine the new Git entry {str(entry)!r} ({exc.strerror or exc}).")
        else:
            report(f"Moved new Git entry {str(entry)!r} to {str(moved)!r}. "
                   "Confined commands cannot create Git repositories outside $TMPDIR.")
    if errors:
        errors.append("Do not run host Git in the workspace until you have inspected the paths above.")
        raise ToolError("\n".join(errors))
