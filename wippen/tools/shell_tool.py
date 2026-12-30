"""Run an approved command with bounded output and a session-owned process group."""

from base64 import b64encode
from collections.abc import Callable
from typing import TYPE_CHECKING, Optional
import os
import re
import selectors
import shlex
import signal
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from codecs import getincrementaldecoder
from secrets import token_hex
from tempfile import TemporaryFile
from time import monotonic, sleep

from ..core.saved_outputs import begin_capture, complete_capture
from ..core.tool_registry import ToolDefinition, ToolError, ToolInterrupted
from ..safety.destructive_commands import DestructiveCommand, destructive_command
from ..safety.offline_shell import managed_launch, offline_launch
from .workspace import ReadError, TEXT_LIMIT, Workspace

if TYPE_CHECKING:
    from ..safety.managed_network import NetworkSession


DEFAULT_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 120
# The C library's texts for EPERM, EACCES and EROFS, which a sandbox denial
# produces. Go and Node.js print them in lower case. Seeing one only shows
# that the command reported an OS permission error, not which rule caused it.
_OS_PERMISSION_ERROR = re.compile(
    r"\b(?:operation not permitted|permission denied|read-only file system)\b", re.IGNORECASE,
)


class SandboxLaunchError(ToolError):
    """Confinement could not start the requested command."""


class CommandFailed(ToolError):
    """An admitted process could not complete."""


class CommandTimedOut(CommandFailed):
    """The command exceeded its configured lifetime."""


@dataclass(frozen=True)
class ShellTool:
    definition: ToolDefinition
    workspace: Workspace
    offline: bool
    network: Optional["NetworkSession"] = None
    notice: Callable[[str], None] | None = None
    parallel_safe: bool = False
    backend_problem: str | None = None

    @property
    def external(self) -> bool:
        """Host shell could connect directly, including on native Windows."""
        return not self.offline

    def mandatory_operation(self, call) -> DestructiveCommand | None:
        return destructive_command(call.arguments["command"], powershell=sys.platform == "win32")

    def invoke(self, call, context):
        report = context.report_execution_failure if context is not None else None
        try:
            if self.offline and self.backend_problem is not None:
                raise SandboxLaunchError("Shell sandbox unavailable. See the startup notice.")
            result = run_command(
                self.workspace, call.arguments, offline=self.offline,
                network=self.network, notice=self.notice, call_id=call.id,
                report_approval_wait=context.report_approval_wait if context is not None else None,
                cancelled=context.cancelled if context is not None else None,
                report_connected=(lambda: context.report_untrusted("shell_network"))
                if context is not None and context.report_untrusted is not None else None,
                report_failure=report,
                output_store=context.output_store if context is not None and context.capture_output else None,
                report_output=context.report_output if context is not None else None,
            )
        except SandboxLaunchError:
            if report is not None:
                report("sandbox_startup_failed")
            raise
        except CommandTimedOut:
            if report is not None:
                report("command_timeout")
            raise
        except CommandFailed:
            if report is not None:
                report("command_failed")
            raise
        return result


def run_command(workspace: Workspace, args: dict, *, offline: bool = False,
                network=None, notice=None, call_id="shell", network_grants=(), report_approval_wait=None,
                cancelled=None, report_connected=None, report_failure=None, output_store=None,
                report_output=None) -> str:
    """Launch a command only after the registry has approved this tool call.

    A nonzero exit is reported to `report_failure` from the command's own
    output, before Wippen appends its notices to the result.
    """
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

        with ExitStack() as resources:
            output = _CommandOutput(begin_capture(resources, output_store), report_output)
            try:
                code = execute(command, directory, environment, timeout, cancelled, output.add)
            except subprocess.TimeoutExpired as exc:
                raise CommandTimedOut(f"Command timed out after {timeout} seconds. The process tree was stopped.") from exc
            except (OSError, ValueError) as exc:
                raise CommandFailed("Could not start or read the PowerShell command.") from exc
            if code and report_failure is not None:
                report_failure("command_failed")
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
        startup = None
        if offline:
            # A line emitted by the shell inside the boundary distinguishes a
            # launcher failure from the same exit status returned by a command.
            marker = token_hex(16)
            startup = (marker + "\n").encode("ascii")
            command = f"printf '%s\\n' {marker}; exec /bin/sh -c {shlex.quote(command)}"
        managed, transfer = None, None
        try:
            if offline:
                if network is not None:
                    managed = resources.enter_context(network.command(
                        call_id, directory, workspace.roots, deadline, report, grants=network_grants,
                        report_approval_wait=report_approval_wait, on_connected=report_connected,
                    ))
                argv, env, descriptors, lifetime, transfer = resources.enter_context(
                    managed_launch(workspace, directory, command, managed),
                )
            else:
                argv, env, descriptors, lifetime = ["/bin/sh", "-c", command], environment, (), None
        except (OSError, ToolError) as exc:
            if offline:
                raise SandboxLaunchError(_launch_message(
                    exc, "Could not prepare the sandbox ({}). Check the backend and work directory.",
                )) from exc
            raise
        password = managed.password.encode("ascii") if managed is not None and managed.password else None
        substitutions = (
            (password, b"[proxy password]"),
            (b64encode(b"wippen:" + password), b"[proxy authorization]"),
        ) if password else ()
        output = _CommandOutput(begin_capture(resources, output_store), report_output, substitutions)
        error = None
        try:
            result = _execute(argv, directory, env, timeout, offline=offline, descriptors=descriptors,
                              lifetime=lifetime, managed=managed, transfer=transfer, deadline=deadline,
                              cancelled=cancelled, startup=startup, output=output)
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
            raise type(error)("\n".join([str(error), *notices])) from error
        if error is not None:
            raise error
        if managed is not None and managed.password:
            # Clients can echo their proxy URL in an error or debug output.
            # The temporary capability token should not reach the model log.
            encoded = b64encode(f"wippen:{managed.password}".encode("ascii")).decode("ascii")
            result = result.replace(managed.password, "[proxy password]").replace(encoded, "[proxy authorization]")
        # The header is generated from the process status before any output.
        if not result.startswith("Exit code: 0\n"):
            if report_failure is not None:
                report_failure("permission_denied" if offline and _OS_PERMISSION_ERROR.search(result)
                               else "command_failed")
            if managed is not None:
                hint = network.transport_hint(args["command"], result)
                if hint is not None:
                    notices.append(hint)
        return "\n".join([result, *notices])


def run_pre_tool_hook(workspace: Workspace, argv: tuple[str, ...], payload: bytes, *, cancelled=None) -> int:
    """Run a hook in the shell backend with bounded lifetime and private stdin."""
    timeout = 5
    deadline = monotonic() + timeout
    # The configured argument vector stays literal even though the platform
    # backend enters through /bin/sh. Tool metadata is never shell source.
    # As for a command, the marker shows the shell started inside the
    # boundary, so a launcher failure is not mistaken for the hook's veto.
    marker = token_hex(16)
    command = f"printf '%s\\n' {marker}; exec {shlex.join(argv)}"
    with TemporaryFile() as stdin, ExitStack() as resources:
        stdin.write(payload)
        stdin.seek(0)
        try:
            launch_argv, environment, descriptors, lifetime = resources.enter_context(
                offline_launch(workspace, workspace.primary, command, read_only=True),
            )
        except (OSError, ToolError) as exc:
            raise SandboxLaunchError(_launch_message(exc, "Could not prepare the sandbox ({}).")) from exc
        result = _execute(
            launch_argv, workspace.primary, environment, timeout, offline=True,
            descriptors=descriptors, lifetime=lifetime, deadline=deadline, cancelled=cancelled, stdin=stdin,
            startup=(marker + "\n").encode("ascii"),
        )
    # _execute owns the exit header, regardless of the hook's output.
    return int(result.split("\n", 1)[0].removeprefix("Exit code: "))


def _launch_message(error: OSError | ToolError, generic: str) -> str:
    """Keep a backend's own explanation, which says what to fix.

    An OSError message can name private paths, so only its type is kept, as
    the registry does for other unexpected exceptions.
    """
    return str(error) if isinstance(error, ToolError) else generic.format(type(error).__name__)


def _execute(argv, directory, environment, timeout, *, offline: bool, descriptors: tuple,
             lifetime=None, managed=None, transfer=None, deadline, cancelled=None,
             stdin=subprocess.DEVNULL, startup=None, output=None):
    def remaining():
        return managed.remaining() if managed is not None else deadline - monotonic()

    def check_cancelled():
        if cancelled is not None and cancelled():
            raise KeyboardInterrupt

    poll = managed is not None or cancelled is not None
    check_cancelled()
    if output is None:
        output = _CommandOutput()
    startup_bytes = bytearray()
    started = startup is None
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
                    try:
                        transfer.attach(managed, deadline)
                    except (OSError, ToolError) as exc:
                        raise SandboxLaunchError(_launch_message(
                            exc, "Could not connect the confined shell to its broker ({}).",
                        )) from exc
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
                        if startup is not None and not started:
                            # Buffer only the possible marker, never an
                            # arbitrary diagnostic line from the launcher.
                            startup_bytes.extend(chunk)
                            if len(startup_bytes) < len(startup) and startup.startswith(startup_bytes):
                                continue
                            if not startup_bytes.startswith(startup):
                                raise SandboxLaunchError("The offline sandbox did not start the command.")
                            chunk = startup_bytes[len(startup):]
                            startup_bytes.clear()
                            started = True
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
        if not started:
            raise SandboxLaunchError("The offline sandbox did not start the command before the timeout.") from exc
        raise CommandTimedOut(f"Command timed out after {timeout} seconds. Exit code: {process.returncode}.") from exc
    except (OSError, ValueError) as exc:
        if offline and not started:
            raise SandboxLaunchError("Could not start the offline sandbox. Check the platform backend.") from exc
        raise CommandFailed("Could not start or read the shell command.") from exc
    if not started:
        raise SandboxLaunchError("The offline sandbox did not start the command.")
    return output.result(process.returncode)


class _CommandOutput:
    """Keep a fixed head and rolling tail so late diagnostics remain visible."""

    def __init__(self, capture=None, report_output=None, substitutions=()):
        self.capture = capture
        self.report_output = report_output
        self.redactor = _PipeRedactor(substitutions) if substitutions else None
        self.head = bytearray()
        self.tail = bytearray()
        self.size = 0

    def add(self, chunk: bytes) -> None:
        self._keep(self.redactor.feed(chunk) if self.redactor else chunk)

    def _keep(self, chunk: bytes) -> None:
        if self.capture is not None:
            self.capture.add(chunk)
        self.size += len(chunk)
        head_bytes = min(len(chunk), TEXT_LIMIT // 2 - len(self.head))
        self.head.extend(chunk[:head_bytes])
        self.tail.extend(chunk[head_bytes:])
        del self.tail[:max(0, len(self.tail) - (TEXT_LIMIT - TEXT_LIMIT // 2))]

    def result(self, code: int) -> str:
        if self.redactor:
            self._keep(self.redactor.feed(b"", final=True))
        head, tail = self.head, self.tail
        omitted = self.size - len(head) - len(tail)
        note = complete_capture(self.capture, self.report_output, omitted=bool(omitted))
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
        if note:
            text = text + "\n" + note
        return f"Exit code: {code}\n{text}"


class _PipeRedactor:
    """Keep only enough pending bytes to catch a secret spanning pipe reads."""

    def __init__(self, substitutions: tuple[tuple[bytes, bytes], ...]):
        self.substitutions = substitutions
        self.overlap = max(len(secret) for secret, _ in substitutions) - 1
        self.pending = b""

    def feed(self, chunk: bytes, *, final: bool = False) -> bytes:
        data = self.pending + chunk
        safe = len(data) if final else max(0, len(data) - self.overlap)
        output = bytearray()
        cursor = 0
        while cursor < safe:
            matches = [(position, secret, replacement) for secret, replacement in self.substitutions
                       if (position := data.find(secret, cursor)) >= 0]
            if not matches:
                break
            position, secret, replacement = min(matches)
            if position >= safe:
                break
            output.extend(data[cursor:position])
            output.extend(replacement)
            cursor = position + len(secret)
        committed = max(cursor, safe)
        output.extend(data[cursor:committed])
        self.pending = data[committed:]
        return bytes(output)


def _kill_group(leader: int) -> None:
    try:
        os.killpg(leader, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Darwin reports EPERM as well when every member has exited.
        if sys.platform != "darwin" or not _group_has_exited(leader):
            raise


def _group_has_exited(leader: int) -> bool:
    """Tell a group that has only exited members from one that refuses the signal.

    On Darwin signal zero succeeds for both a live process and an unreaped
    zombie. getpgid still sees the former. The unreaped leader pins its group
    until the caller waits, including when a stdio server is still running.
    """
    import ctypes

    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    # Without a buffer, libproc returns a number that is large enough.
    capacity = libproc.proc_listpgrppids(leader, None, 0)
    if capacity <= 0:
        return False
    members = (ctypes.c_int * capacity)()
    count = libproc.proc_listpgrppids(leader, members, ctypes.sizeof(members))
    if not 0 < count < capacity:  # An empty or possibly truncated list proves nothing.
        return False
    for member in members[:count]:
        try:
            os.kill(member, 0)
            if os.getpgid(member) == leader:
                return False
        except ProcessLookupError:
            continue
        except PermissionError:
            return False
    return True
