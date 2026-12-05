"""Run an approved command with bounded output and a session-owned process group."""

from base64 import b64encode
from collections.abc import Callable
from typing import TYPE_CHECKING, Optional
import os
import selectors
import shlex
import signal
import socket
import subprocess
import sys
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from codecs import getincrementaldecoder
from tempfile import TemporaryFile
from time import monotonic, sleep

from ..core.tool_registry import ToolDefinition, ToolError, ToolInterrupted
from ..safety.offline_shell import offline_launch
from .workspace import ReadError, TEXT_LIMIT, Workspace

if TYPE_CHECKING:
    from ..safety.managed_network import NetworkSession


DEFAULT_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class ShellTool:
    definition: ToolDefinition
    workspace: Workspace
    offline: bool
    network: Optional["NetworkSession"] = None
    notice: Callable[[str], None] | None = None
    parallel_safe: bool = False
    backend_problem: str | None = None

    def invoke(self, call, context):
        if self.offline and self.backend_problem is not None:
            raise ToolError("Shell sandbox unavailable. See the startup notice.")
        return run_command(self.workspace, call.arguments, offline=self.offline,
                           network=self.network, notice=self.notice, call_id=call.id,
                           report_approval_wait=context.report_approval_wait if context is not None else None,
                           cancelled=context.cancelled if context is not None else None)


def run_command(workspace: Workspace, args: dict, *, offline: bool = False,
                network=None, notice=None, call_id="shell", network_grants=(), report_approval_wait=None,
                cancelled=None) -> str:
    """Launch a command only after the registry has approved this tool call."""
    try:
        directory = workspace.resolve(args.get("cwd") or ".", write=True)
        if not directory.is_dir():
            raise ToolError("The command working directory must be a directory.")
    except ReadError as exc:
        raise ToolError(str(exc)) from exc

    command = args["command"]
    if not command.strip():
        raise ToolError("Provide a non-empty shell command.")
    timeout = args.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().endswith(("API_KEY", "API_TOKEN"))
    }
    if sys.platform == "win32":
        from ..safety.windows_shell import execute

        output = _CommandOutput()
        try:
            code = execute(command, directory, environment, timeout, cancelled, output.add)
        except subprocess.TimeoutExpired as exc:
            raise ToolError(f"Command timed out after {timeout} seconds. The process tree was stopped.") from exc
        except (OSError, ValueError) as exc:
            raise ToolError("Could not start or read the PowerShell command.") from exc
        return output.result(code)
    notices = []

    def report(message):
        notices.append(message)
        if notice is not None:
            notice(message)
        else:
            print(f"wippen: {message}", file=sys.stderr, flush=True)

    with ExitStack() as resources:
        deadline = monotonic() + timeout
        managed, port, transfer = None, None, None
        if offline and network is not None and sys.platform in ("darwin", "linux"):
            managed = resources.enter_context(network.command(
                call_id, directory, workspace.roots, deadline, report, grants=network_grants,
                report_approval_wait=report_approval_wait,
            ))
            if sys.platform == "darwin":
                _, port = managed.open(authenticate=True)
                # Seatbelt's localhost rule includes both IP families. Keep
                # ::1 at that port reserved so it cannot name another service.
                ipv6 = resources.enter_context(socket.socket(socket.AF_INET6, socket.SOCK_STREAM))
                ipv6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                ipv6.bind(("::1", port))
            else:
                from ..safety.linux_proxy_listener import linux_proxy_listener

                transfer = resources.enter_context(linux_proxy_listener())
        launch = offline_launch(workspace, directory, command, port=port,
                                proxy_password=managed.password if managed is not None else None,
                                transfer=transfer) if offline else nullcontext(
            (["/bin/sh", "-c", command], environment, (), None)
        )
        argv, env, descriptors, lifetime = resources.enter_context(launch)
        error = None
        try:
            result = _execute(argv, directory, env, timeout, offline=offline, descriptors=descriptors,
                              lifetime=lifetime, managed=managed, transfer=transfer, deadline=deadline,
                              cancelled=cancelled)
        except (ToolError, KeyboardInterrupt) as exc:
            error = exc

        if lifetime is not None:
            try:
                lifetime.reconcile(report)
            except ToolError as exc:
                report(str(exc))
                if error is None:
                    raise ToolError("\n".join([result, *notices])) from exc
            except KeyboardInterrupt as exc:
                report("The Git entry check was interrupted. Do not run host Git in the workspace until you have inspected it.")
                error = exc

        if isinstance(error, KeyboardInterrupt) and notices:
            raise ToolInterrupted("\n".join(["Run cancelled during tool execution.", *notices])) from error
        if isinstance(error, ToolError) and notices:
            raise ToolError("\n".join([str(error), *notices])) from error
        if error is not None:
            raise error
        if managed is not None and managed.password:
            # Clients can echo their proxy URL in an error or debug output.
            # The temporary capability token should not reach the model log.
            encoded = b64encode(f"wippen:{managed.password}".encode("ascii")).decode("ascii")
            result = result.replace(managed.password, "[proxy password]").replace(encoded, "[proxy authorization]")
        if managed is not None and not result.startswith("Exit code: 0\n"):
            hint = network.transport_hint()
            if hint is not None:
                notices.append(hint)
        return "\n".join([result, *notices])


def run_pre_tool_hook(workspace: Workspace, argv: tuple[str, ...], payload: bytes, *, cancelled=None) -> int:
    """Run a hook in the shell backend with bounded lifetime and private stdin."""
    timeout = 5
    deadline = monotonic() + timeout
    # The configured argument vector stays literal even though the platform
    # backend enters through /bin/sh. Tool metadata is never shell source.
    command = "exec " + shlex.join(argv)
    with TemporaryFile() as stdin:
        stdin.write(payload)
        stdin.seek(0)
        with offline_launch(workspace, workspace.primary, command, read_only=True) as launch:
            launch_argv, environment, descriptors, lifetime = launch
            result = _execute(
                launch_argv, workspace.primary, environment, timeout, offline=True,
                descriptors=descriptors, lifetime=lifetime, deadline=deadline, cancelled=cancelled, stdin=stdin,
            )
    # _execute owns the exit header, regardless of the hook's output.
    return int(result.split("\n", 1)[0].removeprefix("Exit code: "))


def _execute(argv, directory, environment, timeout, *, offline: bool, descriptors: tuple,
             lifetime=None, managed=None, transfer=None, deadline, cancelled=None, stdin=subprocess.DEVNULL):
    def remaining():
        return managed.remaining() if managed is not None else deadline - monotonic()

    def check_cancelled():
        if cancelled is not None and cancelled():
            raise KeyboardInterrupt

    poll = managed is not None or cancelled is not None
    check_cancelled()
    output = _CommandOutput()
    try:
        with subprocess.Popen(
            argv, cwd=directory, env=environment,
            stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True, pass_fds=descriptors,
        ) as process:
            try:
                if lifetime is not None and not lifetime.arm(deadline):
                    raise subprocess.TimeoutExpired(argv, timeout)
                if transfer is not None:
                    transfer.attach(managed, deadline)
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while selector.get_map():
                        check_cancelled()
                        if managed is not None:
                            managed.pump()
                        time_left = remaining()
                        if time_left <= 0:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        # Poll while managed so approval requests reach the
                        # terminal even when the client has no output yet.
                        if not selector.select(min(time_left, .05) if poll else time_left):
                            continue
                        chunk = os.read(process.stdout.fileno(), 8192)
                        if not chunk:
                            selector.unregister(process.stdout)
                            break
                        output.add(chunk)
                if offline:
                    # Keep the leader unreaped until group cleanup. Its PID
                    # then cannot be recycled for an unrelated process group.
                    while not os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
                        check_cancelled()
                        if remaining() <= 0:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        sleep(0.01)
                    # Close background children that redirected their output.
                    _kill_group(process.pid)
                process.wait(timeout=max(0, remaining()))
            except (subprocess.TimeoutExpired, KeyboardInterrupt, OSError, ValueError, ToolError):
                # The group was created by this call; descendants can retain
                # the pipe after the shell itself exits.
                _kill_group(process.pid)
                process.wait()
                raise
            finally:
                if lifetime is not None:
                    lifetime.confirm_stopped()
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f"Command timed out after {timeout} seconds. Exit code: {process.returncode}.") from exc
    except (OSError, ValueError) as exc:
        if offline:
            raise ToolError("Could not launch or read the offline sandbox. Check the platform backend.") from exc
        raise ToolError("Could not start or read the shell command.") from exc
    return output.result(process.returncode)


class _CommandOutput:
    """Keep a fixed head and rolling tail so late diagnostics remain visible."""

    def __init__(self):
        self.head = bytearray()
        self.tail = bytearray()
        self.size = 0

    def add(self, chunk: bytes) -> None:
        self.size += len(chunk)
        head_bytes = min(len(chunk), TEXT_LIMIT // 2 - len(self.head))
        self.head.extend(chunk[:head_bytes])
        self.tail.extend(chunk[head_bytes:])
        del self.tail[:max(0, len(self.tail) - (TEXT_LIMIT - TEXT_LIMIT // 2))]

    def result(self, code: int) -> str:
        head, tail = self.head, self.tail
        omitted = self.size - len(head) - len(tail)
        if omitted:
            # Treat a partial code point at the head cut as omitted output.
            decoder = getincrementaldecoder("utf-8")(errors="replace")
            prefix = decoder.decode(head, final=False)
            omitted += len(decoder.getstate()[0])
            # A retained tail may start partway through the preceding code point,
            # which leaves at most three continuation bytes. Binary output can hold
            # longer runs, so stop there and let the decoder replace the rest.
            start = 0
            while start < min(3, len(tail)) and tail[start] & 0b11000000 == 0b10000000:
                start += 1
            omitted += start
            text = (
                prefix
                + f"\n[Omitted {omitted} output bytes from the middle. Run a more specific command to see them.]\n"
                + tail[start:].decode("utf-8", errors="replace")
            )
        else:
            # Decode together so a UTF-8 sequence at the split stays intact.
            text = (head + tail).decode("utf-8", errors="replace")
        return f"Exit code: {code}\n{text}"


def _kill_group(leader: int) -> None:
    try:
        os.killpg(leader, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Darwin reports EPERM when only the unreaped leader is left.
        if sys.platform != "darwin" or not _only_group_member(leader):
            raise


def _only_group_member(leader: int) -> bool:
    """The child's unreaped PID pins its group while libproc enumerates it."""
    import ctypes

    members = (ctypes.c_int * 2)()
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    count = libproc.proc_listpgrppids(leader, members, ctypes.sizeof(members))
    return count == 1 and members[0] == leader
