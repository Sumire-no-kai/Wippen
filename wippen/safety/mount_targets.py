"""Coordinate temporary bubblewrap mount targets across Wippen processes."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
from secrets import token_hex
import stat

from ..core.tool_registry import ToolError
from ..tools.workspace import open_parent


def runtime_directory() -> Path:
    # A fixed per-user location makes independent launches meet at the same
    # lock even when their working directories or TMPDIR settings differ.
    path = Path("/tmp") / f"wippen-offline-{os.getuid()}"
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("The offline shell runtime directory is not private.")
    return path.resolve()


def _identity(info):
    # A host editor may replace or edit a mount target while a command runs.
    # Retire our record but leave such a file exactly as the user left it.
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


@contextmanager
def _gate(runtime):
    with (runtime / "gate").open("a+b") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        yield


def _create(parent, name, directory, git_self_pointer):
    if directory:
        os.mkdir(name, mode=0o700, dir_fd=parent)
        return os.stat(name, dir_fd=parent, follow_symlinks=False)

    # Write the host inode before publishing the Git name. Opening commondir
    # directly and then writing the dot would briefly expose a zero-byte file
    # to other Git readers. link() publishes atomically and refuses to replace
    # a real pointer that appeared while the file was being prepared.
    entry = f".wippen-commondir-{token_hex(16)}" if git_self_pointer else name
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    fd = os.open(entry, flags, 0o600, dir_fd=parent)
    try:
        if git_self_pointer:
            try:
                if os.write(fd, b".") != 1:
                    raise OSError("Could not initialize the Git common-directory pointer.")
                os.link(entry, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            finally:
                os.unlink(entry, dir_fd=parent)
        return os.fstat(fd)
    finally:
        os.close(fd)


def _retire_dot(parent, path, identity):
    # Host Git does not take Wippen's lease lock. Detach the name atomically
    # before deleting anything: stat(name) followed by unlink(name) could
    # remove a new pointer installed between those two calls.
    fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        if _identity(os.fstat(fd)) != identity or os.read(fd, 2) != b".":
            return
        retired = f".wippen-retire-{token_hex(16)}"
        slot = os.open(retired, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        os.close(slot)
        try:
            os.replace(path.name, retired, src_dir_fd=parent, dst_dir_fd=parent)
        except OSError:
            os.unlink(retired, dir_fd=parent)  # Only our empty reservation exists.
            raise
        moved = os.stat(retired, dir_fd=parent, follow_symlinks=False)
        # rename changes ctime. Device, inode, size, mtime and the exact byte
        # still identify our placeholder; fd pins that inode through cleanup.
        if _identity(moved)[:4] != identity[:4] or os.pread(fd, 2, 0) != b".":
            try:
                os.link(retired, path.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            except FileExistsError as exc:
                # A second host writer also published at the original name.
                # Keep both files and report where the earlier one was saved.
                raise ToolError(f"Concurrent Git updates during cleanup. The earlier pointer is preserved at {path.with_name(retired)}.") from exc
        os.unlink(retired, dir_fd=parent)
    finally:
        os.close(fd)


def _remove_owned(parent, path, saved):
    name = path.name
    # Process versions may overlap during upgrades. Earlier leases stored just
    # the identity list and only created empty files or directories.
    identity = saved["identity"] if isinstance(saved, dict) else saved
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if _identity(info) != identity:
        return
    if stat.S_ISDIR(info.st_mode):
        os.rmdir(name, dir_fd=parent)
        return
    if isinstance(saved, dict) and saved.get("git_self_pointer"):
        if not stat.S_ISREG(info.st_mode):
            return
        _retire_dot(parent, path, identity)
    else:
        os.unlink(name, dir_fd=parent)


@contextmanager
def mount_target(runtime: Path, path: Path, *, directory: bool = False, git_self_pointer: bool = False):
    """Lease a single name; only its last user may remove our unchanged inode."""
    record = runtime / hashlib.sha256(os.fsencode(path)).hexdigest()
    with open_parent(path) as parent:
        # The gate serializes record creation/unlink with opening it. Shared
        # kernel locks then count live instances, including other processes.
        with _gate(runtime):
            lease = record.open("a+b")
            try:
                try:
                    os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    try:
                        info = _create(parent, path.name, directory, git_self_pointer)
                    except FileExistsError:
                        pass  # A host process created the file first.
                    else:
                        lease.seek(0)
                        lease.truncate()
                        saved = _identity(info)
                        if git_self_pointer:
                            saved = {"identity": saved, "git_self_pointer": True}
                        lease.write(json.dumps(saved).encode())
                        lease.flush()
                fcntl.flock(lease, fcntl.LOCK_SH)
            except BaseException:
                lease.close()
                raise
        try:
            yield
        finally:
            with _gate(runtime), lease:
                fcntl.flock(lease, fcntl.LOCK_UN)
                try:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass  # Another sandbox owns the final cleanup.
                else:
                    lease.seek(0)
                    saved = lease.read()
                    if saved:
                        try:
                            _remove_owned(parent, path, json.loads(saved))
                        except FileNotFoundError:
                            pass
                    record.unlink()
