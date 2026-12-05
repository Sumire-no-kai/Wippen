"""Wait outside an uv tool environment before replacing its Windows launcher."""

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
    print('Could not start uv.', file=sys.stderr)
    raise SystemExit(1)
print(f'uv finished with exit code {result}.')
raise SystemExit(result)
"""


def _parent_launcher() -> int | None:
    # The console shim waits for Python to exit before it exits itself. An
    # interactive shell launching python -m wippen should keep running.
    parent = _open(0x101000, False, os.getppid())
    if not parent:
        return None
    size = W.DWORD(32768)
    name = C.create_unicode_buffer(size.value)
    if _query(parent, 0, name, C.byref(size)) and Path(name.value).name.lower() == "wippen.exe":
        return parent
    _close(parent)
    return None


def start_after_exit(command: list[str], environment: dict[str, str], log: Path) -> None:
    """Pass native process handles so the waiter cannot mistake a recycled PID."""
    python = Path(sys.base_prefix) / "python.exe"
    if python.is_relative_to(sys.prefix) or not python.is_file():
        raise OSError("The base Python outside the uv tool environment is unavailable.")
    owner = _open(0x100000, False, os.getpid())
    if not owner:
        raise C.WinError(C.get_last_error())
    handles = [owner]
    try:
        parent = _parent_launcher()
        if parent:
            handles.append(parent)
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
