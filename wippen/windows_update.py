"""Wait for Wippen to exit before an update replaces its Windows launcher."""

import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import subprocess
import sys


_kernel = C.WinDLL("kernel32", use_last_error=True)
_open = _kernel.OpenProcess
_open.restype = W.HANDLE
_open.argtypes = (W.DWORD, W.BOOL, W.DWORD)
_query = _kernel.QueryFullProcessImageNameW
_query.restype = W.BOOL
_query.argtypes = (W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD))
_close = _kernel.CloseHandle
_close.restype = W.BOOL
_close.argtypes = (W.HANDLE,)
_snapshot = _kernel.CreateToolhelp32Snapshot
_snapshot.restype = W.HANDLE
_snapshot.argtypes = (W.DWORD, W.DWORD)
_times = _kernel.GetProcessTimes
_times.restype = W.BOOL
_times.argtypes = (W.HANDLE, *(C.POINTER(W.FILETIME),) * 4)
_PROCESS_ACCESS = 0x101000  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION


class _ProcessEntry(C.Structure):
    _fields_ = [
        ("size", W.DWORD), ("usage", W.DWORD), ("pid", W.DWORD),
        ("heap", C.c_size_t), ("module", W.DWORD), ("threads", W.DWORD),
        ("parent", W.DWORD), ("priority", W.LONG), ("flags", W.DWORD), ("image", W.WCHAR * 260),
    ]


_first = _kernel.Process32FirstW
_next = _kernel.Process32NextW
for _enumerate_process in (_first, _next):
    _enumerate_process.restype = W.BOOL
    _enumerate_process.argtypes = (W.HANDLE, C.POINTER(_ProcessEntry))

_AFTER_EXIT = """
import ctypes as C, subprocess, sys
from ctypes import wintypes as W
kernel = C.WinDLL('kernel32', use_last_error=True)
wait = kernel.WaitForSingleObject
wait.argtypes = W.HANDLE, W.DWORD
wait.restype = W.DWORD
close = kernel.CloseHandle
close.argtypes = W.HANDLE,
handles = [int(value) for value in sys.argv[1].split(',')]
for handle in handles:
    if wait(handle, 60000) != 0:
        print('Could not wait for the Wippen launcher to exit. Run wippen update again.', file=sys.stderr)
        raise SystemExit(1)
    close(handle)
try:
    result = subprocess.call(sys.argv[2:])
except OSError:
    print('Could not start the updater.', file=sys.stderr)
    raise SystemExit(1)
print(f'The update finished with exit code {result}.')
raise SystemExit(result)
"""


def _process_parents() -> dict[int, int]:
    snapshot = _snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == C.c_void_p(-1).value:
        raise C.WinError(C.get_last_error())
    try:
        parents = {}
        entry = _ProcessEntry()
        entry.size = C.sizeof(entry)
        found = _first(snapshot, C.byref(entry))
        while found:
            parents[entry.pid] = entry.parent
            found = _next(snapshot, C.byref(entry))
        if C.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise C.WinError(C.get_last_error())
        return parents
    finally:
        _close(snapshot)


def _process_image(handle: int) -> Path | None:
    size = W.DWORD(32768)
    name = C.create_unicode_buffer(size.value)
    if _query(handle, 0, name, C.byref(size)):
        return Path(name.value)
    return None


def _created_at(handle: int) -> int:
    created, exited, kernel, user = (W.FILETIME() for _ in range(4))
    if not _times(handle, C.byref(created), C.byref(exited), C.byref(kernel), C.byref(user)):
        raise C.WinError(C.get_last_error())
    return (created.dwHighDateTime << 32) | created.dwLowDateTime


def _append_launcher_handles(handles: list[int], prefix: Path) -> None:
    # A Windows venv may redirect through Scripts/python.exe before running
    # base Python. Include that redirector and the outer wippen.exe so uv
    # cannot start replacing either binary while it is still executing.
    parents = _process_parents()
    pid = os.getpid()
    younger = _created_at(handles[0])
    scripts = prefix / "Scripts"
    while parent := parents.get(pid):
        handle = _open(_PROCESS_ACCESS, False, parent)
        if not handle:
            break
        try:
            image = _process_image(handle)
            created = _created_at(handle)
            if image is None or created >= younger:
                break
            name = image.name.lower()
            if name != "wippen.exe" and not (image.parent == scripts and name in {"python.exe", "pythonw.exe"}):
                break
            handles.append(handle)
            handle = None
            pid, younger = parent, created
        finally:
            if handle:
                _close(handle)


def start_after_exit(command: list[str], environment: dict[str, str], log: Path, *, python: Path | None = None) -> None:
    """Pass native process handles so the waiter cannot mistake a recycled PID.

    By default the waiter runs the base Python outside a uv tool environment,
    because uv may replace that environment. A pip update leaves the running
    interpreter in place, so it may pass that interpreter as `python`.
    """
    if python is None:
        python = Path(sys.base_prefix) / "python.exe"
        if python.is_relative_to(sys.prefix):
            raise OSError("The base Python outside the uv tool environment is unavailable.")
    if not python.is_file():
        raise OSError("The Python that waits for Wippen to exit is unavailable.")
    owner = _open(_PROCESS_ACCESS, False, os.getpid())
    if not owner:
        raise C.WinError(C.get_last_error())
    handles = [owner]
    try:
        _append_launcher_handles(handles, Path(sys.prefix))
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles.copy()})
        argv = [str(python), "-I", "-c", _AFTER_EXIT, ",".join(map(str, handles)), *command]
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("wb") as output:
            subprocess.Popen(argv, env=environment, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                             startupinfo=startup, creationflags=subprocess.CREATE_NO_WINDOW, close_fds=True)
    finally:
        for handle in handles:
            _close(handle)
