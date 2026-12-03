"""Coordinate temporary bubblewrap mount targets across Wippen processes."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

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


def _create(parent, name, content, directory):
    if directory:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    elif content:
        # Git readers must see the complete pointer at first lookup. Linking a
        # prepared inode installs it exclusively without an empty-file interval.
        with NamedTemporaryFile(dir=f"/proc/self/fd/{parent}") as source:
            source.write(content)
            source.flush()
            os.link(source.name, name, dst_dir_fd=parent)
    else:
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        os.close(fd)


@contextmanager
def mount_target(runtime: Path, path: Path, *, content: bytes = b"", directory: bool = False):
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
                        _create(parent, path.name, content, directory)
                    except FileExistsError:
                        pass  # A host process created the file first.
                    else:
                        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                        lease.seek(0)
                        lease.truncate()
                        lease.write(json.dumps(_identity(info)).encode())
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
                            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                        except FileNotFoundError:
                            pass
                        else:
                            if _identity(info) == json.loads(saved):
                                if stat.S_ISDIR(info.st_mode):
                                    os.rmdir(path.name, dir_fd=parent)
                                else:
                                    os.unlink(path.name, dir_fd=parent)
                    record.unlink()
