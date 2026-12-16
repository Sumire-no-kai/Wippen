"""Adapt the confined shell launcher to the MCP client's JSON-RPC streams."""

from base64 import b64encode
from contextlib import asynccontextmanager
import os
import selectors
import shlex
import subprocess
from threading import Thread
from time import monotonic

import anyio
from anyio.abc import ObjectReceiveStream, ObjectSendStream
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage
from pydantic import TypeAdapter

from ..core.tool_registry import ToolError
from ..safety.offline_shell import managed_launch
from .shell_tool import _kill_group

# A 20 MiB decoded attachment fits with base64 and ordinary JSON-RPC fields.
_MAX_LINE = 32 * 1024 * 1024
_MESSAGE = TypeAdapter(JSONRPCMessage)
_STDERR_TAIL = 2048


def _credential_forms(password: str | None) -> tuple[bytes, ...]:
    """The proxy password and its Basic authorization, as a client may echo either."""
    return (password.encode("ascii"), b64encode(f"wippen:{password}".encode("ascii"))) if password else ()


class StderrTail:
    """Drain a confined server's stderr and keep its last bytes for a failed startup.

    A thread reads the pipe for the server's lifetime, so a chatty server
    cannot fill it and stall. The tail is shown on the terminal only. The
    event log keeps the classified failure reason alone.
    """

    def __init__(self):
        self._data = bytearray()
        self._cut = False
        self._secrets: tuple[bytes, ...] = ()
        self._margin = 0
        self._thread = None
        self._wake = None

    def start(self, stream, secrets: tuple[bytes, ...]) -> None:
        self._secrets = secrets
        self._margin = max(map(len, secrets), default=0)
        self._wake = os.pipe()
        thread = Thread(target=self._drain, args=(stream.fileno(),), name="wippen-mcp-stderr", daemon=True)
        thread.start()
        self._thread = thread

    def _drain(self, fd: int) -> None:
        stop = self._wake[0]
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            selector.register(stop, selectors.EVENT_READ)
            while True:
                ready = {key.fd for key, _ in selector.select()}
                if fd in ready and not self._keep(os.read(fd, 65536)):
                    return
                if stop in ready:
                    # The process group is gone. Take what it left in the
                    # pipe without waiting for a descendant that kept it
                    # open, which could also keep writing, so read a bounded
                    # amount.
                    os.set_blocking(fd, False)
                    try:
                        for _ in range(4):
                            if not self._keep(os.read(fd, 65536)):
                                break
                    except BlockingIOError:
                        pass
                    return

    def _keep(self, chunk: bytes) -> bool:
        self._data += chunk
        excess = len(self._data) - _STDERR_TAIL - self._margin
        if excess > 0:
            del self._data[:excess]
            self._cut = True
        return bool(chunk)

    def stop(self) -> None:
        """Finish reading after the server's process group has been stopped."""
        if self._thread is None:
            return
        os.write(self._wake[1], b"\0")
        self._thread.join()
        for fd in self._wake:
            os.close(fd)
        self._thread = None

    def lines(self) -> tuple[str, ...]:
        """The redacted tail as printable lines. Call after stop()."""
        data = bytes(self._data)
        for secret in self._secrets:
            data = data.replace(secret, b"[proxy credential]")
        if self._cut:
            # A credential cut by the start of the buffer escapes replace().
            # What remains of it lies within the margin dropped here.
            data = data[self._margin:]
        text = data[-_STDERR_TAIL:].decode("utf-8", errors="replace")
        # The server controls these bytes. Keep terminal controls out.
        return tuple("".join(char if char.isprintable() else " " for char in line).rstrip()
                     for line in text.splitlines() if line.strip())


class _Input(ObjectSendStream[SessionMessage]):
    def __init__(self, pipe):
        self.pipe = pipe

    async def send(self, message):
        data = (message.message.model_dump_json(by_alias=True, exclude_unset=True) + "\n").encode("utf-8")

        def write():
            try:
                self.pipe.write(data)
                self.pipe.flush()
            except (BrokenPipeError, ValueError) as exc:
                raise anyio.ClosedResourceError from exc

        await anyio.to_thread.run_sync(write, abandon_on_cancel=True)

    async def aclose(self):
        # The launch context owns the pipe and stops the process first.
        pass


class _Output(ObjectReceiveStream[SessionMessage | Exception]):
    def __init__(self, pipe, password):
        self.pipe = pipe
        self.redact = _credential_forms(password)

    async def receive(self):
        line = await anyio.to_thread.run_sync(self.pipe.readline, _MAX_LINE + 1, abandon_on_cancel=True)
        if not line:
            raise anyio.EndOfStream
        if len(line) > _MAX_LINE or not line.endswith(b"\n"):
            raise anyio.BrokenResourceError
        for value in self.redact:
            line = line.replace(value, b"[proxy credential]")
        try:
            return SessionMessage(_MESSAGE.validate_json(line))
        except ValueError:
            # The parser error may embed the untrusted line.
            return ValueError("Invalid MCP message from the confined server.")

    async def aclose(self):
        pass


@asynccontextmanager
async def confined_stdio(server, workspace, managed, timeout, notice, stderr: StderrTail):
    """Keep the process, namespace mount targets and broker in one lifetime."""
    command = "exec " + shlex.join([server.command, *server.args])
    with managed_launch(workspace, workspace.primary, command, managed) as launch:
        argv, environment, inherited, lifetime, transfer = launch
        password = managed.password if managed is not None else None
        with subprocess.Popen(
            argv, cwd=workspace.primary, env=environment,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=inherited, start_new_session=True,
        ) as process:
            try:
                # Only Seatbelt clients get a proxy credential, set at launch.
                stderr.start(process.stderr, _credential_forms(password))
                deadline = monotonic() + timeout
                if lifetime is not None and not lifetime.arm(deadline):
                    raise ToolError("The MCP sandbox did not start in time.")
                if transfer is not None:
                    transfer.attach(managed, deadline)
                yield _Output(process.stdout, password), _Input(process.stdin)
            finally:
                # Popen has not reaped the process yet, so its PID still pins
                # the group. Kill the group before closing either pipe.
                _kill_group(process.pid)
                process.wait()
                # The reader stops before Popen closes the pipe it reads.
                stderr.stop()
                if lifetime is not None:
                    lifetime.confirm_stopped()
                    lifetime.reconcile(notice)
