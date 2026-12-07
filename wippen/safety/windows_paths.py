"""Local Windows paths anchored to open directory handles."""

from collections.abc import Callable
import ctypes as C
from ctypes import wintypes as W
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import msvcrt
import ntpath
import os
from pathlib import Path


def _bind(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


_kernel = C.WinDLL("kernel32", use_last_error=True)
_native = C.WinDLL("ntdll")
_INVALID = W.HANDLE(-1).value
_ATTRIBUTES = 0x80
_SYNCHRONIZE = 0x100000
_DELETE = 0x10000
_SHARE_READ_WRITE = 3
_SHARE_ALL = 7
_OPEN = 1
_CREATE = 2
_OPEN_IF = 3
_DIRECTORY = 1
_FILE = 0x40


class _UnicodeString(C.Structure):
    _fields_ = [("Length", W.USHORT), ("MaximumLength", W.USHORT), ("Buffer", W.LPWSTR)]


class _ObjectAttributes(C.Structure):
    _fields_ = [("Length", W.ULONG), ("RootDirectory", W.HANDLE), ("ObjectName", C.POINTER(_UnicodeString)),
                ("Attributes", W.ULONG), ("SecurityDescriptor", W.LPVOID), ("SecurityQualityOfService", W.LPVOID)]


class _IoStatus(C.Structure):
    _fields_ = [("Status", W.LPVOID), ("Information", C.c_size_t)]


class _AttributeTag(C.Structure):
    _fields_ = [("Attributes", W.DWORD), ("ReparseTag", W.DWORD)]


class _FileId(C.Structure):
    _fields_ = [("VolumeSerialNumber", C.c_uint64), ("FileId", C.c_ubyte * 16)]


class _Rename(C.Structure):
    _fields_ = [("ReplaceIfExists", W.BOOL), ("RootDirectory", W.HANDLE),
                ("FileNameLength", W.DWORD), ("FileName", W.WCHAR * 1)]


_create_file = _bind(_kernel, "CreateFileW", W.HANDLE, W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID,
                     W.DWORD, W.DWORD, W.HANDLE)
_close = _bind(_kernel, "CloseHandle", W.BOOL, W.HANDLE)
_get_file_info = _bind(_kernel, "GetFileInformationByHandleEx", W.BOOL, W.HANDLE, C.c_int, W.LPVOID, W.DWORD)
_set_file_info = _bind(_kernel, "SetFileInformationByHandle", W.BOOL, W.HANDLE, C.c_int, W.LPVOID, W.DWORD)
_final_name = _bind(_kernel, "GetFinalPathNameByHandleW", W.DWORD, W.HANDLE, W.LPWSTR, W.DWORD, W.DWORD)
_nt_create = _bind(_native, "NtCreateFile", W.LONG, C.POINTER(W.HANDLE), W.ULONG, C.POINTER(_ObjectAttributes),
                   C.POINTER(_IoStatus), W.LPVOID, W.ULONG, W.ULONG, W.ULONG, W.ULONG, W.LPVOID, W.ULONG)
_nt_set_file = _bind(_native, "NtSetInformationFile", W.LONG, W.HANDLE, C.POINTER(_IoStatus), W.LPVOID, W.ULONG, C.c_int)
_dos_error = _bind(_native, "RtlNtStatusToDosError", W.ULONG, W.LONG)


def check_spelling(path: Path) -> None:
    """Accept only local drive paths and ordinary Win32 file components."""
    drive, _ = ntpath.splitdrive(str(path))
    if (drive and (len(drive) != 2 or not drive[0].isascii() or not drive[0].isalpha() or not path.root)
            or path.root and not drive or any(ntpath.isreserved(part) for part in path.parts[bool(path.anchor):]
                                             if part != "..")):
        raise ValueError("Use a local Windows path without device names, alternate streams or ambiguous suffixes.")


def same_spelling(left: Path, right: Path) -> bool:
    """Compare resolved names without folding case on a case-sensitive directory."""
    return left.drive.lower() == right.drive.lower() and left.parts[1:] == right.parts[1:]


_REPARSE_POINT = 0x400
# The reparse tag's name-surrogate bit (IsReparseTagNameSurrogate) marks links, junctions and mount points: entries
# that stand for another name. Other tags keep the data in place, such as OneDrive placeholders
# (IO_REPARSE_TAG_CLOUD_*, 0x9000xx1A) and single-file compression (IO_REPARSE_TAG_WOF, 0x80000017). Checked
# 2026-12-05: https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-fscc/c8e77b37-3909-4fe6-a4ea-2b9d423b1ee4
# and https://learn.microsoft.com/en-us/windows/win32/api/winnt/nf-winnt-isreparsetagnamesurrogate
_NAME_SURROGATE = 0x20000000


def redirects(attributes: int, tag: int) -> bool:
    """Whether an entry is a reparse point that stands for another name: a link, junction or mount point."""
    return bool(attributes & _REPARSE_POINT and tag & _NAME_SURROGATE)


def _attributes(handle) -> tuple[int, int]:
    info = _AttributeTag()
    if not _get_file_info(handle, 9, C.byref(info), C.sizeof(info)):
        raise C.WinError(C.get_last_error())
    if redirects(info.Attributes, info.ReparseTag):
        raise OSError("Windows links and junctions cannot be opened by workspace file tools.")
    return info.Attributes, info.ReparseTag


def _identity(handle) -> bytes:
    info = _FileId()
    if not _get_file_info(handle, 18, C.byref(info), C.sizeof(info)):  # FileIdInfo
        raise C.WinError(C.get_last_error())
    return bytes(info)


def _path(handle) -> Path:
    length = _final_name(handle, None, 0, 0)
    if not length:
        raise C.WinError(C.get_last_error())
    name = C.create_unicode_buffer(length)
    actual = _final_name(handle, name, length, 0)
    if not 0 < actual < length:
        raise OSError("The opened Windows path could not be verified.")
    result = Path(name.value.removeprefix("\\\\?\\"))
    check_spelling(result)
    return result


def _open_child(parent, name, access, share, disposition, options):
    text = C.create_unicode_buffer(name)
    length = len(name.encode("utf-16-le"))
    string = _UnicodeString(length, length + 2, C.cast(text, W.LPWSTR))
    attrs = _ObjectAttributes(C.sizeof(_ObjectAttributes), parent, C.pointer(string), 0x40, None, None)
    handle = W.HANDLE()
    status = _nt_create(C.byref(handle), access | _ATTRIBUTES | _SYNCHRONIZE, C.byref(attrs), C.byref(_IoStatus()),
                        None, 0, share, disposition, options, None, 0)
    if status < 0:
        raise C.WinError(_dos_error(status))
    return handle


def _relative(parent, name, access, share, disposition, kind):
    if len(Path(name).parts) != 1 or ntpath.isreserved(name) or name in (".", "..") or ntpath.splitdrive(name)[0]:
        raise ValueError("Expected a single ordinary Windows filename.")
    # Open a single component without following a reparse point. Deny delete
    # sharing on directory handles so an ancestor stays in place until close.
    handle = _open_child(parent, name, access, share, disposition, kind | 0x20 | 0x200000)
    try:
        attributes, _ = _attributes(handle)
        if attributes & _REPARSE_POINT:
            # A placeholder or compressed file keeps its name. Its filter supplies
            # the contents only to a handle that does not open the reparse point
            # itself, so open it again normally and require the very same file.
            # A link swapped in between the two opens has a different identity.
            identity = _identity(handle)
            reopened = _open_child(parent, name, access, share, _OPEN, kind | 0x20)
            try:
                attributes, _ = _attributes(reopened)
                if _identity(reopened) != identity:
                    raise OSError("The Windows path changed while it was opened.")
            except BaseException:
                _close(reopened)
                raise
            _close(handle)
            handle = reopened
    except BaseException:
        _close(handle)
        raise
    return handle, attributes


def _root(anchor: str):
    handle = _create_file(anchor, _ATTRIBUTES, _SHARE_READ_WRITE, None, 3, 0x2200000, None)
    if handle == _INVALID:
        raise C.WinError(C.get_last_error())
    return handle


def resolve(path: Path, *, allow_missing: bool) -> Path:
    """Resolve case and short aliases from handles, refusing redirected components."""
    check_spelling(path)
    path = Path(ntpath.abspath(path))
    with ExitStack() as stack:
        parent = _root(path.anchor)
        stack.callback(_close, parent)
        parts = path.parts[1:]
        last = parent
        for index, name in enumerate(parts):
            try:
                last, attrs = _relative(last, name, _ATTRIBUTES, _SHARE_READ_WRITE, _OPEN, 0)
            except FileNotFoundError:
                if allow_missing:
                    return _path(last).joinpath(*parts[index:])
                raise
            stack.callback(_close, last)
            if not attrs & 0x10 and index + 1 < len(parts):
                raise NotADirectoryError(str(path))
        return _path(last)


@dataclass(frozen=True)
class Directory:
    handle: int
    path: Path

    def case_sensitive(self) -> bool:
        flags = W.ULONG()
        if not _get_file_info(self.handle, 23, C.byref(flags), C.sizeof(flags)):
            error = C.get_last_error()
            if error not in (1, 50, 87):
                raise C.WinError(error)
        return bool(flags.value & 1)

    def open_file(self, name: str):
        handle, _ = _relative(self.handle, name, 0x80000000, _SHARE_READ_WRITE, _OPEN, _FILE)
        try:
            if not same_spelling(_path(handle), self.path / name):
                raise OSError("The opened Windows filename changed after admission.")
            return msvcrt.open_osfhandle(handle.value, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _close(handle)
            raise

    def remove_file(self, name: str, verify: Callable[[], None]) -> None:
        """Delete by handle while the checked name cannot be replaced."""
        handle, _ = _relative(self.handle, name, _DELETE, 1, _OPEN, _FILE)
        try:
            if not same_spelling(_path(handle), self.path / name):
                raise OSError("The opened Windows filename changed after admission.")
            verify()
            removal = W.BOOL(True)
            if not _set_file_info(handle, 4, C.byref(removal), C.sizeof(removal)):
                raise C.WinError(C.get_last_error())
        finally:
            _close(handle)

    @contextmanager
    def stage(self, name: str):
        handle, _ = _relative(self.handle, name, 0x40000000 | _DELETE, _SHARE_ALL, _CREATE, _FILE)
        try:
            fd = msvcrt.open_osfhandle(handle.value, os.O_WRONLY | os.O_BINARY)
        except BaseException:
            _close(handle)
            raise
        with os.fdopen(fd, "wb") as stream:
            published = False

            def publish(destination: str, *, replace: bool):
                nonlocal published
                encoded = destination.encode("utf-16-le")
                size = max(C.sizeof(_Rename), _Rename.FileName.offset + len(encoded) + 2)
                buffer = C.create_string_buffer(size)
                rename = _Rename.from_buffer(buffer)
                rename.ReplaceIfExists = replace
                rename.RootDirectory = self.handle
                rename.FileNameLength = len(encoded)
                C.memmove(C.addressof(buffer) + _Rename.FileName.offset, encoded, len(encoded))
                # Use the native information class so the target is resolved
                # by the kernel from RootDirectory, even for a relative name.
                status = _nt_set_file(handle, C.byref(_IoStatus()), buffer, size, 10)
                if status < 0:
                    raise C.WinError(_dos_error(status))
                published = True

            try:
                yield stream, publish
            finally:
                if not published:
                    removal = W.BOOL(True)
                    _set_file_info(handle, 4, C.byref(removal), C.sizeof(removal))


@contextmanager
def open_directory(path: Path, *, create_from: int | None = None):
    """Open and pin the full ancestry before admitting relative file operations."""
    check_spelling(path)
    with ExitStack() as stack:
        handle = _root(path.anchor)
        stack.callback(_close, handle)
        for index, name in enumerate(path.parts[1:], 1):
            disposition = _OPEN_IF if create_from is not None and index >= create_from else _OPEN
            handle, _ = _relative(handle, name, _ATTRIBUTES, _SHARE_READ_WRITE, disposition, _DIRECTORY)
            stack.callback(_close, handle)
        if not same_spelling(_path(handle), path):
            raise OSError("The opened Windows directory changed after admission.")
        yield Directory(handle.value if isinstance(handle, W.HANDLE) else handle, path)


def open_regular(path: Path) -> int:
    path = resolve(path, allow_missing=False)
    with open_directory(path.parent) as directory:
        return directory.open_file(path.name)
