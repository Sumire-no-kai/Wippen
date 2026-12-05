"""Run the native PowerShell process tree under one Wippen-owned Job Object."""

from base64 import b64encode
from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
from pathlib import Path
import subprocess
import sys
from threading import Thread
from time import monotonic

from .powershell_output import plain_text


_kernel = C.WinDLL("kernel32", use_last_error=True)


def _bind(name, result, *arguments):
    function = getattr(_kernel, name)
    function.restype = result
    function.argtypes = arguments
    return function


class _BasicLimits(C.Structure):
    _fields_ = [("ProcessTime", C.c_int64), ("JobTime", C.c_int64), ("Flags", W.DWORD),
                ("MinimumWorkingSet", C.c_size_t), ("MaximumWorkingSet", C.c_size_t), ("ActiveProcesses", W.DWORD),
                ("Affinity", C.c_size_t), ("Priority", W.DWORD), ("SchedulingClass", W.DWORD)]


class _ExtendedLimits(C.Structure):
    _fields_ = [("BasicLimits", _BasicLimits), ("IoCounters", C.c_uint64 * 6),
                ("ProcessMemory", C.c_size_t), ("JobMemory", C.c_size_t),
                ("PeakProcessMemory", C.c_size_t), ("PeakJobMemory", C.c_size_t)]


_create_job = _bind("CreateJobObjectW", W.HANDLE, W.LPVOID, W.LPCWSTR)
_open_process = _bind("OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
_assign = _bind("AssignProcessToJobObject", W.BOOL, W.HANDLE, W.HANDLE)
_set_job = _bind("SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, W.LPVOID, W.DWORD)
_close = _bind("CloseHandle", W.BOOL, W.HANDLE)
_system_dir = _bind("GetSystemDirectoryW", W.UINT, W.LPWSTR, W.UINT)

# Prepared before the approved command:
# - Windows PowerShell writes text to a pipe in the console's code page, which is not UTF-8 on most systems (code page
#   936 on Chinese Windows, 437 on US English). Wippen decodes command output as UTF-8, so switch PowerShell's output,
#   and what it pipes to native programs, to UTF-8.
# - With redirected output, progress records, such as "Preparing modules for first use" when a cmdlet's module loads,
#   reach stderr as serialized #< CLIXML. A command's result never needs them.
_PRELUDE = ("$ProgressPreference = 'SilentlyContinue'\n"
            "try { [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            "$OutputEncoding = [Console]::OutputEncoding } catch { }\n")

# Error output is kept whole until the command ends, so bound it separately.
_ERROR_LIMIT = 1024 * 1024

# Start a trusted supervisor which cannot spawn the shell until the parent has
# assigned it to the job. Closing the gate without a byte means launch failed.
_SUPERVISOR = """
import subprocess, sys
if sys.stdin.buffer.read(1) != b'1':
    raise SystemExit(1)
raise SystemExit(subprocess.call(sys.argv[1:], stdin=subprocess.DEVNULL))
"""


@contextmanager
def _job():
    handle = _create_job(None, None)
    if not handle:
        raise C.WinError(C.get_last_error())
    try:
        limits = _ExtendedLimits()
        limits.BasicLimits.Flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _set_job(handle, 9, C.byref(limits), C.sizeof(limits)):
            raise C.WinError(C.get_last_error())
        yield handle
    finally:
        _close(handle)


def _admit(job, pid):
    # Assignment requires PROCESS_SET_QUOTA and PROCESS_TERMINATE. The caller
    # still holds Popen's process handle, so the PID cannot be reused here.
    process = _open_process(0x101, False, pid)
    if not process:
        raise C.WinError(C.get_last_error())
    try:
        if not _assign(job, process):
            raise C.WinError(C.get_last_error())
    finally:
        _close(process)


def _powershell() -> Path:
    directory = C.create_unicode_buffer(32768)
    length = _system_dir(directory, len(directory))
    if not 0 < length < len(directory):
        raise C.WinError(C.get_last_error())
    return Path(directory.value) / "WindowsPowerShell" / "v1.0" / "powershell.exe"


def execute(command, directory, environment, timeout, cancelled, add_output) -> int:
    """Bound waits and drain stdout and stderr without selecting a Windows pipe.

    Standard output streams through as it arrives. Standard error is kept apart and added after it, because Windows
    PowerShell serializes its error records there as CLIXML, which powershell_output turns back into plain text.
    """
    deadline = monotonic() + timeout
    if cancelled is not None and cancelled():
        raise KeyboardInterrupt
    powershell = _powershell()
    environment = dict(environment)
    if not any(name.upper() == "SYSTEMROOT" for name in environment):
        environment["SystemRoot"] = str(powershell.parents[3])
    # PowerShell 5.1 joins -Command arguments. Use its Unicode command format
    # to carry the approved text verbatim with all original quotes and spaces.
    encoded = b64encode((_PRELUDE + command).encode("utf-16-le")).decode("ascii")
    # The virtual environment's python.exe can spawn another interpreter
    # before assignment. Start the base interpreter directly so the process
    # waiting on stdin is itself the process admitted to the job.
    supervisor = Path(sys.base_prefix) / "python.exe"
    argv = [str(supervisor), "-I", "-c", _SUPERVISOR, str(powershell),
            "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
    process = None
    readers = []
    errors = []
    error_output = bytearray()
    error_omitted = 0

    def keep_error(chunk: bytes) -> None:
        nonlocal error_omitted
        room = max(0, _ERROR_LIMIT - len(error_output))
        error_output.extend(chunk[:room])
        error_omitted += len(chunk) - min(len(chunk), room)

    try:
        with _job() as job:
            process = subprocess.Popen(argv, cwd=directory, env=environment, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       creationflags=subprocess.CREATE_NO_WINDOW)

            def drain(stream, sink):
                try:
                    with stream as pipe:
                        while chunk := pipe.read1(8192):
                            sink(chunk)
                except OSError as exc:
                    errors.append(exc)

            _admit(job, process.pid)
            for stream, sink, name in ((process.stdout, add_output, "output"), (process.stderr, keep_error, "errors")):
                reader = Thread(target=drain, args=(stream, sink), name=f"wippen-command-{name}", daemon=True)
                reader.start()
                readers.append(reader)
            process.stdin.write(b"1")
            process.stdin.close()
            while process.poll() is None:
                if cancelled is not None and cancelled():
                    raise KeyboardInterrupt
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired("PowerShell", timeout)
                try:
                    process.wait(timeout=min(.05, remaining))
                except subprocess.TimeoutExpired:
                    continue
    finally:
        # Closing the job also stops children that outlive their shell. If job
        # assignment failed, closing stdin stops the still-gated supervisor.
        if process is not None:
            process.stdin.close()
            process.wait(timeout=5)
            if not readers:
                process.stdout.close()
                process.stderr.close()
            for reader in readers:
                reader.join(5)
                if reader.is_alive():
                    raise OSError("The native shell output pipe did not close.")
    if errors:
        raise errors[0]
    if error_output:
        add_output(plain_text(bytes(error_output)))
    if error_omitted:
        add_output(f"\n[Omitted {error_omitted} error output bytes.]".encode())
    return process.returncode
