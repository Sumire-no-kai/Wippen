"""Choose file-version keys using the names exposed by the filesystem."""

from array import array
from functools import lru_cache
import os
import sys
from pathlib import Path

if sys.platform == "win32":
    from ..safety import windows_paths
    _GET_PATH = None
else:
    import fcntl
    _GET_PATH = getattr(fcntl, "F_GETPATH", None)


@lru_cache(maxsize=64)
def _entries(parent: Path, stamp: tuple[int, ...]) -> dict[str, int]:
    """Share one name scan until the directory's identity or contents change."""
    with os.scandir(parent) as entries:
        return {entry.name: entry.inode() for entry in entries}


def _names(parent: Path) -> dict[str, int]:
    info = parent.stat()
    return _entries(parent, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns))


def _descriptor_path(path: Path) -> Path | None:
    if _GET_PATH is None or not hasattr(os, "O_EVTONLY"):
        return None
    try:
        # Query the pathname without opening the entry for data reads.
        fd = os.open(path, os.O_EVTONLY | os.O_NOFOLLOW)
        try:
            name = fcntl.fcntl(fd, _GET_PATH, bytes(1024)).partition(b"\0")[0]
        finally:
            os.close(fd)
    except OSError:
        return None
    return Path(os.fsdecode(name)) if name.startswith(b"/") else None


def _existing_spelling(path: Path) -> Path:
    """Recover the on-disk spelling of each existing component."""
    if path == path.parent:
        return path
    spelling = _descriptor_path(path)
    if spelling is not None:
        return spelling
    parent = _existing_spelling(path.parent)
    name = path.name
    try:
        info = path.lstat()
        if _other_case_reaches(parent, name, info) is False:
            # On a case-sensitive directory a successful lookup already used
            # the on-disk name. Listing is only needed where aliases resolve.
            return parent / name
        names = _names(parent)
        if name not in names:
            # Match a resolved alias by filesystem identity. If multiple real
            # names are hard-linked, prefer the case variant of this name.
            matches = [entry for entry, inode in names.items() if inode == info.st_ino]
            matching_case = [entry for entry in matches if entry.casefold() == name.casefold()]
            candidates = matching_case or matches
            if len(candidates) == 1 and os.path.samestat(info, (parent / candidates[0]).lstat()):
                name = candidates[0]
    except OSError:
        # An execute-only parent can allow lookup but deny enumeration.
        pass
    return parent / name


def _other_case_reaches(parent: Path, name: str, info: os.stat_result) -> bool | None:
    """Ask the directory directly whether another case of an existing name reaches the same file.

    One lookup answers this for the common case. None means the lookup failed
    for another reason, so the caller falls back to the slower checks.
    """
    other = name.swapcase()
    if other == name:
        # Without cased letters no case alias exists.
        return False
    try:
        return os.path.samestat(info, (parent / other).lstat())
    except FileNotFoundError:
        return False
    except OSError:
        return None


def _case_insensitive(parent: Path, name: str) -> bool:
    """Check how this directory handles ASCII case, including when empty."""
    try:
        answer = _other_case_reaches(parent, name, (parent / name).lstat())
    except OSError:
        answer = None  # The name is absent, so it cannot answer for its directory.
    if answer is not None:
        return answer
    if _GET_PATH is not None:
        try:
            # Darwin's _PC_CASE_SENSITIVE is not in Python's pathconf_names.
            value = os.pathconf(parent, 11)
        except OSError:
            pass
        else:
            if value in (0, 1):
                return value == 0
    try:
        names = _names(parent)
        for name in names:
            if name.isascii() and name.swapcase() != name:
                other = name.swapcase()
                if other in names:
                    return False
                return os.path.samestat((parent / name).lstat(), (parent / other).lstat())
    except FileNotFoundError:
        return False  # An existing name's alternate spelling did not resolve.
    except OSError:
        pass

    if hasattr(os, "getxattr"):
        try:
            case_flag = os.getxattr(parent, "system.wsl_case_sensitive")
        except OSError:
            pass
        else:
            if case_flag in (b"0", b"1", b"\0", b"\1"):
                return case_flag in (b"0", b"\0")
    if hasattr(os, "O_PATH"):
        # Linux FS_IOC_GETFLAGS is encoded as _IOR('f', 1, long).
        flags = array("l", [0])
        request = (2 << 30) | (flags.itemsize << 16) | (ord("f") << 8) | 1
        try:
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.ioctl(fd, request, flags)
            finally:
                os.close(fd)
        except OSError:
            pass
        else:
            return bool(flags[0] & 0x40000000)  # FS_CASEFOLD_FL
    return False


def observation_path(path: Path) -> Path:
    """Use one absolute spelling for both present and absent ASCII names."""
    if sys.platform == "win32":
        spelling = windows_paths.resolve(path, allow_missing=True)
        # Short aliases resolve to the same long name. Keep one spelling for
        # absent and existing names while respecting case-sensitive NTFS folders.
        if not spelling.name or not spelling.parent.is_dir():
            return spelling
        with windows_paths.open_directory(spelling.parent) as parent:
            return spelling if parent.case_sensitive() else spelling.with_name(spelling.name.lower())
    spelling = _existing_spelling(path)
    name = spelling.name
    if name.isascii() and name != name.lower() and _case_insensitive(spelling.parent, name):
        return spelling.with_name(name.lower())
    return spelling
